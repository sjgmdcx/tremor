"""The console's index of runs, and the findings it derives from them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tremor.console.index import RunIndex, summarise
from tremor.console.sources import DirectorySource, SourceError
from tremor.runner import RunStatus, Verdict

from .console_records import experiment, record, result, store


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def _index(root: Path, clock: Clock | None = None, **kw: int) -> RunIndex:
    return RunIndex(DirectorySource(root), clock=clock or Clock(), **kw)


def test_runs_are_newest_first_with_what_the_list_shows(tmp_path: Path) -> None:
    store(tmp_path, result(minutes=0))
    newest = store(tmp_path, result("checkout", minutes=5, refuted=True))
    runs = _index(tmp_path).snapshot().runs
    assert [r["experiment"] for r in runs] == ["checkout", "demo"]
    first = runs[0]
    assert first["id"] == newest
    assert first["verdict"] == "refuted"
    assert first["status"] == "aborted"
    assert first["faultType"] == "pod-delete"
    assert first["namespace"] == "shop"
    assert first["approvedBy"] == "alice"
    assert first["restoreOk"] is True
    assert first["restoreSeconds"] == 8.5
    assert first["symptoms"] == ["probe_http_status", "abort_tripped"]


@pytest.mark.parametrize(
    ("changes", "outcome"),
    [
        ({}, "held"),
        ({"refuted": True}, "refuted"),
        ({"refuted": True, "expect": "aborted"}, "expected"),
        # A halt also aborts, but no abort condition tripped, so nothing was shown.
        (
            {
                "refuted": True,
                "expect": "aborted",
                "verdict": Verdict.INCONCLUSIVE,
                "symptoms": [],
            },
            "inconclusive",
        ),
        ({"dry_run": True, "verdict": Verdict.INCONCLUSIVE}, "dry-run"),
        ({"status": RunStatus.IN_PROGRESS, "verdict": Verdict.INCONCLUSIVE}, "in-progress"),
        ({"status": RunStatus.REFUSED, "verdict": Verdict.INCONCLUSIVE}, "refused"),
    ],
)
def test_the_outcome_a_person_reads(
    tmp_path: Path, changes: dict[str, object], outcome: str
) -> None:
    store(tmp_path, result(**changes))  # type: ignore[arg-type]
    assert _index(tmp_path).snapshot().runs[0]["outcome"] == outcome


def test_findings_point_at_a_run_the_console_can_open(tmp_path: Path) -> None:
    store(tmp_path, result(refuted=True, minutes=0))
    latest = store(tmp_path, result(refuted=True, minutes=5))
    findings = _index(tmp_path).snapshot().findings
    kinds = {f["kind"]: f for f in findings}
    assert set(kinds) == {"refuted", "repeated_refutation", "abort_tripped"}
    assert kinds["refuted"]["occurrences"] == 2
    assert kinds["refuted"]["latestReport"] == latest


def test_records_it_cannot_read_are_named_not_hidden(tmp_path: Path) -> None:
    good = store(tmp_path, result())
    for number, body in enumerate(
        ["not json", "[]", json.dumps({"schemaVersion": 99}), json.dumps({"schemaVersion": 1})]
    ):
        out = tmp_path / "odd" / f"20261221T10000{number}.000000Z"
        out.mkdir(parents=True)
        (out / "report.json").write_text(body)
    snapshot = _index(tmp_path).snapshot()
    assert [r["id"] for r in snapshot.runs] == [good]
    assert len(snapshot.skipped) == 4
    reasons = {s["reason"] for s in snapshot.skipped}
    assert "schemaVersion 99 is not one this console knows" in reasons


def test_new_reports_appear_after_the_refresh_interval(tmp_path: Path) -> None:
    clock = Clock()
    store(tmp_path, result())
    index = _index(tmp_path, clock)
    assert len(index.snapshot().runs) == 1
    store(tmp_path, result(minutes=1))
    assert len(index.snapshot().runs) == 1
    clock.now += 11
    assert len(index.snapshot().runs) == 2


def test_a_report_is_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    store(tmp_path, result())
    source = DirectorySource(tmp_path)
    reads: list[str] = []
    read = source.read

    def counted(run: str, name: str) -> bytes:
        reads.append(run)
        return read(run, name)

    monkeypatch.setattr(source, "read", counted)
    index = RunIndex(source, clock=clock)
    for _ in range(3):
        index.snapshot()
        clock.now += 60
    assert len(reads) == 1


def test_only_the_newest_runs_are_indexed(tmp_path: Path) -> None:
    for minutes in range(4):
        store(tmp_path, result(minutes=minutes))
    snapshot = _index(tmp_path, max_runs=3).snapshot()
    assert len(snapshot.runs) == 3
    assert snapshot.not_shown == 1
    assert snapshot.runs[-1]["startedAt"] == "2026-12-21T10:01:00Z"


def test_a_store_that_fails_later_keeps_the_last_runs_and_says_so(tmp_path: Path) -> None:
    clock = Clock()
    root = tmp_path / "reports"
    store(root, result())
    index = _index(root, clock)
    index.snapshot()
    root.rename(tmp_path / "gone")
    clock.now += 60
    snapshot = index.snapshot()
    assert len(snapshot.runs) == 1
    assert snapshot.error is not None
    assert "does not exist" in snapshot.error


def test_a_run_that_is_not_indexed_cannot_be_read(tmp_path: Path) -> None:
    root = tmp_path / "reports"
    run = store(root, result())
    (tmp_path / "report.json").write_text("{}")
    index = _index(root)
    assert index.read(run, "report.json").startswith(b"{")
    for other in ("../reports", "demo/..", "", f"{run}/.."):
        with pytest.raises(SourceError):
            index.read(other, "report.json")


def test_the_list_says_what_an_experiment_page_needs(tmp_path: Path) -> None:
    store(tmp_path, result(refuted=True, expect="aborted", file_hash="ab12", abort_cause="probe"))
    first = _index(tmp_path).snapshot().runs[0]
    assert first["hypothesis"].startswith("Deleting one pod")
    assert first["headline"].endswith("so Tremor stopped the run, as expected")
    assert first["selector"] == "app=web"
    assert first["limit"] == "at most 1 pod"
    assert first["maxPods"] == 1
    assert first["readyBefore"] == 1
    assert first["expect"] == "aborted"
    assert first["abortCause"] == "probe"
    assert first["fileHash"] == "ab12"
    assert first["failedProbes"] == ["web"]
    assert first["restoreLimit"] == 120
    assert first["effect"] is None
    assert first["schedule"] is None
    assert first["deliveries"] == []


def test_runs_of_two_clusters_with_one_context_name_are_told_apart(tmp_path: Path) -> None:
    store(tmp_path, result(refuted=True, minutes=0, cluster_uid="aaaa"))
    store(tmp_path, result(refuted=True, minutes=5, cluster_uid="bbbb"))
    snapshot = _index(tmp_path).snapshot()
    assert [r["cluster"] for r in snapshot.runs] == ["bbbb", "aaaa"]
    refuted = [f for f in snapshot.findings if f["kind"] == "refuted"]
    assert {(f["cluster"], f["occurrences"]) for f in refuted} == {("aaaa", 1), ("bbbb", 1)}
    # Once in each of two clusters is not the same weakness twice.
    assert not [f for f in snapshot.findings if f["kind"] == "repeated_refutation"]


def test_runs_from_before_the_cluster_was_recorded_join_the_only_one_known(tmp_path: Path) -> None:
    store(tmp_path, result(refuted=True, minutes=0))
    store(tmp_path, result(refuted=True, minutes=5, cluster_uid="aaaa"))
    snapshot = _index(tmp_path).snapshot()
    assert [r["cluster"] for r in snapshot.runs] == ["aaaa", "aaaa"]
    assert [f["kind"] for f in snapshot.findings if f["occurrences"] == 2]


def test_runs_without_a_cluster_stay_apart_when_there_are_two_to_choose_from(
    tmp_path: Path,
) -> None:
    for minutes, uid in enumerate((None, "aaaa", "bbbb")):
        store(tmp_path, result(minutes=minutes, cluster_uid=uid))
    assert [r["cluster"] for r in _index(tmp_path).snapshot().runs] == ["bbbb", "aaaa", None]


def test_an_abort_that_was_expected_is_not_a_finding(tmp_path: Path) -> None:
    for minutes in (0, 5):
        store(tmp_path, result(refuted=True, expect="aborted", minutes=minutes))
    assert _index(tmp_path).snapshot().findings == []


def test_a_run_by_share_of_a_workload() -> None:
    radius = {
        "namespace": "shop",
        "workloadRef": {"kind": "Deployment", "name": "web"},
        "percent": 50,
    }
    found = summarise("demo/1", record(result(experiment=experiment(blastRadius=radius))))
    assert (found["selector"], found["percent"]) == ("deployment/web", 50)
    assert summarise("demo/2", record(result()))["percent"] is None
