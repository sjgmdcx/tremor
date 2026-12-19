from __future__ import annotations

import json
from pathlib import Path

from tremor.report import write_report
from tremor.runner import RunResult, run_experiment
from tremor.schema import parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber


def _result(valid_yaml: str, prober: FakeProber | None = None) -> RunResult:
    clock = FakeClock()
    return run_experiment(
        parse_experiment(valid_yaml),
        FakeEngine(),
        prober=prober or FakeProber(),
        sleep=clock.sleep,
        clock=clock,
    )


def test_writes_json_and_markdown(valid_yaml: str, tmp_path: Path) -> None:
    json_path, md_path = write_report(_result(valid_yaml), tmp_path)

    assert json_path.parent == md_path.parent
    assert json_path.parent.parent == tmp_path / "demo-survives-pod-loss"
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["status"] == "completed"
    assert data["verdict"] == "held"
    assert data["injection"]["targets"] == ["demo-a"]
    assert data["restore"]["ok"] is True

    md = md_path.read_text(encoding="utf-8")
    assert md.startswith("# demo-survives-pod-loss")
    assert "**Verdict:** held" in md
    assert "**Status:** completed" in md
    assert "Deleting one demo pod" in md
    assert "`demo-a`" in md
    assert "## Restore" in md
    assert "## Probe timeline" in md


def test_probe_summary_counts_passes_and_failures(valid_yaml: str, tmp_path: Path) -> None:
    prober = FakeProber(script={"error-rate-low": [True, True, False, True]})
    _, md_path = write_report(_result(valid_yaml, prober), tmp_path)
    md = md_path.read_text(encoding="utf-8")

    # Summary row per probe: name | type | before | during pass/total | after
    assert "| error-rate-low | prometheus | pass | 5/6 | pass |" in md
    assert "| demo-responds | http | pass | 6/6 | pass |" in md


def test_aborted_report_names_reason(valid_yaml: str, tmp_path: Path) -> None:
    prober = FakeProber(script={"demo-responds": [True, False, False, True]})
    _, md_path = write_report(_result(valid_yaml, prober), tmp_path)
    md = md_path.read_text(encoding="utf-8")

    assert "**Status:** aborted" in md
    assert "**Verdict:** refuted" in md
    assert "**Abort reason:**" in md
    assert "scripted failure" in md


def test_two_runs_do_not_overwrite(valid_yaml: str, tmp_path: Path) -> None:
    first = write_report(_result(valid_yaml), tmp_path)
    second = write_report(_result(valid_yaml), tmp_path)
    assert first[0] != second[0]
    assert first[0].exists()
    assert second[0].exists()


def test_report_json_is_a_versioned_run_record(valid_yaml: str, tmp_path: Path) -> None:
    clock = FakeClock()
    result = run_experiment(
        parse_experiment(valid_yaml),
        FakeEngine(),
        prober=FakeProber(),
        sleep=clock.sleep,
        clock=clock,
        context="kind-tremor",
        expect="aborted",
        started_by="simon",
    )
    json_path, _ = write_report(result, tmp_path)
    data = json.loads(json_path.read_text(encoding="utf-8"))

    assert data["schemaVersion"] == 1
    assert data["context"] == "kind-tremor"
    assert data["expect"] == "aborted"
    assert data["startedBy"] == "simon"


def test_run_record_defaults(valid_yaml: str, tmp_path: Path) -> None:
    json_path, _ = write_report(_result(valid_yaml), tmp_path)
    data = json.loads(json_path.read_text(encoding="utf-8"))

    assert data["schemaVersion"] == 1
    assert data["context"] is None
    assert data["expect"] == "held"
    assert data["startedBy"] is None
