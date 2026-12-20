"""The label-gate example workflow keeps its safety properties. Parsed, never run."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW = Path(__file__).parents[2] / "examples" / "github" / "tremor-run-on-label.yml"


def _load() -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data


def _job() -> dict[str, Any]:
    (job,) = _load()["jobs"].values()
    assert isinstance(job, dict)
    return job


def test_runs_only_when_the_approve_label_is_added() -> None:
    triggers = _load()[True]  # PyYAML reads the bare key `on` as True
    assert triggers == {"issues": {"types": ["labeled"]}}
    assert "tremor-run/approve" in _job()["if"]


def test_one_run_at_a_time_with_a_time_limit_and_minimal_permissions() -> None:
    job = _job()
    assert 0 < job["timeout-minutes"] <= 60
    assert job["concurrency"]["cancel-in-progress"] is False
    assert _load()["permissions"] == {}
    assert job["permissions"] == {"contents": "read", "issues": "write"}


def test_event_text_never_reaches_a_shell_directly() -> None:
    for step in _job()["steps"]:
        script = step.get("run", "")
        assert "${{" not in script


def test_start_names_the_sender_and_finish_always_runs() -> None:
    job = _job()
    assert job["env"]["APPROVER"] == "${{ github.event.sender.login }}"
    steps = job["steps"]
    runs = [s.get("run", "") for s in steps]
    start = next(i for i, r in enumerate(runs) if "tremor github-run start" in r)
    run = next(i for i, r in enumerate(runs) if "tremor run " in r)
    finish = next(i for i, r in enumerate(runs) if "tremor github-run finish" in r)
    assert start < run < finish
    assert "--gate label" in runs[start]
    assert "--approved" in runs[run]
    assert steps[finish]["if"] == "always()"
