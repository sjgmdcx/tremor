"""CLI behaviour for node faults: the shared allowlist, engine choice and manual restore."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli, mcp_server
from tremor.engines.base import RestoreResult, TargetSnapshot
from tremor.engines.registry import EngineRequest, EngineSpec
from tremor.report import render_markdown
from tremor.runner import run_experiment
from tremor.schema import Experiment, parse_experiment
from tremor.toolconfig import CONFIG_ENV

from .fakes import FakeClock, FakeEngine, FakeProber

CONTEXT = "kind-tremor-nodes"


@pytest.fixture(autouse=True)
def _fake_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)


def _node_yaml(valid_yaml: str) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": "node-drain"}
    data["nodes"] = {"names": ["worker-1"]}
    return str(yaml.safe_dump(data))


@pytest.fixture
def node_file(tmp_path: Path, valid_yaml: str) -> Path:
    path = tmp_path / "node.yaml"
    path.write_text(_node_yaml(valid_yaml), encoding="utf-8")
    return path


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv(CONFIG_ENV, str(path))


@dataclass
class Built:
    engine: Any = None
    calls: int = 0


def _patch(monkeypatch: pytest.MonkeyPatch, engine: Any) -> Built:
    built = Built(engine=engine)

    def fake_build(request: EngineRequest, spec: EngineSpec) -> Any:
        built.calls += 1
        return engine

    monkeypatch.setattr(cli, "build_engine", fake_build)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    return built


def test_node_fault_refused_without_an_allowlist(
    node_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "absent.yaml"))
    built = _patch(monkeypatch, FakeEngine())
    code = cli.main(["run", str(node_file), "--context", CONTEXT, "--yes"])
    assert code == 2
    assert "allowlist" in capsys.readouterr().err
    assert built.calls == 0


def test_node_fault_runs_in_an_allowlisted_context(
    node_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, f"allowedContexts: [{CONTEXT}]\n")
    built = _patch(monkeypatch, FakeEngine())
    out = tmp_path / "reports"
    code = cli.main(
        ["run", str(node_file), "--context", CONTEXT, "--yes", "--report-dir", str(out)]
    )
    assert code == 0
    assert built.calls == 1
    record = json.loads(next(out.rglob("report.json")).read_text(encoding="utf-8"))
    assert record["context"] == CONTEXT


def test_current_context_is_resolved_and_checked(
    node_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, f"allowedContexts: [{CONTEXT}]\n")
    _patch(monkeypatch, FakeEngine())
    monkeypatch.setattr(cli, "current_context", lambda: CONTEXT)
    out = tmp_path / "reports"
    assert cli.main(["run", str(node_file), "--yes", "--report-dir", str(out)]) == 0
    record = json.loads(next(out.rglob("report.json")).read_text(encoding="utf-8"))
    assert record["context"] == CONTEXT


def test_unknown_current_context_is_refused(
    node_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _config(tmp_path, monkeypatch, f"allowedContexts: [{CONTEXT}]\n")
    _patch(monkeypatch, FakeEngine())
    monkeypatch.setattr(cli, "current_context", lambda: None)
    assert cli.main(["run", str(node_file), "--yes"]) == 2
    assert "cannot tell" in capsys.readouterr().err


def test_dry_run_also_needs_the_allowlist(
    node_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "absent.yaml"))
    _patch(monkeypatch, FakeEngine())
    assert cli.main(["run", str(node_file), "--context", CONTEXT, "--dry-run"]) == 2


def test_chaos_mesh_engine_refuses_node_faults(
    node_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _config(tmp_path, monkeypatch, f"allowedContexts: [{CONTEXT}]\n")
    _patch(monkeypatch, FakeEngine())
    code = cli.main(
        ["run", str(node_file), "--context", CONTEXT, "--engine", "chaos-mesh", "--yes"]
    )
    assert code == 2
    assert "node" in capsys.readouterr().err


def test_invalid_tool_config_is_a_usage_error(
    node_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _config(tmp_path, monkeypatch, "allowedContext: [typo]\n")
    _patch(monkeypatch, FakeEngine())
    assert cli.main(["run", str(node_file), "--context", CONTEXT, "--yes"]) == 2
    assert "tool config" in capsys.readouterr().err


@dataclass
class StuckEngine(FakeEngine):
    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        return RestoreResult(
            ok=False,
            detail="could not undo: uncordon worker-1",
            waited_seconds=30.0,
            manual_actions=[f"kubectl --context {CONTEXT} uncordon worker-1"],
        )


def test_manual_restore_steps_are_printed(
    node_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _config(tmp_path, monkeypatch, f"allowedContexts: [{CONTEXT}]\n")
    _patch(monkeypatch, StuckEngine())
    code = cli.main(
        ["run", str(node_file), "--context", CONTEXT, "--yes", "--report-dir", str(tmp_path)]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "MANUAL RESTORE NEEDED" in err
    assert f"kubectl --context {CONTEXT} uncordon worker-1" in err


def test_report_lists_manual_steps_and_node_targets(valid_yaml: str) -> None:
    clock = FakeClock()
    result = run_experiment(
        parse_experiment(_node_yaml(valid_yaml)),
        StuckEngine(),
        prober=FakeProber(),
        sleep=clock.sleep,
        clock=clock,
    )
    md = render_markdown(result)
    assert "## Manual restore needed" in md
    assert f"kubectl --context {CONTEXT} uncordon worker-1" in md
    assert "Drained:" in md
    assert "| Nodes | `worker-1` |" in md


def test_plan_lists_the_nodes(node_file: Path, tmp_path: Path, capsys: Any) -> None:
    assert cli.main(["plan", str(node_file), "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["nodes"] == ["worker-1"]
    assert cli.main(["plan", str(node_file)]) == 0
    assert "node(s) worker-1" in capsys.readouterr().out


def test_mcp_run_tool_uses_the_shared_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, "allowedContexts: [from-config]\n")
    seen: dict[str, Any] = {}

    class Capture:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)

    monkeypatch.setattr(mcp_server, "MCPServer", Capture)
    monkeypatch.setattr(mcp_server, "serve", lambda *a: None)
    assert cli.main(["mcp", "--allow-context", "from-flag"]) == 0
    assert seen["allowed_contexts"] == ["from-config", "from-flag"]
