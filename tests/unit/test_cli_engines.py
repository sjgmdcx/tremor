"""Engine choice from the command line, the runner and the MCP server."""

from __future__ import annotations

import json
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.configcheck import check_config
from tremor.engines import registry as reg
from tremor.engines.base import UndoAction
from tremor.ledger import recover
from tremor.mcp_server import MCPServer
from tremor.toolconfig import CONFIG_ENV

from . import plugin_engine
from .fakes import FakeProber

PLUGIN = "tests.unit.plugin_engine:ENGINE"
LATENCY = {"type": "network-latency", "latency": "200ms"}
SCALE = {
    "type": "scale-down",
    "workload": {"kind": "Deployment", "name": "demo"},
    "replicas": 1,
}


@pytest.fixture(autouse=True)
def _clean() -> None:
    plugin_engine.BUILT.clear()
    plugin_engine.UNDONE.clear()


@pytest.fixture
def no_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    def touched(*_: Any, **__: Any) -> None:
        pytest.fail("the cluster was touched")

    for seam in (
        "build_engine",
        "build_ledger_store",
        "build_kill_switch",
        "read_cluster_uid",
        "build_prober",
    ):
        monkeypatch.setattr(cli, seam, touched)


def _file(tmp_path: Path, valid_yaml: str, fault: dict[str, Any], **radius: Any) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"].update(radius)
    path = tmp_path / "e.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return str(path)


def _use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any]) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv(CONFIG_ENV, str(path))
    return path


@pytest.mark.usefixtures("no_cluster")
@pytest.mark.parametrize("command", [["validate"], ["plan"], ["run", "--yes"]])
def test_a_pinned_engine_that_cannot_run_the_fault_is_rejected(
    tmp_path: Path, valid_yaml: str, capsys: Any, command: list[str]
) -> None:
    path = _file(tmp_path, valid_yaml, {**SCALE, "engine": "chaos-mesh"})
    assert cli.main([*command, path]) == 2
    assert "the chaos-mesh engine cannot run scale-down" in capsys.readouterr().err


@pytest.mark.usefixtures("no_cluster")
@pytest.mark.parametrize("command", [["validate"], ["plan"], ["run", "--yes"]])
def test_an_unsupported_flag_is_rejected(
    tmp_path: Path, valid_yaml: str, capsys: Any, command: list[str]
) -> None:
    path = _file(tmp_path, valid_yaml, LATENCY)
    assert cli.main([*command, path, "--engine", "kubernetes"]) == 2
    assert "the kubernetes engine cannot run network-latency" in capsys.readouterr().err


@pytest.mark.usefixtures("no_cluster")
def test_a_field_the_engine_ignores_is_rejected_by_validate(
    tmp_path: Path, valid_yaml: str, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    _use(tmp_path, monkeypatch, {"engines": {"load": {"acme": PLUGIN}, "default": "acme"}})
    path = _file(tmp_path, valid_yaml, {**LATENCY, "jitter": "10ms"})
    assert cli.main(["validate", path]) == 2
    assert "fault.jitter" in capsys.readouterr().err


@pytest.mark.usefixtures("no_cluster")
def test_a_sound_file_with_no_engine_named_is_valid_with_a_note(
    tmp_path: Path, valid_yaml: str, capsys: Any
) -> None:
    path = _file(tmp_path, valid_yaml, LATENCY)
    assert cli.main(["validate", path]) == 0
    assert "--engine chaos-mesh" in capsys.readouterr().err
    assert cli.main(["plan", path, "--json"]) == 0
    engine = json.loads(capsys.readouterr().out)["engine"]
    assert engine["name"] is None
    assert "chaos-mesh" in engine["problem"]


@pytest.mark.usefixtures("no_cluster")
def test_plan_shows_the_engine_and_what_it_can_undo(
    tmp_path: Path, valid_yaml: str, capsys: Any
) -> None:
    path = _file(tmp_path, valid_yaml, LATENCY)
    assert cli.main(["plan", path, "--engine", "chaos-mesh"]) == 0
    out = capsys.readouterr().out
    assert "chaos-mesh, chosen by --engine" in out
    assert cli.main(["plan", path, "--engine", "chaos-mesh", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["engine"] == {
        "name": "chaos-mesh",
        "chosenBy": "--engine",
        "needs": "Chaos Mesh installed in the cluster",
        "halt": True,
        "undo": "reverts",
    }


def test_a_run_uses_an_engine_from_outside_and_records_why(
    tmp_path: Path, valid_yaml: str, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    config = {"engines": {"load": {"acme": PLUGIN}, "prefer": {"network-latency": "acme"}}}
    _use(tmp_path, monkeypatch, config)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    path = _file(tmp_path, valid_yaml, LATENCY)
    out = str(tmp_path / "reports")
    args = ["run", path, "--yes", "--context", "kind-x", "--json", "--dry-run"]
    code = cli.main([*args, "--report-dir", out])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    report = json.loads(Path(json.loads(captured.out)["reportJson"]).read_text(encoding="utf-8"))
    assert (report["engine"], report["engineChosenBy"]) == ("acme", "engines.prefer")
    (request,) = plugin_engine.BUILT
    assert request.context == "kind-x"
    assert request.experiment.fault.type == "network-latency"
    assert request.config.engines.prefer == {"network-latency": "acme"}


def test_recover_finds_the_undo_of_an_engine_from_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(tmp_path, monkeypatch, {"engines": {"load": {"acme": PLUGIN}}})
    undoers = cli.build_undoers("kind-x")
    action = UndoAction(kind="acme/remove-rule", label="remove the rule", manual="acme rm")
    assert undoers["acme/remove-rule"](action) == ("undone", "put back")
    assert plugin_engine.UNDONE == [("kind-x", "remove the rule")]
    for unknown in ("acme/other", "gone/step", "no-such-step"):
        with pytest.raises(KeyError):
            undoers[unknown]


def test_recovery_explains_an_engine_that_is_gone(tmp_path: Path, memory_ledger: Any) -> None:
    from datetime import datetime, timedelta, timezone

    from tremor.ledger import LedgerEntry

    now = datetime.now(timezone.utc)
    action = UndoAction(kind="gone/step", label="undo it", manual="by hand")
    memory_ledger.create(
        LedgerEntry(
            run_id="r1",
            experiment="e",
            engine="gone",
            fault_type="network-latency",
            holder="h",
            opened_at=now - timedelta(hours=2),
            expires_at=now - timedelta(hours=1),
            actions=[action],
        )
    )
    (report,) = recover(memory_ledger, cli.build_undoers(None), by="me")
    assert report.decision == "incomplete"
    assert "gone" in report.outcomes[0].detail


def test_engines_lists_what_each_can_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    broken = EntryPoint(name="broken", value="no.such:ENGINE", group=reg.ENTRY_POINT_GROUP)
    monkeypatch.setattr(reg, "_entry_points", lambda: [broken])
    _use(tmp_path, monkeypatch, {"engines": {"load": {"acme": PLUGIN}}})
    assert cli.main(["engines"]) == 1
    text = capsys.readouterr()
    assert "scale-down" in text.out
    assert "broken" in text.err
    assert cli.main(["engines", "--json"]) == 1
    listed = {e["name"]: e for e in json.loads(capsys.readouterr().out)["engines"]}
    assert listed["acme"]["source"] == "engines.load"
    assert listed["acme"]["faults"]["pod-delete"] == {
        "halt": False,
        "undo": "heals",
        "fields": ["blastRadius.labelSelector", "blastRadius.maxPods"],
    }
    assert "no.such" in listed["broken"]["problem"]


def test_config_check_names_an_engine_that_is_not_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {
        "engines": {
            "load": {"acme": PLUGIN, "lost": "no.such:ENGINE"},
            "prefer": {"network-latency": "acme", "pod-delete": "elsewhere"},
        },
        "runner": {"engine": "missing"},
    }
    report = check_config(_use(tmp_path, monkeypatch, config), {})
    warned = {p.key for p in report.warnings}
    assert {"engines.load.lost", "engines.prefer.pod-delete", "runner.engine"} <= warned
    assert "engines.prefer.network-latency" not in warned
    assert report.valid


def test_config_check_refuses_a_preference_the_engine_cannot_meet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {"engines": {"prefer": {"scale-down": "chaos-mesh"}}}
    report = check_config(_use(tmp_path, monkeypatch, config), {})
    assert [p.key for p in report.errors] == ["engines.prefer.scale-down"]


def test_the_mcp_tools_reject_the_same_pairs(tmp_path: Path, valid_yaml: str) -> None:
    server = MCPServer(
        report_dir=tmp_path, findings_dir=tmp_path, approvals_dir=tmp_path, experiments_dir=tmp_path
    )

    def call(tool: str, path: str) -> dict[str, Any]:
        return server._call(tool, {"file": path})

    bad = _file(tmp_path, valid_yaml, {**SCALE, "engine": "chaos-mesh"})
    answer = json.loads(call("validate", bad)["content"][0]["text"])
    assert answer["valid"] is False
    assert "cannot run scale-down" in answer["errors"][0]
    assert call("plan", bad)["isError"] is True

    unnamed = _file(tmp_path, valid_yaml, LATENCY)
    answer = json.loads(call("validate", unnamed)["content"][0]["text"])
    assert answer["valid"] is True
    assert "chaos-mesh" in answer["warnings"][0]
