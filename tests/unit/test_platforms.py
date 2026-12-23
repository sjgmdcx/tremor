from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tremor import cli, sink
from tremor.kube import IN_CLUSTER
from tremor.platforms import (
    INCIDENT_IO_TOKEN_ENV,
    KOMODOR_API_KEY_ENV,
    PAGERDUTY_ALERT_URL,
    PAGERDUTY_CHANGE_URL,
    PAGERDUTY_ROUTING_KEY_ENV,
    PlatformRequest,
    dedup_key,
    incident_io_request,
    komodor_request,
    needs_attention,
    pagerduty_requests,
    send,
    validate_platform_url,
)
from tremor.runner import RunResult, RunStatus, Verdict, run_experiment
from tremor.schema import parse_experiment
from tremor.sink import SinkError
from tremor.symptoms import Symptom

from .fakes import FakeClock, FakeEngine, FakeProber

INCIDENT_URL = "https://api.incident.io/v2/alert_events/http/01SOURCE"
KOMODOR_URL = "https://komodor.example.com/events"
TOKEN = "test-token"  # noqa: S105 (test value)
CONTEXT = "prod-eu-west-internal.corp.example"
PROBE_URL = "http://127.0.0.1:8080/"


def _held(valid_yaml: str) -> RunResult:
    clock = FakeClock()
    result = run_experiment(
        parse_experiment(valid_yaml),
        FakeEngine(),
        prober=FakeProber(),
        sleep=clock.sleep,
        clock=clock,
    )
    return result.model_copy(
        update={
            "context": CONTEXT,
            "abort_reason": "secret abort note",
            "error": "internal error text",
        }
    )


def _refuted(valid_yaml: str, *, restore_failed: bool = False) -> RunResult:
    symptoms = [Symptom.PROBE_HTTP_STATUS]
    if restore_failed:
        symptoms.append(Symptom.RESTORE_FAILED)
    return _held(valid_yaml).model_copy(
        update={"verdict": Verdict.REFUTED, "status": RunStatus.ABORTED, "symptoms": symptoms}
    )


def _body(request: PlatformRequest) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(request.body)
    return data


def _assert_sanitised(request: PlatformRequest) -> None:
    text = request.body.decode("utf-8")
    for leaked in (CONTEXT, PROBE_URL, "secret abort note", "internal error text", "127.0.0.1"):
        assert leaked not in text
    for key in ("probeResults", "abortReason", "haltNote", "error", "restore", "hypothesis"):
        assert f'"{key}":' not in text


class Replies:
    def __init__(self, *statuses: int) -> None:
        self.statuses = list(statuses)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        self.calls.append({"url": url, "body": body, "headers": headers})
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]


# Attention rule and dedup key


def test_held_run_does_not_need_attention(valid_yaml: str) -> None:
    assert needs_attention(_held(valid_yaml)) is False


def test_refuted_or_aborted_or_failed_restore_needs_attention(valid_yaml: str) -> None:
    held = _held(valid_yaml)

    assert needs_attention(_refuted(valid_yaml)) is True
    assert needs_attention(held.model_copy(update={"status": RunStatus.ABORTED})) is True
    assert needs_attention(held.model_copy(update={"symptoms": [Symptom.RESTORE_FAILED]})) is True


def test_dedup_key_is_stable_and_hides_the_context(valid_yaml: str) -> None:
    result = _held(valid_yaml)
    other_context = result.model_copy(update={"context": "staging"})

    assert dedup_key(result) == dedup_key(_refuted(valid_yaml))
    assert dedup_key(result) != dedup_key(other_context)
    assert dedup_key(result).startswith("tremor-")
    assert CONTEXT not in dedup_key(result)


def test_dedup_key_tells_in_cluster_runs_on_two_clusters_apart(valid_yaml: str) -> None:
    # Every run Job has the same context name, so a hold on one cluster must not
    # resolve another cluster's alert.
    first = _held(valid_yaml).model_copy(update={"context": IN_CLUSTER, "cluster_uid": "uid-1"})
    second = first.model_copy(update={"cluster_uid": "uid-2"})

    assert dedup_key(first) != dedup_key(second)
    assert dedup_key(first) == dedup_key(first.model_copy())


def test_dedup_key_of_a_named_context_ignores_the_cluster_uid(valid_yaml: str) -> None:
    result = _held(valid_yaml)

    assert dedup_key(result) == dedup_key(result.model_copy(update={"cluster_uid": "uid-1"}))


# incident.io


def test_incident_io_fires_on_refuted_run(valid_yaml: str) -> None:
    request = incident_io_request(_refuted(valid_yaml), INCIDENT_URL, TOKEN)

    assert request is not None
    body = _body(request)
    assert request.url == INCIDENT_URL
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert body["status"] == "firing"
    assert body["deduplication_key"] == dedup_key(_refuted(valid_yaml))
    assert "demo-survives-pod-loss" in body["title"]
    assert body["metadata"]["verdict"] == "refuted"
    assert body["metadata"]["symptoms"] == "probe_http_status"
    _assert_sanitised(request)


def test_incident_io_resolves_on_held_run(valid_yaml: str) -> None:
    request = incident_io_request(_held(valid_yaml), INCIDENT_URL, TOKEN)

    assert request is not None
    assert _body(request)["status"] == "resolved"
    assert request.action == "resolved"
    _assert_sanitised(request)


def test_incident_io_sends_nothing_for_inconclusive_run(valid_yaml: str) -> None:
    result = _held(valid_yaml).model_copy(
        update={"verdict": Verdict.INCONCLUSIVE, "status": RunStatus.NOT_STEADY}
    )

    assert incident_io_request(result, INCIDENT_URL, TOKEN) is None


# PagerDuty


def test_pagerduty_sends_a_change_event_and_no_alert_by_default(valid_yaml: str) -> None:
    requests = pagerduty_requests(_refuted(valid_yaml), TOKEN, trigger=False)

    assert [r.kind for r in requests] == ["change_event"]
    (change,) = requests
    body = _body(change)
    assert change.url == PAGERDUTY_CHANGE_URL
    assert body["routing_key"] == TOKEN
    assert "event_action" not in body
    assert body["payload"]["source"] == "tremor"
    assert "demo-survives-pod-loss" in body["payload"]["summary"]
    assert len(body["payload"]["summary"]) <= 1024
    assert body["payload"]["custom_details"]["verdict"] == "refuted"
    assert "Authorization" not in change.headers
    _assert_sanitised(change)


def test_pagerduty_trigger_is_opt_in_and_only_for_runs_needing_attention(
    valid_yaml: str,
) -> None:
    held = pagerduty_requests(_held(valid_yaml), TOKEN, trigger=True)
    refuted = pagerduty_requests(_refuted(valid_yaml), TOKEN, trigger=True)

    assert [r.kind for r in held] == ["change_event"]
    assert [r.kind for r in refuted] == ["change_event", "alert"]
    alert = refuted[1]
    body = _body(alert)
    assert alert.url == PAGERDUTY_ALERT_URL
    assert body["event_action"] == "trigger"
    assert body["dedup_key"] == dedup_key(_refuted(valid_yaml))
    assert body["payload"]["severity"] == "error"
    _assert_sanitised(alert)


def test_pagerduty_alert_is_critical_when_restore_failed(valid_yaml: str) -> None:
    requests = pagerduty_requests(_refuted(valid_yaml, restore_failed=True), TOKEN, trigger=True)

    assert _body(requests[1])["payload"]["severity"] == "critical"


# Komodor


def test_komodor_custom_event(valid_yaml: str) -> None:
    request = komodor_request(_refuted(valid_yaml), KOMODOR_URL, TOKEN)
    body = _body(request)

    assert request.url == KOMODOR_URL
    assert request.headers["x-api-key"] == TOKEN
    assert len(body["eventType"]) <= 60
    assert body["severity"] == "error"
    assert body["scope"] == {"namespaces": ["tremor-demo"]}
    assert "demo-survives-pod-loss" in body["summary"]
    assert all(isinstance(v, str) for v in body["details"].values())
    assert body["details"]["verdict"] == "refuted"
    _assert_sanitised(request)


def test_komodor_severity_follows_the_outcome(valid_yaml: str) -> None:
    held = _held(valid_yaml)
    refuted_only = held.model_copy(update={"verdict": Verdict.REFUTED})

    assert _body(komodor_request(held, KOMODOR_URL, TOKEN))["severity"] == "info"
    assert _body(komodor_request(refuted_only, KOMODOR_URL, TOKEN))["severity"] == "warning"


# URLs and delivery


@pytest.mark.parametrize(
    "url",
    [
        "http://api.incident.io/x",
        "https://user:pw@api.incident.io/x",
        "https://api.incident.io/x?token=abc",
        "https://api.incident.io/x?Token=abc",
    ],
)
def test_rejects_unsafe_platform_urls(url: str) -> None:
    with pytest.raises(SinkError):
        validate_platform_url(url)


def test_send_records_platform_and_retries(valid_yaml: str) -> None:
    request = komodor_request(_held(valid_yaml), KOMODOR_URL, TOKEN)
    replies = Replies(502, 202)

    delivery = send(request, post=replies, sleep=lambda _: None)

    assert delivery.platform == "komodor"
    assert delivery.kind == "custom_event"
    assert delivery.delivered is True
    assert delivery.attempts == 2
    assert delivery.http_status == 202
    assert replies.calls[0]["headers"]["Content-Type"] == "application/json"


def test_send_does_not_retry_client_errors(valid_yaml: str) -> None:
    (change,) = pagerduty_requests(_held(valid_yaml), TOKEN, trigger=False)

    delivery = send(change, post=Replies(400), sleep=lambda _: None)

    assert delivery.delivered is False
    assert delivery.attempts == 1
    assert delivery.http_status == 400


# CLI


@pytest.fixture
def no_platform_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (INCIDENT_IO_TOKEN_ENV, PAGERDUTY_ROUTING_KEY_ENV, KOMODOR_API_KEY_ENV):
        monkeypatch.delenv(name, raising=False)


def _no_engine(*_: object) -> object:
    raise AssertionError("engine must not be built")


@pytest.mark.usefixtures("no_platform_env")
@pytest.mark.parametrize(
    ("flags", "env"),
    [
        (["--incident-io", INCIDENT_URL], INCIDENT_IO_TOKEN_ENV),
        (["--pagerduty"], PAGERDUTY_ROUTING_KEY_ENV),
        (["--komodor", KOMODOR_URL], KOMODOR_API_KEY_ENV),
    ],
)
def test_cli_refuses_platform_without_credentials_before_running(
    experiment_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    env: str,
) -> None:
    monkeypatch.setattr(cli, "build_engine", _no_engine)

    code = cli.main(["run", str(experiment_file), "--yes", *flags])

    assert code == 2
    assert env in capsys.readouterr().err


@pytest.mark.usefixtures("no_platform_env")
def test_cli_pagerduty_trigger_needs_pagerduty(
    experiment_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "build_engine", _no_engine)

    code = cli.main(["run", str(experiment_file), "--yes", "--pagerduty-trigger"])

    assert code == 2
    assert "--pagerduty" in capsys.readouterr().err


@pytest.mark.usefixtures("no_platform_env")
def test_cli_rejects_token_in_incident_io_url(
    experiment_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(INCIDENT_IO_TOKEN_ENV, TOKEN)
    monkeypatch.setattr(cli, "build_engine", _no_engine)

    code = cli.main(
        ["run", str(experiment_file), "--yes", "--incident-io", INCIDENT_URL + "?token=x"]
    )

    assert code == 2


@pytest.mark.usefixtures("no_platform_env")
def test_cli_sends_to_every_configured_platform_and_records_it(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(INCIDENT_IO_TOKEN_ENV, TOKEN)
    monkeypatch.setenv(PAGERDUTY_ROUTING_KEY_ENV, TOKEN)
    monkeypatch.setenv(KOMODOR_API_KEY_ENV, TOKEN)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    replies = Replies(202)
    monkeypatch.setattr(sink, "_default_post", replies)
    out = tmp_path / "reports"

    code = cli.main(
        [
            "run",
            str(experiment_file),
            "--report-dir",
            str(out),
            "--yes",
            "--incident-io",
            INCIDENT_URL,
            "--pagerduty",
            "--pagerduty-trigger",
            "--komodor",
            KOMODOR_URL,
        ]
    )

    assert code == 0
    # Held run: incident.io resolves, PagerDuty gets a change event only, Komodor an event.
    assert [c["url"] for c in replies.calls] == [INCIDENT_URL, PAGERDUTY_CHANGE_URL, KOMODOR_URL]
    (report,) = out.rglob("report.json")
    text = report.read_text(encoding="utf-8")
    data = json.loads(text)
    assert [(d["platform"], d["kind"]) for d in data["platformSinks"]] == [
        ("incident_io", "alert"),
        ("pagerduty", "change_event"),
        ("komodor", "custom_event"),
    ]
    assert all(d["delivered"] for d in data["platformSinks"])
    for secret_or_url in (TOKEN, INCIDENT_URL, KOMODOR_URL):
        assert secret_or_url not in text


@pytest.mark.usefixtures("no_platform_env")
def test_cli_skips_platforms_on_dry_run(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PAGERDUTY_ROUTING_KEY_ENV, TOKEN)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    replies = Replies(202)
    monkeypatch.setattr(sink, "_default_post", replies)

    code = cli.main(
        [
            "run",
            str(experiment_file),
            "--report-dir",
            str(tmp_path / "r"),
            "--dry-run",
            "--pagerduty",
        ]
    )

    assert code == 0
    assert replies.calls == []


def test_platforms_are_off_by_default(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PAGERDUTY_ROUTING_KEY_ENV, TOKEN)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    replies = Replies(202)
    monkeypatch.setattr(sink, "_default_post", replies)

    code = cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path / "r"), "--yes"])

    assert code == 0
    assert replies.calls == []


# incident.io paging hint


def test_incident_io_marks_firing_alerts_as_paging_only_when_asked(valid_yaml: str) -> None:
    off = incident_io_request(_refuted(valid_yaml), INCIDENT_URL, TOKEN, page=False)
    on = incident_io_request(_refuted(valid_yaml), INCIDENT_URL, TOKEN, page=True)

    assert off is not None
    assert on is not None
    assert _body(off)["metadata"]["paging"] == "false"
    assert _body(on)["metadata"]["paging"] == "true"


def test_incident_io_resolve_carries_the_paging_hint_too(valid_yaml: str) -> None:
    request = incident_io_request(_held(valid_yaml), INCIDENT_URL, TOKEN, page=False)

    assert request is not None
    assert _body(request)["metadata"]["paging"] == "false"


@pytest.mark.usefixtures("no_platform_env")
def test_cli_page_flag_needs_incident_io(
    experiment_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "build_engine", _no_engine)

    code = cli.main(["run", str(experiment_file), "--yes", "--incident-io-page"])

    assert code == 2
    assert "--incident-io" in capsys.readouterr().err


@pytest.mark.usefixtures("no_platform_env")
def test_cli_passes_the_page_flag_to_incident_io(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(INCIDENT_IO_TOKEN_ENV, TOKEN)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    replies = Replies(202)
    monkeypatch.setattr(sink, "_default_post", replies)

    code = cli.main(
        [
            "run",
            str(experiment_file),
            "--report-dir",
            str(tmp_path / "r"),
            "--yes",
            "--incident-io",
            INCIDENT_URL,
            "--incident-io-page",
        ]
    )

    assert code == 0
    body = json.loads(replies.calls[0]["body"])
    assert body["metadata"]["paging"] == "true"
