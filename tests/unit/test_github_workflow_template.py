"""The example workflow keeps its safety properties. Parsed, never run."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW = Path(__file__).parents[2] / "examples" / "github" / "tremor-run.yml"


def _load() -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data


def _job() -> dict[str, Any]:
    (job,) = _load()["jobs"].values()
    assert isinstance(job, dict)
    return job


def test_only_manual_dispatch_with_the_four_inputs() -> None:
    triggers = _load()[True]  # PyYAML reads the bare key `on` as True
    assert set(triggers) == {"workflow_dispatch"}
    assert set(triggers["workflow_dispatch"]["inputs"]) == {
        "file",
        "context",
        "file_hash",
        "request",
    }


def test_the_job_runs_in_a_protected_environment_with_a_time_limit() -> None:
    job = _job()
    assert job["environment"] == "tremor-chaos"
    assert 0 < job["timeout-minutes"] <= 60
    assert job["concurrency"]["cancel-in-progress"] is False


def test_permissions_are_minimal() -> None:
    assert _load()["permissions"] == {}
    assert _job()["permissions"] == {"contents": "read", "issues": "write", "actions": "read"}


def test_inputs_never_reach_a_shell_directly() -> None:
    for step in _job()["steps"]:
        script = step.get("run", "")
        assert "${{ inputs." not in script
        assert "${{ github.event.inputs." not in script


def test_finish_always_runs_and_the_run_is_approved_only() -> None:
    steps = _job()["steps"]
    runs = [s.get("run", "") for s in steps]
    start = next(i for i, r in enumerate(runs) if "tremor github-run start" in r)
    run = next(i for i, r in enumerate(runs) if "tremor run " in r)
    finish = next(i for i, r in enumerate(runs) if "tremor github-run finish" in r)
    assert start < run < finish
    assert "--approved" in runs[run]
    assert steps[finish]["if"] == "always()"
