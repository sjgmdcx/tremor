"""What a run page and its PDF say happened, from the record alone."""

from __future__ import annotations

from itertools import pairwise
from typing import Any

import pytest

from tremor.console.index import summarise
from tremor.console.story import tell
from tremor.engines.base import Injection, RestoreResult
from tremor.runner import LedgerNote, ProbeResult, RunStatus, Verdict

from .console_records import experiment, record, result


def _tell(**changes: Any) -> dict[str, Any]:
    data = record(result(**changes))
    return tell(data, summarise("demo/20261221T100000.000000Z", data)["outcome"])


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({}, "The hypothesis held. The blast radius was back in 8.5s"),
        ({"refuted": True}, "web failed 3 checks in a row, so Tremor stopped the run"),
        (
            {"refuted": True, "expect": "aborted"},
            "web failed 3 checks in a row, so Tremor stopped the run, as expected",
        ),
        (
            {"refuted": True, "status": RunStatus.COMPLETED},
            "web failed 3 checks during the fault and 0 are tolerated",
        ),
        (
            {
                "verdict": Verdict.REFUTED,
                "restore": RestoreResult(ok=False, detail="1 of 2 ready", waited_seconds=120),
            },
            "The blast radius was not restored: 1 of 2 ready",
        ),
        (
            {"status": RunStatus.NOT_STEADY, "verdict": Verdict.INCONCLUSIVE, "injection": None},
            "A probe failed before the fault, so nothing was injected",
        ),
        (
            {"status": RunStatus.FAILED, "verdict": Verdict.INCONCLUSIVE, "error": "no pods match"},
            "The run failed: no pods match",
        ),
        ({"dry_run": True, "verdict": Verdict.INCONCLUSIVE}, "Dry run: nothing was changed"),
        (
            {"status": RunStatus.ABORTED, "verdict": Verdict.INCONCLUSIVE},
            "The run was stopped before it could test the hypothesis",
        ),
        (
            {
                "status": RunStatus.ABORTED,
                "verdict": Verdict.INCONCLUSIVE,
                "abort_cause": "kill-switch",
            },
            "The kill switch stopped the run before it could test the hypothesis",
        ),
        (
            {
                "status": RunStatus.ABORTED,
                "verdict": Verdict.INCONCLUSIVE,
                "abort_cause": "interrupted",
            },
            "The run was interrupted before it could test the hypothesis",
        ),
        (
            {"status": RunStatus.IN_PROGRESS, "verdict": Verdict.INCONCLUSIVE},
            "This record was written before the fault and never finished",
        ),
    ],
)
def test_the_headline_states_the_finding(changes: dict[str, Any], says: str) -> None:
    assert _tell(**changes)["headline"] == says


def test_the_restore_time_is_rounded_as_the_tiles_round_it() -> None:
    restore = RestoreResult(ok=True, detail="2 ready pods", waited_seconds=8.4691573)
    story = _tell(restore=restore)
    assert story["headline"].endswith("was back in 8.5s")
    assert "Restored after 8.5s: 2 ready pods" in [e["text"] for e in story["events"]]


def test_events_are_in_order_and_group_repeated_failures() -> None:
    events = _tell(refuted=True, halt_note="cannot recall a deleted pod")["events"]
    assert [e["kind"] for e in events] == ["check", "fault", "failure", "abort", "restore", "check"]
    assert events[0]["text"] == "1 of 1 check passed before the fault"
    assert events[1]["text"] == "Deleted web-1"
    assert events[2]["text"] == "web failed 3 checks in a row: HTTP 503, expected 200"
    assert "cannot recall a deleted pod" in events[3]["text"]
    assert [e["seconds"] for e in events] == sorted(e["seconds"] for e in events)


def test_phases_cover_the_run_without_gaps() -> None:
    story = _tell()
    phases = story["phases"]
    assert [p["name"] for p in phases] == ["Before", "Fault", "Restore", "After"]
    assert phases[0]["start"] == 0
    assert phases[-1]["end"] == story["totalSeconds"] == 30
    for left, right in pairwise(phases):
        assert left["end"] == right["start"]


def test_a_run_without_a_fault_has_one_phase() -> None:
    story = _tell(status=RunStatus.NOT_STEADY, injection=None, restore=None)
    assert [p["name"] for p in story["phases"]] == ["Before"]


def test_a_record_with_odd_shapes_does_not_crash() -> None:
    data = record(result())
    data["probeResults"] = []
    data["injection"]["startedAt"] = None
    data["restore"] = None
    assert tell(data, "held")["events"]


def _latency(**changes: Any) -> dict[str, Any]:
    peer = {"labelSelector": "app=db"}
    started = result().injection
    assert started is not None
    return _tell(
        experiment=experiment(fault={"type": "network-latency", "latency": "200ms", "peer": peer}),
        injection=Injection(
            engine="chaos-mesh",
            fault_type="network-latency",
            targets=["web-1"],
            started_at=started.started_at,
            details={"peers": ["db-1", "db-2"]},
        ),
        **changes,
    )


def test_the_fault_is_told_with_its_size_and_everyone_it_touched() -> None:
    story = _latency()
    fault = next(e for e in story["events"] if e["kind"] == "fault")
    assert fault["text"].startswith("Delayed traffic of web-1: 200ms latency")
    assert story["touched"] == "Peer pods, also touched: db-1, db-2"
    assert story["plan"]["head"].startswith("200ms latency")
    assert "type: network-latency" in story["experiment"]


def test_pods_a_drain_evicted_are_named() -> None:
    drained = result().injection
    assert drained is not None
    story = _tell(
        experiment=experiment(fault={"type": "node-drain"}, nodes={"names": ["n1"]}),
        injection=drained.model_copy(
            update={
                "fault_type": "node-drain",
                "targets": ["n1"],
                "details": {"evictions": ["shop/web-1"]},
            }
        ),
    )
    assert story["touched"] == "Pods evicted: shop/web-1"


def test_when_the_run_was_stopped_is_marked_on_the_chart() -> None:
    assert _tell(refuted=True, abort_cause="probe")["stopped"] == {"seconds": 6.0, "text": "Abort"}
    halted = _tell(refuted=True, abort_cause="kill-switch", symptoms=[])["stopped"]
    assert halted == {"seconds": 6.0, "text": "Stopped"}
    assert _tell()["stopped"] is None


def test_an_open_ledger_entry_says_how_to_close_it() -> None:
    left = LedgerNote(location="here", entry="tremor-fault-1", state="open", detail="not restored")
    text = _tell(ledger=left, run_id="abc")["recover"]
    assert "tremor recover --run-id abc" in text
    closed = left.model_copy(update={"state": "closed"})
    assert _tell(ledger=closed)["recover"] is None


def test_measured_values_are_read_from_the_checks_that_have_a_limit() -> None:
    probe = {
        "name": "p95",
        "type": "prometheus",
        "url": "http://web.shop.svc/",
        "query": "latency",
        "comparator": "<",
        "threshold": 0.4,
    }
    steady = {"allowedHosts": ["web.shop.svc"], "probes": [probe]}
    first = result().probe_results[0]

    def check(detail: str, ok: bool) -> ProbeResult:
        return first.model_copy(update={"name": "p95", "detail": detail, "ok": ok})

    story = _tell(
        experiment=experiment(
            steadyState=steady, abortConditions=[{"probe": "p95", "consecutiveFailures": 3}]
        ),
        probe_results=[
            check("value 0.2 < 0.4", True),
            check("value 0.7 not < 0.4", False),
            check("query returned no data", False),
        ],
    )
    assert story["lanes"] == [
        {
            "name": "p95",
            "expects": "Prometheus, < 0.4",
            "limit": 0.4,
            "values": [0.2, 0.7, None],
        }
    ]
    assert _tell()["lanes"][0] == {
        "name": "web",
        "expects": "HTTP, expect 200",
        "limit": None,
        "values": [None] * 5,
    }


def test_phases_say_what_was_going_on() -> None:
    labels = [p["label"] for p in _tell()["phases"]]
    assert labels == ["Before", "Fault: pod-delete on 1 target", "Restore", "After"]


def test_a_container_kill_does_not_call_the_pod_a_container() -> None:
    data = record(result())
    data["injection"]["faultType"] = "container-kill"
    (fault,) = [e for e in tell(data, "held")["events"] if e["kind"] == "fault"]
    assert fault["text"].startswith("Killed one container in ")


def test_lanes_for_kubernetes_probes_and_range_queries() -> None:
    radius = {"comparator": ">=", "threshold": 2}
    demo = {"workload": {"kind": "Deployment", "name": "demo"}}
    steady = {
        "allowedHosts": ["prom"],
        "probes": [
            {"name": "up", "type": "kubernetes", "check": "available-replicas", **demo, **radius},
            {
                "name": "restarts",
                "type": "kubernetes",
                "check": "restart-count",
                "comparator": "<=",
                "threshold": 3,
            },
            {
                "name": "burn",
                "type": "prometheus",
                "url": "http://prom/",
                "query": "burn",
                "comparator": "<",
                "threshold": 14.4,
                "range": {"window": "5m"},
            },
        ],
    }
    first = result().probe_results[0]
    checks = [
        ("up", "value 1 not >= 2 (3 replicas wanted)"),
        ("restarts", "value 1 <= 3 (web-a/web)"),
        ("burn", "value 20 not < 14.4 (worst of 21 samples over 300s)"),
    ]
    story = _tell(
        experiment=experiment(steadyState=steady, abortConditions=[]),
        probe_results=[first.model_copy(update={"name": n, "detail": d}) for n, d in checks],
    )
    assert [(lane["expects"], lane["limit"], lane["values"]) for lane in story["lanes"]] == [
        ("Kubernetes, available replicas >= 2", None, [None]),
        ("Kubernetes, restarts <= 3", 3, [1.0]),
        ("Prometheus, worst over 300s < 14.4", 14.4, [20.0]),
    ]
