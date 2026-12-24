"""CLI behaviour for workload faults: engine choice, wording, the report and recover."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.engines.base import Engine
from tremor.engines.builtin import KUBERNETES
from tremor.engines.registry import EngineRequest, EngineSpec
from tremor.engines.workloads import WorkloadEngine
from tremor.report import render_markdown
from tremor.runner import run_experiment
from tremor.schema import parse_experiment
from tremor.toolconfig import ToolConfig

from .fakes import FakeClock, FakePolicyApi, FakeProber
from .ledger_fakes import MemoryStore
from .workload_fakes import FakeAppsApi, FakeAutoscalingApi, SelectingCoreApi, make_workload

WORKLOAD = {"kind": "Deployment", "name": "demo"}
FAULTS = [
    pytest.param({"type": "scale-down", "workload": WORKLOAD, "replicas": 0}, id="scale-down"),
    pytest.param({"type": "rollout-restart", "workload": WORKLOAD}, id="rollout-restart"),
]


def _text(valid_yaml: str, fault: dict[str, Any]) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"]["maxPods"] = 3
    return str(yaml.safe_dump(data))


@pytest.fixture
def apps(monkeypatch: pytest.MonkeyPatch) -> FakeAppsApi:
    core, clock = SelectingCoreApi(pods=[]), FakeClock()
    api = FakeAppsApi(core=core)
    api.add("deployment", make_workload())

    def build(request: EngineRequest, spec: EngineSpec) -> Engine:
        return WorkloadEngine(
            core, api, FakeAutoscalingApi(), FakePolicyApi(), sleep=clock.sleep, clock=clock
        )

    monkeypatch.setattr(cli, "build_engine", build)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    return api


@pytest.mark.parametrize("fault", FAULTS)
def test_run_holds_and_closes_the_ledger(
    valid_yaml: str,
    fault: dict[str, Any],
    apps: FakeAppsApi,
    memory_ledger: MemoryStore,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "exp.yaml"
    path.write_text(_text(valid_yaml, fault), encoding="utf-8")
    code = cli.main(["run", str(path), "--yes", "--json", "--report-dir", str(tmp_path / "r")])
    summary = json.loads(capsys.readouterr().out)
    assert code == 0, summary
    assert summary["verdict"] == "held"
    assert summary["ledgerState"] == "closed"
    assert len(apps.patches) >= 1
    assert apps.workloads[("deployment", "demo")]["spec"]["replicas"] == 3
    assert memory_ledger.entries == {}


@pytest.mark.parametrize("fault", FAULTS)
def test_chaos_mesh_cannot_run_workload_faults(
    valid_yaml: str,
    fault: dict[str, Any],
    apps: FakeAppsApi,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "exp.yaml"
    path.write_text(_text(valid_yaml, fault), encoding="utf-8")
    code = cli.main(["run", str(path), "--yes", "--engine", "chaos-mesh"])
    assert code == 2
    assert "the chaos-mesh engine cannot run" in capsys.readouterr().err
    assert apps.patches == []


def test_the_prompt_names_the_workload(valid_yaml: str) -> None:
    down = parse_experiment(
        _text(valid_yaml, {"type": "scale-down", "workload": WORKLOAD, "replicas": 1})
    )
    assert "scale-down of deployment/demo to 1 replicas" in cli._target_text(down)
    restart = parse_experiment(_text(valid_yaml, {"type": "rollout-restart", "workload": WORKLOAD}))
    text = cli._target_text(restart)
    assert "rollout-restart of deployment/demo" in text
    assert "namespace 'tremor-demo'" in text


@pytest.mark.parametrize(("fault", "verb"), [(FAULTS[0], "Scaled down"), (FAULTS[1], "Restarted")])
def test_the_report_says_what_was_done(
    valid_yaml: str, fault: Any, verb: str, apps: FakeAppsApi
) -> None:
    exp = parse_experiment(_text(valid_yaml, fault.values[0]))
    clock = FakeClock()
    engine = cli.build_engine(EngineRequest(None, exp, ToolConfig()), KUBERNETES)
    result = run_experiment(exp, engine, prober=FakeProber(), sleep=clock.sleep, clock=clock)
    assert f"{verb}: `deployment/demo`." in render_markdown(result)


def test_recover_knows_both_undo_steps() -> None:
    assert {"restore-replicas", "undo-restart"} <= set(cli.build_undoers(None))
