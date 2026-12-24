"""CLI and report for pod stress and container kill."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.report import render_markdown
from tremor.runner import run_experiment
from tremor.schema import parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber

STRESS = {"type": "pod-stress", "stressor": "cpu", "workers": 1, "load": 80, "container": "web"}
KILL = {"type": "container-kill", "container": "web"}


def _yaml(valid_yaml: str, fault: dict[str, Any]) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    return str(yaml.safe_dump(data))


@pytest.mark.parametrize("fault", [STRESS, KILL], ids=lambda f: f["type"])
def test_the_native_engine_is_refused_before_anything_happens(
    tmp_path: Path,
    valid_yaml: str,
    fault: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    path = tmp_path / "e.yaml"
    path.write_text(_yaml(valid_yaml, fault), encoding="utf-8")
    monkeypatch.setattr(cli, "build_engine", lambda *a, **k: pytest.fail("engine was built"))
    assert cli.main(["run", str(path), "--yes", "--report-dir", str(tmp_path / "r")]) == 2
    err = capsys.readouterr().err
    assert f"cannot run {fault['type']}" in err
    assert "--engine chaos-mesh" in err
    assert "nothing was run" in err


@pytest.mark.parametrize(
    ("fault", "key", "summary"),
    [
        (STRESS, "podStress", "80% load on 1 CPU worker in container 'web'"),
        (KILL, "containerKill", "SIGKILL to container 'web'"),
    ],
    ids=["stress", "kill"],
)
def test_plan_shows_the_effect(
    tmp_path: Path, valid_yaml: str, capsys: Any, fault: dict[str, Any], key: str, summary: str
) -> None:
    path = tmp_path / "e.yaml"
    path.write_text(_yaml(valid_yaml, fault), encoding="utf-8")
    assert cli.main(["plan", str(path)]) == 0
    assert summary in capsys.readouterr().out
    assert cli.main(["plan", str(path), "--json"]) == 0
    settings = {k: v for k, v in fault.items() if k != "type"}
    assert json.loads(capsys.readouterr().out)[key] == {"summary": summary, **settings}


@pytest.mark.parametrize(
    ("fault", "done", "planned"),
    [
        (STRESS, "Stressed", "Would stress"),
        (KILL, "Killed container `web` in", "Would kill container `web` in"),
    ],
    ids=["stress", "kill"],
)
def test_the_report_names_the_fault_and_the_container(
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
        assert exp.fault.summary() in text  # type: ignore[union-attr]
