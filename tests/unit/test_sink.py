from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest

from tremor import cli, sink
from tremor.runner import RunResult, run_experiment
from tremor.schema import parse_experiment
from tremor.sink import (
    SINK_SECRET_ENV,
    SINK_SIGNATURE_HEADER,
    SinkError,
    build_event,
    deliver,
    sign,
    validate_sink_url,
)

from .fakes import FakeClock, FakeEngine, FakeProber

URL = "https://hooks.example.com/tremor"
SECRET = "test-secret"  # noqa: S105 (test value)


def _result(valid_yaml: str) -> RunResult:
    clock = FakeClock()
    return run_experiment(
        parse_experiment(valid_yaml),
        FakeEngine(),
        prober=FakeProber(),
        sleep=clock.sleep,
        clock=clock,
    )


class Replies:
    """A fake POST that returns the scripted outcomes in order.

    An ``int`` is an HTTP status. An ``Exception`` instance is raised.
    """

    def __init__(self, *outcomes: int | Exception) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        self.calls.append({"url": url, "body": body, "headers": headers})
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _sleeps() -> tuple[list[float], Any]:
    waited: list[float] = []
    return waited, waited.append


def test_event_contains_only_sanitised_fields(valid_yaml: str) -> None:
    event = json.loads(build_event(_result(valid_yaml)))

    assert event["experiment"] == "demo-survives-pod-loss"
    assert event["verdict"] == "held"
    for forbidden in ("context", "abortReason", "haltNote", "error", "probeResults", "restore"):
        assert forbidden not in event
    assert "url" not in json.dumps(event)


def test_cloudevents_envelope(valid_yaml: str) -> None:
    event = json.loads(build_event(_result(valid_yaml), "cloudevents"))

    assert event["specversion"] == "1.0"
    assert event["type"] == "dev.tremor.run.finished"
    assert event["datacontenttype"] == "application/json"
    assert event["data"]["experiment"] == "demo-survives-pod-loss"


def test_signature_is_hmac_sha256_hex() -> None:
    expected = hmac.new(SECRET.encode(), b"body", hashlib.sha256).hexdigest()

    assert sign(b"body", SECRET) == f"sha256={expected}"


def test_delivery_success_is_signed_and_recorded(valid_yaml: str) -> None:
    body = build_event(_result(valid_yaml))
    replies = Replies(200)

    delivery = deliver(URL, body, SECRET, post=replies, sleep=lambda _: None)

    assert delivery.delivered is True
    assert delivery.attempts == 1
    assert delivery.http_status == 200
    assert delivery.format == "json"
    headers = replies.calls[0]["headers"]
    assert headers[SINK_SIGNATURE_HEADER] == sign(body, SECRET)


def test_retries_server_errors_then_succeeds() -> None:
    waited, sleep = _sleeps()

    delivery = deliver(URL, b"{}", SECRET, post=Replies(500, 200), sleep=sleep)

    assert delivery.delivered is True
    assert delivery.attempts == 2
    assert waited == [1.0]


def test_client_errors_are_not_retried() -> None:
    delivery = deliver(URL, b"{}", SECRET, post=Replies(400), sleep=lambda _: None)

    assert delivery.delivered is False
    assert delivery.attempts == 1
    assert delivery.http_status == 400


def test_gives_up_after_three_attempts() -> None:
    delivery = deliver(URL, b"{}", SECRET, post=Replies(503), sleep=lambda _: None)

    assert delivery.delivered is False
    assert delivery.attempts == 3
    assert delivery.http_status == 503


def test_connection_errors_are_retried_without_status() -> None:
    delivery = deliver(URL, b"{}", SECRET, post=Replies(OSError("refused")), sleep=lambda _: None)

    assert delivery.delivered is False
    assert delivery.attempts == 3
    assert delivery.http_status is None


@pytest.mark.parametrize(
    "url",
    ["ftp://hooks.example.com/x", "https://user:pw@hooks.example.com/x", "https:///x", "not a url"],
)
def test_rejects_unsafe_sink_urls(url: str) -> None:
    with pytest.raises(SinkError):
        validate_sink_url(url)


def test_accepts_https_sink_url() -> None:
    validate_sink_url(URL)


def test_cli_refuses_sink_without_secret_before_touching_the_cluster(
    experiment_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(SINK_SECRET_ENV, raising=False)

    def _no_engine(*_: object) -> object:
        raise AssertionError("engine must not be built")

    monkeypatch.setattr(cli, "build_engine", _no_engine)

    code = cli.main(["run", str(experiment_file), "--yes", "--sink", URL])

    assert code == 2
    assert SINK_SECRET_ENV in capsys.readouterr().err


def test_cli_records_delivery_in_report(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SINK_SECRET_ENV, SECRET)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    monkeypatch.setattr(sink, "_default_post", Replies(200))
    out = tmp_path / "reports"

    code = cli.main(["run", str(experiment_file), "--report-dir", str(out), "--yes", "--sink", URL])

    assert code == 0
    (report,) = out.rglob("report.json")
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["sink"]["delivered"] is True
    assert data["sink"]["attempts"] == 1
    assert data["sink"]["format"] == "json"
    assert URL not in report.read_text(encoding="utf-8")
