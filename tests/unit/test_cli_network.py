"""CLI behaviour for network faults: the engine they need, and what an approver is shown."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.engines.registry import EngineRequest, EngineSpec
from tremor.report import render_markdown
from tremor.runner import run_experiment
from tremor.schema import parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber
from .ledger_fakes import MemoryStore

LATENCY = {"type": "network-latency", "latency": "200ms", "peer": {"labelSelector": "app=db"}}
SUMMARY = "200ms latency on traffic to and from pods matching 'app=db'"


def _yaml(valid_yaml: str, fault: dict[str, Any]) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    return str(yaml.safe_dump(data))


@pytest.fixture
def network_file(tmp_path: Path, valid_yaml: str) -> Path:
    path = tmp_path / "network.yaml"
    path.write_text(_yaml(valid_yaml, LATENCY), encoding="utf-8")
    return path


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    names: list[str] = []

    def build(request: EngineRequest, spec: EngineSpec) -> FakeEngine:
        names.append(spec.name)
        return FakeEngine(name=spec.name)

    monkeypatch.setattr(cli, "build_engine", build)
    return names


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_the_native_engine_is_refused_before_anything_happens(
    network_file: Path,
    tmp_path: Path,
    built: list[str],
    memory_ledger: MemoryStore,
    capsys: Any,
    extra: list[str],
) -> None:
    reports = tmp_path / "reports"
    argv = ["run", str(network_file), "--yes", "--report-dir", str(reports), *extra]
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert "--engine chaos-mesh" in err
    assert "nothing was run" in err
    assert built == []
    assert memory_ledger.list() == []
    assert not reports.exists()


def test_it_runs_through_chaos_mesh(network_file: Path, tmp_path: Path, built: list[str]) -> None:
    argv = ["run", str(network_file), "--yes", "--engine", "chaos-mesh"]
    assert cli.main([*argv, "--report-dir", str(tmp_path / "reports")]) == 0
    assert built == ["chaos-mesh"]


def test_a_selector_chaos_mesh_cannot_express_is_refused_up_front(
    tmp_path: Path, valid_yaml: str, built: list[str], capsys: Any
) -> None:
    path = tmp_path / "network.yaml"
    fault = {**LATENCY, "peer": {"labelSelector": "app in (db)"}}
    path.write_text(_yaml(valid_yaml, fault), encoding="utf-8")
    assert cli.main(["run", str(path), "--yes", "--engine", "chaos-mesh"]) == 2
    assert "app in (db)" in capsys.readouterr().err
    assert built == []


def test_plan_shows_the_effect_and_the_peer(network_file: Path, capsys: Any) -> None:
    assert cli.main(["plan", str(network_file)]) == 0
    assert SUMMARY in capsys.readouterr().out

    assert cli.main(["plan", str(network_file), "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["network"] == {
        "summary": SUMMARY,
        "latency": "200ms",
        "peer": {"labelSelector": "app=db"},
    }


def test_plan_has_no_network_section_for_other_faults(experiment_file: Path, capsys: Any) -> None:
    assert cli.main(["plan", str(experiment_file), "--json"]) == 0
    assert "network" not in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("fault", "done", "planned"),
    [
        (LATENCY, "Delayed traffic of", "Would delay traffic of"),
        ({"type": "network-loss", "percent": 5}, "Dropped packets of", "Would drop packets of"),
        ({"type": "network-partition"}, "Cut off", "Would cut off"),
        (
            {"type": "network-bandwidth", "rate": "1mbit"},
            "Limited the bandwidth of",
            "Would limit the bandwidth of",
        ),
    ],
)
def test_the_report_names_the_fault_not_a_deletion(
    valid_yaml: str, fault: dict[str, Any], done: str, planned: str
) -> None:
    exp = parse_experiment(_yaml(valid_yaml, fault))
    clock = FakeClock()
    for dry_run, verb in ((False, done), (True, planned)):
        result = run_experiment(
            exp,
            FakeEngine(),
            prober=FakeProber(),
            dry_run=dry_run,
            sleep=clock.sleep,
            clock=clock,
        )
        text = render_markdown(result)
        assert f"{verb}: `demo-a`." in text
        assert "elete" not in text
        assert exp.fault.type in text


def test_the_report_lists_the_effect_and_the_peers(valid_yaml: str) -> None:
    exp = parse_experiment(_yaml(valid_yaml, LATENCY))
    clock = FakeClock()
    result = run_experiment(exp, FakeEngine(), prober=FakeProber(), sleep=clock.sleep, clock=clock)
    assert result.injection is not None
    result.injection = result.injection.model_copy(update={"details": {"peers": ["db-0", "db-1"]}})
    text = render_markdown(result)
    assert SUMMARY in text
    assert "Peer pods, also touched: `db-0`, `db-1`." in text


def test_recover_knows_how_to_end_a_litmus_fault() -> None:
    assert "delete-chaos-engine" in cli.build_undoers(None)
