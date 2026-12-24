"""Control-plane faults in the runner and CLI: opt-in, allowlist and the report written first."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.engines.base import Injection, RestoreResult, TargetSnapshot
from tremor.engines.registry import EngineRequest, EngineSpec
from tremor.findings import derive_findings, load_records
from tremor.report import render_markdown
from tremor.runner import RunStatus, Verdict, run_experiment
from tremor.schema import Experiment, parse_experiment
from tremor.toolconfig import CONFIG_ENV

from .fakes import FakeClock, FakeEngine, FakeProber

CONTEXT = "kind-tremor"
MANUAL = "docker exec tremor-control-plane mv /a /b"


@pytest.fixture(autouse=True)
def _fake_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)


def _cp_yaml(valid_yaml: str) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": "control-plane-stop", "component": "kube-controller-manager"}
    return str(yaml.safe_dump(data))


@pytest.fixture
def cp_file(tmp_path: Path, valid_yaml: str) -> Path:
    path = tmp_path / "cp.yaml"
    path.write_text(_cp_yaml(valid_yaml), encoding="utf-8")
    return path


@pytest.fixture
def cp_exp(valid_yaml: str) -> Experiment:
    return parse_experiment(_cp_yaml(valid_yaml))


@dataclass
class PlanningEngine(FakeEngine):
    """A fake engine that also offers the manual restore steps before injecting."""

    seen_on_inject: list[Any] = field(default_factory=list)
    report_dir: Path | None = None

    def planned_restore(self, experiment: Experiment) -> list[str]:
        return [MANUAL]

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        if self.report_dir is not None:
            self.seen_on_inject = [
                json.loads(p.read_text(encoding="utf-8"))
                for p in self.report_dir.rglob("report.json")
            ]
        return super().inject(experiment, dry_run=dry_run)


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv(CONFIG_ENV, str(path))


ENABLED = f"allowedContexts: [{CONTEXT}]\ncontrolPlaneFaults:\n  enabled: true\n"


@dataclass
class Built:
    calls: int = 0


def _patch(monkeypatch: pytest.MonkeyPatch, engine: Any) -> Built:
    built = Built()

    def fake_build(request: EngineRequest, spec: EngineSpec) -> Any:
        built.calls += 1
        return engine

    monkeypatch.setattr(cli, "build_engine", fake_build)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    return built


# --- runner ---------------------------------------------------------------------------


def test_checkpoint_is_written_before_injection(cp_exp: Experiment) -> None:
    seen: list[Any] = []
    engine = PlanningEngine()

    def checkpoint(result: Any) -> None:
        seen.append((result, list(engine.calls)))

    clock = FakeClock()
    result = run_experiment(
        cp_exp, engine, prober=FakeProber(), checkpoint=checkpoint, sleep=clock.sleep, clock=clock
    )
    assert result.status is RunStatus.COMPLETED
    assert len(seen) == 1
    record, calls_so_far = seen[0]
    assert "inject(dry_run=False)" not in calls_so_far
    assert record.status is RunStatus.IN_PROGRESS
    assert record.verdict is Verdict.INCONCLUSIVE
    assert record.restore is not None
    assert record.restore.manual_actions == [MANUAL]


def test_no_checkpoint_on_a_dry_run(cp_exp: Experiment) -> None:
    seen: list[Any] = []
    clock = FakeClock()
    run_experiment(
        cp_exp,
        PlanningEngine(),
        prober=FakeProber(),
        dry_run=True,
        checkpoint=seen.append,
        sleep=clock.sleep,
        clock=clock,
    )
    assert seen == []


def test_no_injection_if_the_checkpoint_cannot_be_written(cp_exp: Experiment) -> None:
    engine = PlanningEngine()

    def checkpoint(result: Any) -> None:
        raise OSError("disk full")

    clock = FakeClock()
    result = run_experiment(
        cp_exp, engine, prober=FakeProber(), checkpoint=checkpoint, sleep=clock.sleep, clock=clock
    )
    assert result.status is RunStatus.FAILED
    assert "disk full" in (result.error or "")
    assert not any(c.startswith("inject") for c in engine.calls)
    assert "restore" not in engine.calls


def test_in_progress_record_yields_no_findings(cp_exp: Experiment, tmp_path: Path) -> None:
    seen: list[Any] = []
    clock = FakeClock()
    run_experiment(
        cp_exp,
        PlanningEngine(),
        prober=FakeProber(),
        checkpoint=seen.append,
        sleep=clock.sleep,
        clock=clock,
    )
    from tremor.report import write_report

    write_report(seen[0], tmp_path)
    records, skipped = load_records(tmp_path)
    assert skipped == 0
    assert derive_findings(records) == []


def test_in_progress_markdown_says_what_to_do(cp_exp: Experiment) -> None:
    seen: list[Any] = []
    clock = FakeClock()
    run_experiment(
        cp_exp,
        PlanningEngine(),
        prober=FakeProber(),
        checkpoint=seen.append,
        sleep=clock.sleep,
        clock=clock,
    )
    text = render_markdown(seen[0])
    assert "in-progress" in text
    assert MANUAL in text


def test_report_verb_for_control_plane_stop(cp_exp: Experiment) -> None:
    clock = FakeClock()
    result = run_experiment(
        cp_exp, PlanningEngine(), prober=FakeProber(), sleep=clock.sleep, clock=clock
    )
    assert "Stopped:" in render_markdown(result)


# --- CLI ------------------------------------------------------------------------------


def test_refused_without_opt_in(
    cp_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _config(tmp_path, monkeypatch, f"allowedContexts: [{CONTEXT}]\n")
    built = _patch(monkeypatch, PlanningEngine())
    assert cli.main(["run", str(cp_file), "--context", CONTEXT, "--yes"]) == 2
    assert "controlPlaneFaults.enabled" in capsys.readouterr().err
    assert built.calls == 0


def test_refused_outside_the_allowlist(
    cp_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _config(tmp_path, monkeypatch, "controlPlaneFaults:\n  enabled: true\n")
    built = _patch(monkeypatch, PlanningEngine())
    assert cli.main(["run", str(cp_file), "--context", CONTEXT, "--yes"]) == 2
    assert "allowlist" in capsys.readouterr().err
    assert built.calls == 0


def test_dry_run_also_needs_opt_in(
    cp_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "absent.yaml"))
    built = _patch(monkeypatch, PlanningEngine())
    assert cli.main(["run", str(cp_file), "--context", CONTEXT, "--dry-run"]) == 2
    assert built.calls == 0


def test_chaos_mesh_engine_refuses_control_plane_faults(
    cp_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _config(tmp_path, monkeypatch, ENABLED)
    built = _patch(monkeypatch, PlanningEngine())
    code = cli.main(["run", str(cp_file), "--context", CONTEXT, "--yes", "--engine", "chaos-mesh"])
    assert code == 2
    assert "cannot run control-plane-stop" in capsys.readouterr().err
    assert built.calls == 0


def test_run_writes_the_report_before_injecting_and_finishes_it_in_place(
    cp_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, ENABLED)
    out = tmp_path / "reports"
    engine = PlanningEngine(report_dir=out)
    _patch(monkeypatch, engine)
    code = cli.main(["run", str(cp_file), "--context", CONTEXT, "--yes", "--report-dir", str(out)])
    assert code == 0
    assert [r["status"] for r in engine.seen_on_inject] == ["in-progress"]
    assert engine.seen_on_inject[0]["restore"]["manualActions"] == [MANUAL]
    reports = list(out.rglob("report.json"))
    assert len(reports) == 1, "the final report must replace the in-progress one"
    final = json.loads(reports[0].read_text(encoding="utf-8"))
    assert final["status"] == "completed"
    assert (reports[0].parent / "report.md").read_text(encoding="utf-8").count("in-progress") == 0


def test_failed_restore_prints_manual_steps(
    cp_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _config(tmp_path, monkeypatch, ENABLED)

    @dataclass
    class Failing(PlanningEngine):
        def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
            return RestoreResult(
                ok=False, detail="docker down", waited_seconds=60, manual_actions=[MANUAL]
            )

    _patch(monkeypatch, Failing())
    out = tmp_path / "reports"
    assert cli.main(["run", str(cp_file), "--context", CONTEXT, "--yes", "--report-dir", str(out)])
    assert MANUAL in capsys.readouterr().err


def test_plan_names_the_component(cp_file: Path, capsys: Any) -> None:
    assert cli.main(["plan", str(cp_file), "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["fault"] == "control-plane-stop"
    assert plan["controlPlane"] == {"component": "kube-controller-manager", "node": None}
