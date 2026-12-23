"""``tremor run`` outside a change window: refused, and the refusal is on record."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.findings import derive_findings, load_records
from tremor.schema import load_experiment

from .fakes import FakeClock, FakeEngine, FakeProber
from .freezes import frozen_today, use_config


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    clock = FakeClock()
    engine = FakeEngine()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": engine)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    return engine


def _run(file: Path, out: Path, *extra: str) -> int:
    return cli.main(["run", str(file), "--yes", "--report-dir", str(out), *extra])


def _report(out: Path) -> dict[str, Any]:
    (path,) = out.rglob("report.json")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def test_run_in_a_freeze_is_refused_and_recorded(
    engine: FakeEngine,
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    use_config(tmp_path, monkeypatch, frozen_today())
    out = tmp_path / "reports"
    assert _run(experiment_file, out, "--json") == 2
    assert engine.calls == []
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "refused"
    assert summary["exitCode"] == 2
    assert "release-week" in summary["error"]
    report = _report(out)
    assert report["status"] == "refused"
    assert report["verdict"] == "inconclusive"
    assert "release-week" in report["error"]
    assert report["injection"] is None
    assert "release-week" in next(out.rglob("report.md")).read_text(encoding="utf-8")


def test_refusal_is_the_same_whatever_outcome_was_expected(
    engine: FakeEngine, experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_config(tmp_path, monkeypatch, frozen_today())
    assert _run(experiment_file, tmp_path / "reports", "--expect", "aborted") == 2


def test_dry_run_is_not_limited(
    engine: FakeEngine, experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_config(tmp_path, monkeypatch, frozen_today())
    assert _run(experiment_file, tmp_path / "reports", "--dry-run") == 0


def test_refused_run_is_neither_a_finding_nor_an_execution(
    engine: FakeEngine, experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_config(tmp_path, monkeypatch, frozen_today())
    approvals, out = tmp_path / "approvals", tmp_path / "reports"
    args = ["--approvals-dir", str(approvals)]
    assert cli.main(["approve", str(experiment_file), "--by", "alice", *args]) == 0
    assert _run(experiment_file, out, "--approved", *args) == 2
    report = _report(out)
    assert report["approvedBy"] == "alice"
    assert report["lifecycleState"] == "review"
    exp = load_experiment(experiment_file)
    state = cli.lifecycle_of(str(experiment_file), exp, str(approvals), str(out))
    assert state.value == "review"
    records, _ = load_records(out)
    assert derive_findings(records) == []
