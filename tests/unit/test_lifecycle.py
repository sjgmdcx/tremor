"""Experiment lifecycle as contract states: Draft, Review, Executed, Completed,
Refuted and Amended, each reached through an existing command."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.approval import Approval
from tremor.lifecycle import (
    TRANSITIONS,
    LifecycleState,
    current_state,
    state_after_run,
)
from tremor.runner import RunResult

from .fakes import FakeClock, FakeEngine, FakeProber

NAME = "demo-survives-pod-loss"
HASH = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
T0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _approval(file_hash: str = HASH, at: datetime = T0) -> Approval:
    return Approval(experiment=NAME, file_hash=file_hash, approved_by="simon", approved_at=at)


def _record(
    verdict: str = "held",
    *,
    file_hash: str = HASH,
    approved_by: str | None = "simon",
    dry_run: bool = False,
    started: datetime = T0 + timedelta(minutes=5),
    name: str = NAME,
) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "experiment": {"metadata": {"name": name}},
        "fileHash": file_hash,
        "approvedBy": approved_by,
        "dryRun": dry_run,
        "verdict": verdict,
        "startedAt": started.isoformat(),
    }


# --- states and transitions -----------------------------------------------------


def test_the_six_states() -> None:
    assert [s.value for s in LifecycleState] == [
        "draft",
        "review",
        "executed",
        "completed",
        "refuted",
        "amended",
    ]


def test_every_transition_names_an_existing_command() -> None:
    commands = {t.command for t in TRANSITIONS}
    assert commands == {
        "tremor validate / tremor plan",
        "tremor approve --by",
        "tremor run --approved",
        "edit the file (new hash)",
    }
    reached = {t.to_state for t in TRANSITIONS}
    assert reached == set(LifecycleState)


def test_amended_needs_a_new_approval_to_return_to_review() -> None:
    into_review = {t.from_state for t in TRANSITIONS if t.to_state is LifecycleState.REVIEW}
    assert into_review == {LifecycleState.DRAFT, LifecycleState.AMENDED}
    out_of_amended = {t.to_state for t in TRANSITIONS if t.from_state is LifecycleState.AMENDED}
    assert out_of_amended == {LifecycleState.REVIEW}


# --- current state from files on disk -----------------------------------------


def test_no_approval_is_draft() -> None:
    assert current_state(NAME, HASH, None, []) is LifecycleState.DRAFT


def test_approval_of_these_bytes_is_review() -> None:
    assert current_state(NAME, HASH, _approval(), []) is LifecycleState.REVIEW


def test_approval_of_other_bytes_is_amended() -> None:
    assert current_state(NAME, HASH, _approval(OTHER), [_record()]) is LifecycleState.AMENDED


@pytest.mark.parametrize(
    ("verdict", "state"),
    [
        ("held", LifecycleState.COMPLETED),
        ("refuted", LifecycleState.REFUTED),
        ("inconclusive", LifecycleState.EXECUTED),
    ],
)
def test_latest_approved_run_sets_the_state(verdict: str, state: LifecycleState) -> None:
    assert current_state(NAME, HASH, _approval(), [_record(verdict)]) is state


def test_latest_run_wins() -> None:
    runs = [
        _record("refuted", started=T0 + timedelta(minutes=30)),
        _record("held", started=T0 + timedelta(minutes=10)),
    ]
    assert current_state(NAME, HASH, _approval(), runs) is LifecycleState.REFUTED


@pytest.mark.parametrize(
    "run",
    [
        _record(approved_by=None),
        _record(dry_run=True),
        _record(file_hash=OTHER),
        _record(name="another-experiment"),
        _record(started=T0 - timedelta(minutes=1)),
    ],
    ids=["unapproved", "dry-run", "other-hash", "other-experiment", "before-approval"],
)
def test_runs_that_do_not_execute_this_approval_are_ignored(run: dict[str, Any]) -> None:
    assert current_state(NAME, HASH, _approval(), [run]) is LifecycleState.REVIEW


def test_utc_written_as_z_is_read() -> None:
    run = _record("held")
    run["startedAt"] = "2026-12-20T12:05:00Z"
    assert current_state(NAME, HASH, _approval(), [run]) is LifecycleState.COMPLETED


# --- state a run leaves the file in ----------------------------------------------


@pytest.mark.parametrize(
    ("verdict", "state"),
    [
        ("held", LifecycleState.COMPLETED),
        ("refuted", LifecycleState.REFUTED),
        ("inconclusive", LifecycleState.EXECUTED),
    ],
)
def test_approved_run_moves_by_verdict(verdict: str, state: LifecycleState) -> None:
    assert (
        state_after_run(LifecycleState.REVIEW, approved=True, dry_run=False, verdict=verdict)
        is state
    )


@pytest.mark.parametrize("before", [LifecycleState.DRAFT, LifecycleState.AMENDED])
def test_unapproved_run_leaves_the_state_alone(before: LifecycleState) -> None:
    assert state_after_run(before, approved=False, dry_run=False, verdict="held") is before


def test_dry_run_leaves_the_state_alone() -> None:
    assert (
        state_after_run(LifecycleState.REVIEW, approved=True, dry_run=True, verdict="held")
        is LifecycleState.REVIEW
    )


def test_run_record_schema_marks_lifecycle_public() -> None:
    schema = RunResult.model_json_schema(by_alias=True, mode="serialization")
    assert schema["properties"]["lifecycleState"]["x-tremor-sensitivity"] == "public"


# --- through the CLI ------------------------------------------------------------


@pytest.fixture
def _fake_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())


def _plan_state(file: Path, ap: Path, reports: Path, capsys: pytest.CaptureFixture[str]) -> str:
    cli.main(["plan", str(file), "--json", "--approvals-dir", str(ap),
              "--report-dir", str(reports)])  # fmt: skip
    state: str = json.loads(capsys.readouterr().out)["lifecycleState"]
    return state


@pytest.mark.usefixtures("_fake_time")
def test_cli_walks_draft_review_completed_amended(
    experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ap, reports = tmp_path / "ap", tmp_path / "r"

    assert _plan_state(experiment_file, ap, reports, capsys) == "draft"

    cli.main(["approve", str(experiment_file), "--by", "simon", "--approvals-dir", str(ap),
              "--json"])  # fmt: skip
    assert json.loads(capsys.readouterr().out)["lifecycleState"] == "review"
    assert _plan_state(experiment_file, ap, reports, capsys) == "review"

    code = cli.main(["run", str(experiment_file), "--approved", "--yes", "--json",
                     "--approvals-dir", str(ap), "--report-dir", str(reports)])  # fmt: skip
    summary = json.loads(capsys.readouterr().out)
    record = json.loads(next(reports.rglob("report.json")).read_text(encoding="utf-8"))
    assert code == 0
    assert summary["lifecycleState"] == "completed"
    assert record["lifecycleState"] == "completed"
    assert "| Lifecycle | completed |" in next(reports.rglob("report.md")).read_text(
        encoding="utf-8"
    )
    assert _plan_state(experiment_file, ap, reports, capsys) == "completed"

    experiment_file.write_text(
        experiment_file.read_text(encoding="utf-8") + "# amended\n", encoding="utf-8"
    )
    assert _plan_state(experiment_file, ap, reports, capsys) == "amended"

    cli.main(["approve", str(experiment_file), "--by", "simon", "--approvals-dir", str(ap)])
    capsys.readouterr()
    assert _plan_state(experiment_file, ap, reports, capsys) == "review"


@pytest.mark.usefixtures("_fake_time")
def test_cli_unapproved_run_records_the_unchanged_state(
    experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ap, reports = tmp_path / "ap", tmp_path / "r"
    cli.main(["run", str(experiment_file), "--yes", "--json",
              "--approvals-dir", str(ap), "--report-dir", str(reports)])  # fmt: skip

    assert json.loads(capsys.readouterr().out)["lifecycleState"] == "draft"
    assert _plan_state(experiment_file, ap, reports, capsys) == "draft"


@pytest.mark.usefixtures("_fake_time")
def test_cli_plan_text_shows_the_state(
    experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["plan", str(experiment_file), "--approvals-dir", str(tmp_path / "ap"),
              "--report-dir", str(tmp_path / "r")])  # fmt: skip
    assert "lifecycle:   draft" in capsys.readouterr().out
