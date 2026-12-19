from __future__ import annotations

import json
from pathlib import Path

import pytest

from tremor.runner import RunStatus, run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeEngine


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml)


def test_completed_run_waits_for_duration_and_snapshots(experiment: Experiment) -> None:
    engine = FakeEngine()
    slept: list[float] = []

    result = run_experiment(experiment, engine, sleep=slept.append)

    assert result.status is RunStatus.COMPLETED
    assert sum(slept) == experiment.duration_seconds
    assert engine.calls == ["snapshot", "inject(dry_run=False)", "snapshot"]
    assert result.injection is not None
    assert result.injection.targets == ["demo-a"]
    assert result.before is not None
    assert result.after is not None
    assert result.error is None
    assert result.finished_at >= result.started_at


def test_dry_run_skips_wait(experiment: Experiment) -> None:
    engine = FakeEngine()
    slept: list[float] = []

    result = run_experiment(experiment, engine, sleep=slept.append, dry_run=True)

    assert result.status is RunStatus.COMPLETED
    assert result.dry_run
    assert slept == []
    assert "inject(dry_run=True)" in engine.calls


def test_engine_failure_marks_run_failed_and_still_snapshots(experiment: Experiment) -> None:
    engine = FakeEngine(fail_inject=True)

    result = run_experiment(experiment, engine, sleep=lambda _: None)

    assert result.status is RunStatus.FAILED
    assert result.error is not None
    assert "injection exploded" in result.error
    assert engine.calls[-1] == "snapshot"


def test_interrupt_during_wait_aborts_and_halts(experiment: Experiment) -> None:
    engine = FakeEngine()

    def interrupted_sleep(_: float) -> None:
        raise KeyboardInterrupt

    result = run_experiment(experiment, engine, sleep=interrupted_sleep)

    assert result.status is RunStatus.ABORTED
    assert "halt" in engine.calls
    assert result.halt_note == "nothing to halt"
    assert result.after is not None


def test_probes_are_recorded_as_not_evaluated_yet(experiment: Experiment) -> None:
    result = run_experiment(experiment, FakeEngine(), sleep=lambda _: None)

    assert [p.name for p in result.probes] == ["demo-responds", "error-rate-low"]
    assert all(p.outcome == "not-evaluated" for p in result.probes)


def test_result_is_json_serialisable(experiment: Experiment, tmp_path: Path) -> None:
    result = run_experiment(experiment, FakeEngine(), sleep=lambda _: None)
    data = json.loads(result.model_dump_json())
    assert data["status"] == "completed"
    assert data["experiment"]["metadata"]["name"] == "demo-survives-pod-loss"
