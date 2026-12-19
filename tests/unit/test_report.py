from __future__ import annotations

import json
from pathlib import Path

from tremor.report import write_report
from tremor.runner import run_experiment
from tremor.schema import parse_experiment

from .fakes import FakeEngine


def test_writes_json_and_markdown(valid_yaml: str, tmp_path: Path) -> None:
    result = run_experiment(parse_experiment(valid_yaml), FakeEngine(), sleep=lambda _: None)

    json_path, md_path = write_report(result, tmp_path)

    assert json_path.parent == md_path.parent
    assert json_path.parent.parent == tmp_path / "demo-survives-pod-loss"
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["status"] == "completed"
    assert data["injection"]["targets"] == ["demo-a"]

    md = md_path.read_text(encoding="utf-8")
    assert md.startswith("# demo-survives-pod-loss")
    assert "Deleting one demo pod" in md
    assert "**Status:** completed" in md
    assert "`demo-a`" in md
    assert "not-evaluated" in md


def test_two_runs_do_not_overwrite(valid_yaml: str, tmp_path: Path) -> None:
    exp = parse_experiment(valid_yaml)
    first = write_report(run_experiment(exp, FakeEngine(), sleep=lambda _: None), tmp_path)
    second = write_report(run_experiment(exp, FakeEngine(), sleep=lambda _: None), tmp_path)
    assert first[0] != second[0]
    assert first[0].exists()
    assert second[0].exists()
