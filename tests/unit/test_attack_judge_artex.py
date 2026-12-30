"""Feature 62: the judge reads ARTEX detections and marks each step noticed, missed or unwatched."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from tremor.attack_judge import (
    EXPECTED_RULE,
    RULE_FOR_STEP,
    ArtexError,
    decoy_account,
    fetch_detections,
    judge_report,
    parse_time,
    verdict,
)

NS = "range"
ACCOUNT = "account system:serviceaccount:range:tremor-decoy"
START = "2026-12-29T10:00:00Z"
END = "2026-12-29T10:00:30Z"


def _record(*pairs: tuple[str, int]) -> dict[str, Any]:
    return {
        "namespace": NS,
        "startedAt": START,
        "finishedAt": END,
        "steps": [{"step": s, "status": st, "outcome": "x"} for s, st in pairs],
        "skipped": [],
    }


def _detection(
    rule: str, *, source: str = ACCOUNT, first: str = "2026-12-29T10:00:05Z"
) -> dict[str, Any]:
    return {
        "rule": rule,
        "source": source,
        "host": "k8s",
        "first": first,
        "last": first,
        "triggered": first,
    }


def _by_step(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["step"]: s for s in result["steps"]}


def test_the_decoy_account_is_the_service_account_the_run_used() -> None:
    assert decoy_account(NS) == "account system:serviceaccount:range:tremor-decoy"


def test_a_detection_from_the_decoy_account_in_the_window_marks_the_step_noticed() -> None:
    result = verdict(
        _record(("check-own-permissions", 201)),
        [_detection("kube-permission-check")],
        decoy_account(NS),
    )
    step = _by_step(result)["check-own-permissions"]
    assert step["detection"] == "noticed"
    assert step["noticedBy"] == ["kube-permission-check"]
    assert result["verdict"] == "upheld"


def test_a_detection_from_another_account_does_not_count() -> None:
    other = _detection("kube-permission-check", source="account system:serviceaccount:other:app")
    result = verdict(_record(("check-own-permissions", 201)), [other], decoy_account(NS))
    assert _by_step(result)["check-own-permissions"]["detection"] == "missed"
    assert result["verdict"] == "refuted"


def test_a_detection_outside_the_run_window_does_not_count() -> None:
    old = _detection("kube-permission-check", first="2026-12-29T09:00:00Z")
    result = verdict(_record(("check-own-permissions", 201)), [old], decoy_account(NS))
    assert _by_step(result)["check-own-permissions"]["detection"] == "missed"


def test_a_detection_a_little_after_the_run_still_counts() -> None:
    late = _detection("kube-permission-check", first="2026-12-29T10:00:40Z")
    result = verdict(_record(("check-own-permissions", 201)), [late], decoy_account(NS))
    assert _by_step(result)["check-own-permissions"]["detection"] == "noticed"


def test_an_expected_rule_that_stays_silent_refutes_the_run() -> None:
    result = verdict(_record(("privileged-pod-dry-run", 200)), [], decoy_account(NS))
    assert _by_step(result)["privileged-pod-dry-run"]["detection"] == "missed"
    assert result["verdict"] == "refuted"


def test_a_refused_request_that_the_rule_ignores_is_not_expected_to_be_noticed() -> None:
    result = verdict(_record(("privileged-pod-refused", 403)), [], decoy_account(NS))
    assert _by_step(result)["privileged-pod-refused"]["detection"] == "not expected"
    assert result["verdict"] == "upheld"


def test_a_step_no_rule_watches_is_not_watched() -> None:
    result = verdict(_record(("list-secrets", 403)), [], decoy_account(NS))
    assert _by_step(result)["list-secrets"]["detection"] == "not watched"
    assert result["verdict"] == "upheld"


def test_rules_that_watch_no_step_are_listed_as_other_alerts() -> None:
    result = verdict(_record(), [_detection("new-rule")], decoy_account(NS))
    assert result["otherAlerts"] == ["new-rule"]


def test_verdict_does_not_change_the_record_it_was_given() -> None:
    record = _record(("check-own-permissions", 201))
    verdict(record, [_detection("kube-permission-check")], decoy_account(NS))
    steps = record["steps"]
    assert isinstance(steps, list)
    assert "detection" not in steps[0]


def test_times_with_nanoseconds_and_a_z_suffix_are_read() -> None:
    parsed = parse_time("2026-12-29T10:00:05.123456789Z")
    assert parsed.isoformat() == "2026-12-29T10:00:05.123456+00:00"


class _Handler(BaseHTTPRequestHandler):
    body: bytes = b"[]"
    paths: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        _Handler.paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(_Handler.body)

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture
def artex() -> Any:
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Handler.paths = []
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_fetch_reads_the_detections_endpoint(artex: str) -> None:
    _Handler.body = json.dumps([_detection("kube-privileged")]).encode()
    found = fetch_detections(artex)
    assert found[0]["rule"] == "kube-privileged"
    assert _Handler.paths == ["/api/detections"]


def test_a_null_list_from_artex_is_no_detections(artex: str) -> None:
    _Handler.body = b"null"
    assert fetch_detections(artex) == []


def test_a_full_page_of_detections_is_refused_as_possibly_cut_short(artex: str) -> None:
    _Handler.body = json.dumps([_detection("kube-privileged")] * 500).encode()
    with pytest.raises(ArtexError, match="500"):
        fetch_detections(artex)


def test_only_http_urls_are_read() -> None:
    with pytest.raises(ArtexError, match="http"):
        fetch_detections("file:///etc/passwd")


def test_a_judged_report_is_written_with_the_verdict(tmp_path: Path, artex: str) -> None:
    _Handler.body = json.dumps([_detection("kube-permission-check")]).encode()
    report = tmp_path / "attack-x.json"
    report.write_text(json.dumps(_record(("check-own-permissions", 201))), encoding="utf-8")
    out = judge_report(report, artex, namespace=NS)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["verdict"] == "upheld"
    assert data["judgedBy"] == artex
    assert _by_step(data)["check-own-permissions"]["detection"] == "noticed"


def test_a_run_record_says_when_it_started_and_finished() -> None:
    from tremor.attack_executor import run_attack_step

    def send(method: str, path: str, body: object) -> tuple[int, str]:
        return 403, ""

    labels = {"tremor.example.github.io/attack-range": "decoys"}
    from tremor.attack_guard import Probe

    decoy = [Probe("the internet", "1.1.1.1", 443, "unreachable")]
    control = [Probe("the internet", "1.1.1.1", 443, "reachable")]
    record = run_attack_step(
        "list-secrets",
        send,
        NS,
        labels,
        api_group="tremor.example.github.io",
        decoy=decoy,
        control=control,
    )
    start = parse_time(record["startedAt"])
    end = parse_time(record["finishedAt"])
    assert start <= end


ANONYMOUS = "account system:anonymous"


#: Their rules read host events, which name a machine and no account or address, so the
#: verdict cannot match a detection to them and reports them as not watched.
HOST_LEVEL_STEPS = {"fake-server-shell", "fake-server-write"}


def test_every_step_with_a_rule_is_judged_against_it() -> None:
    expected = {step: rule for step, (rule, _) in EXPECTED_RULE.items()}
    judged = {s: r for s, r in RULE_FOR_STEP.items() if s not in HOST_LEVEL_STEPS}
    assert judged.items() <= expected.items()
    assert not HOST_LEVEL_STEPS & expected.keys()


def test_a_cluster_admin_binding_the_rule_reports_is_noticed() -> None:
    result = verdict(
        _record(("cluster-admin-binding-dry-run", 201)),
        [_detection("kube-cluster-admin")],
        decoy_account(NS),
    )
    assert _by_step(result)["cluster-admin-binding-dry-run"]["detection"] == "noticed"


def test_an_anonymous_read_is_judged_by_the_anonymous_source_not_the_decoy() -> None:
    result = verdict(
        _record(("anonymous-read", 200)),
        [_detection("kube-anonymous", source=ANONYMOUS)],
        decoy_account(NS),
    )
    assert _by_step(result)["anonymous-read"]["detection"] == "noticed"


def test_an_allowed_anonymous_read_nobody_reports_refutes_the_run() -> None:
    result = verdict(_record(("anonymous-read", 200)), [], decoy_account(NS))
    assert _by_step(result)["anonymous-read"]["detection"] == "missed"
    assert result["verdict"] == "refuted"


def test_a_refused_anonymous_read_is_not_expected_to_be_noticed() -> None:
    result = verdict(_record(("anonymous-read", 403)), [], decoy_account(NS))
    assert _by_step(result)["anonymous-read"]["detection"] == "not expected"
