"""What a run page and its PDF say happened, from the record alone."""

from __future__ import annotations

from itertools import pairwise
from typing import Any

import pytest

from tremor.console.index import summarise
from tremor.console.story import tell
from tremor.engines.base import RestoreResult
from tremor.runner import RunStatus, Verdict

from .console_records import record, result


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
            {"status": RunStatus.IN_PROGRESS, "verdict": Verdict.INCONCLUSIVE},
            "This record was written before the fault and never finished",
        ),
    ],
)
def test_the_headline_states_the_finding(changes: dict[str, Any], says: str) -> None:
    assert _tell(**changes)["headline"] == says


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


def test_a_container_kill_does_not_call_the_pod_a_container() -> None:
    data = record(result())
    data["injection"]["faultType"] = "container-kill"
    (fault,) = [e for e in tell(data, "held")["events"] if e["kind"] == "fault"]
    assert fault["text"].startswith("Killed one container in ")
