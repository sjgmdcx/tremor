"""Recurring runs: one standing approval, one Job per scheduled time."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import yaml

from tremor.controller import (
    RUNS_KEPT,
    FinishedRun,
    ReconcileResult,
    RunnerContext,
    reconcile_once,
)
from tremor.killswitch import HaltFlag
from tremor.resources import to_manifest
from tremor.toolconfig import ToolConfig

from .runner_fakes import FakeCluster
from .signers import APPROVALS, approver, signed_approval

NS = "tremor-system"
EXP = "demo-survives-pod-loss"
IMAGE = "registry.example/tremor-runner@sha256:" + "a" * 64


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


#: A Monday. The approval is created here, and the schedule is Tuesdays at 10:00.
MONDAY = _at("2026-12-21T12:00")
TUESDAY = _at("2026-12-22T10:00")
WEEK = timedelta(days=7)


@pytest.fixture
def manifest(valid_yaml: str) -> dict[str, Any]:
    data = yaml.safe_load(valid_yaml)
    data["schedule"] = {"cron": "0 10 * * tue"}
    return to_manifest(data, namespace=NS)


@pytest.fixture
def cluster(manifest: dict[str, Any]) -> FakeCluster:
    c = FakeCluster()
    c.add_experiment(manifest)
    _approve(c, manifest)
    return c


def _approve(cluster: FakeCluster, manifest: dict[str, Any], name: str = "standing") -> None:
    cluster.add_approval(
        signed_approval(manifest, name, namespace=NS, at=MONDAY),
        created="2026-12-21T12:00:00Z",
    )


def _tick(cluster: FakeCluster, now: datetime, **config: Any) -> ReconcileResult:
    ctx = RunnerContext(
        namespace=NS,
        config=ToolConfig.model_validate(
            {"runner": {"jobImage": IMAGE}, "approvals": APPROVALS, **config}
        ),
        holder="runner-0",
    )
    return reconcile_once(cluster, cluster.leases, ctx, now=now)


def _apr(cluster: FakeCluster, name: str = "standing") -> dict[str, Any]:
    status: dict[str, Any] = cluster.approvals[name]["status"]
    return status


def _exp(cluster: FakeCluster) -> dict[str, Any]:
    status: dict[str, Any] = cluster.experiments[EXP]["status"]
    return status


def _finish(cluster: FakeCluster, job: str, **kw: Any) -> None:
    body = {"status": "completed", "verdict": "held", "runId": "abc", "restoreOk": True, **kw}
    cluster.finish_job(job, succeeded=body["verdict"] == "held", message=json.dumps(body))


def test_nothing_runs_before_the_first_scheduled_time(cluster: FakeCluster) -> None:
    _tick(cluster, MONDAY)
    assert cluster.jobs == {}
    assert _apr(cluster)["phase"] == "Scheduled"
    assert _apr(cluster)["schedule"]["nextRunAt"] == "2026-12-22T10:00:00Z"
    assert _exp(cluster)["phase"] == "Scheduled"
    assert _exp(cluster)["nextRunAt"] == "2026-12-22T10:00:00Z"


def test_waiting_for_the_next_time_writes_nothing(cluster: FakeCluster) -> None:
    _tick(cluster, MONDAY)
    cluster.status_writes.clear()
    _tick(cluster, MONDAY + timedelta(hours=1))
    assert cluster.status_writes == []


def test_a_job_starts_at_the_scheduled_time(cluster: FakeCluster) -> None:
    _tick(cluster, MONDAY)
    result = _tick(cluster, TUESDAY + timedelta(seconds=8))
    assert result.jobs_created == list(cluster.jobs)
    status = _apr(cluster)
    assert status["phase"] == "Starting"
    assert status["job"] == result.jobs_created[0]
    assert status["scheduledAt"] == "2026-12-22T10:00:00Z"
    assert "nextRunAt" not in _exp(cluster)


def test_one_approval_covers_every_run(cluster: FakeCluster) -> None:
    jobs = []
    for week in range(3):
        due = TUESDAY + week * WEEK
        jobs += _tick(cluster, due).jobs_created
        cluster.start_job(jobs[-1])
        assert _tick(cluster, due + timedelta(seconds=20)).jobs_created == []
        assert _apr(cluster)["phase"] == "Running"
        _finish(cluster, jobs[-1], runId=f"run{week}")
        assert _tick(cluster, due + timedelta(minutes=2)).jobs_created == []
        assert _apr(cluster)["phase"] == "Scheduled"
        assert "job" not in _apr(cluster)
    assert len(set(jobs)) == 3
    runs = _apr(cluster)["runs"]
    assert [r["runId"] for r in runs] == ["run2", "run1", "run0"]
    assert runs[0]["scheduledAt"] == "2027-01-05T10:00:00Z"
    assert runs[0]["phase"] == "Completed"
    assert runs[0]["verdict"] == "held"
    assert _exp(cluster)["lastRun"]["runId"] == "run2"
    assert _exp(cluster)["lastRun"]["approval"] == "standing"
    assert _exp(cluster)["phase"] == "Scheduled"


def test_only_the_newest_runs_are_kept(cluster: FakeCluster) -> None:
    for week in range(RUNS_KEPT + 3):
        (job,) = _tick(cluster, TUESDAY + week * WEEK).jobs_created
        _finish(cluster, job)
        _tick(cluster, TUESDAY + week * WEEK + timedelta(minutes=2))
    assert len(_apr(cluster)["runs"]) == RUNS_KEPT


def test_a_refuted_run_does_not_stop_the_schedule(cluster: FakeCluster) -> None:
    (job,) = _tick(cluster, TUESDAY).jobs_created
    _finish(cluster, job, verdict="refuted")
    _tick(cluster, TUESDAY + timedelta(minutes=2))
    assert _apr(cluster)["phase"] == "Scheduled"
    assert _apr(cluster)["runs"][0]["verdict"] == "refuted"


@pytest.mark.parametrize("message", [None, json.dumps({"verdict": "refuted", "restoreOk": False})])
def test_a_run_that_may_have_left_damage_stops_the_schedule(
    cluster: FakeCluster, message: str | None
) -> None:
    (job,) = _tick(cluster, TUESDAY).jobs_created
    cluster.finish_job(job, succeeded=False, message=message)
    _tick(cluster, TUESDAY + timedelta(minutes=2))
    status = _apr(cluster)
    assert status["phase"] == "Failed"
    assert "schedule has stopped" in status["message"]
    assert _tick(cluster, TUESDAY + WEEK).jobs_created == []
    assert _exp(cluster)["phase"] == "Failed"
    assert _exp(cluster)["lastRun"]["job"] == job


def test_a_time_outside_the_change_window_is_refused_and_recorded(cluster: FakeCluster) -> None:
    freeze = {"freezes": [{"name": "year-end", "from": "2026-12-18", "to": "2027-01-04"}]}
    _tick(cluster, TUESDAY, changeWindows=freeze)
    assert cluster.jobs == {}
    status = _apr(cluster)
    assert status["phase"] == "Scheduled"
    (run,) = status["runs"]
    assert run["phase"] == "Refused"
    assert run["scheduledAt"] == "2026-12-22T10:00:00Z"
    assert run["refusal"]["by"] == "change-window"
    assert "year-end" in run["message"]
    assert "year-end" in _exp(cluster)["lastRefusal"]["message"]
    assert "lastRun" not in _exp(cluster)
    # Once refused, it is not tried again a few seconds later without the freeze.
    assert _tick(cluster, TUESDAY + timedelta(seconds=30)).jobs_created == []
    # The first time after the freeze runs.
    due = _at("2027-01-05T10:00")
    assert len(_tick(cluster, due, changeWindows=freeze).jobs_created) == 1


def test_the_status_warns_when_the_next_time_is_frozen(cluster: FakeCluster) -> None:
    freeze = {"freezes": [{"name": "year-end", "from": "2026-12-22", "to": "2027-01-04"}]}
    _tick(cluster, MONDAY, changeWindows=freeze)
    assert "year-end" in _apr(cluster)["message"]
    assert "year-end" in _exp(cluster)["message"]


def test_a_late_runner_starts_the_run_within_the_deadline(cluster: FakeCluster) -> None:
    assert len(_tick(cluster, TUESDAY + timedelta(seconds=290)).jobs_created) == 1


def test_a_run_is_missed_after_the_deadline(cluster: FakeCluster) -> None:
    _tick(cluster, TUESDAY + timedelta(hours=3))
    assert cluster.jobs == {}
    (run,) = _apr(cluster)["runs"]
    assert run["phase"] == "Missed"
    assert run["scheduledAt"] == "2026-12-22T10:00:00Z"
    assert _exp(cluster)["lastRefusal"]["message"] == run["message"]
    cluster.status_writes.clear()
    _tick(cluster, TUESDAY + timedelta(hours=4))
    assert cluster.status_writes == []


def test_the_kill_switch_holds_a_due_run_until_its_deadline(cluster: FakeCluster) -> None:
    cluster.halt = HaltFlag(reason="incident")
    _tick(cluster, TUESDAY)
    assert _apr(cluster)["phase"] == "Waiting"
    assert _exp(cluster)["phase"] == "Waiting"
    assert "incident" in _apr(cluster)["message"]
    _tick(cluster, TUESDAY + timedelta(minutes=6))
    (run,) = _apr(cluster)["runs"]
    assert run["phase"] == "Missed"
    assert "incident" in run["message"]
    cluster.halt = None
    assert _tick(cluster, TUESDAY + timedelta(minutes=7)).jobs_created == []


def test_a_run_still_going_at_the_next_time_is_not_joined_by_another(
    cluster: FakeCluster,
) -> None:
    (job,) = _tick(cluster, TUESDAY).jobs_created
    cluster.start_job(job)
    assert _tick(cluster, TUESDAY + WEEK).jobs_created == []
    assert len(cluster.jobs) == 1


def test_a_second_approval_of_the_same_schedule_does_not_double_the_runs(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest, name="z-second")
    assert len(_tick(cluster, TUESDAY).jobs_created) == 1
    assert _tick(cluster, TUESDAY + timedelta(seconds=10)).jobs_created == []
    assert _apr(cluster, "z-second")["phase"] == "Waiting"
    # It takes over when the first is withdrawn, without catching up on old times.
    del cluster.approvals["standing"]
    _finish(cluster, next(iter(cluster.jobs)))
    assert _tick(cluster, TUESDAY + timedelta(minutes=2)).jobs_created == []
    assert _apr(cluster, "z-second")["phase"] == "Scheduled"
    assert "runs" not in _apr(cluster, "z-second")
    assert len(_tick(cluster, TUESDAY + WEEK).jobs_created) == 1


def test_changing_the_schedule_needs_a_new_approval(cluster: FakeCluster) -> None:
    (job,) = _tick(cluster, TUESDAY).jobs_created
    _finish(cluster, job)
    _tick(cluster, TUESDAY + timedelta(minutes=2))
    cluster.experiments[EXP]["spec"]["schedule"]["cron"] = "* * * * *"
    assert _tick(cluster, TUESDAY + timedelta(minutes=5)).jobs_created == []
    assert _apr(cluster)["phase"] == "Stale"
    assert len(_apr(cluster)["runs"]) == 1
    assert _exp(cluster)["phase"] != "Scheduled"
    assert _exp(cluster)["lastRun"]["job"] == job


def test_an_approver_taken_off_the_list_stops_the_schedule(cluster: FakeCluster) -> None:
    _tick(cluster, MONDAY)
    _tick(cluster, TUESDAY, approvals={"approvers": [approver("bob")]})
    assert _apr(cluster)["phase"] == "Refused"
    assert cluster.jobs == {}


def test_the_schedule_ends_after_its_last_day(manifest: dict[str, Any]) -> None:
    manifest["spec"]["schedule"]["until"] = "2026-12-22"
    cluster = FakeCluster()
    cluster.add_experiment(manifest)
    _approve(cluster, manifest)
    (job,) = _tick(cluster, TUESDAY).jobs_created
    _finish(cluster, job)
    _tick(cluster, TUESDAY + timedelta(minutes=2))
    assert _apr(cluster)["phase"] == "Completed"
    assert "ended" in _apr(cluster)["message"]
    assert _exp(cluster)["phase"] == "Completed"
    assert _exp(cluster)["lastRun"]["runId"] == "abc"
    assert _tick(cluster, TUESDAY + WEEK).jobs_created == []


def test_a_job_that_could_not_be_created_in_time_is_missed(cluster: FakeCluster) -> None:
    cluster.fail_create_job = True
    _tick(cluster, TUESDAY)
    assert _apr(cluster)["phase"] == "Starting"
    _tick(cluster, TUESDAY + timedelta(minutes=10))
    cluster.fail_create_job = False
    assert _tick(cluster, TUESDAY + timedelta(minutes=11)).jobs_created == []
    assert _apr(cluster)["phase"] == "Scheduled"
    assert _apr(cluster)["runs"][0]["phase"] == "Missed"


def test_a_job_that_refused_leaves_the_schedule_in_force(cluster: FakeCluster) -> None:
    (job,) = _tick(cluster, TUESDAY).jobs_created
    cluster.finish_job(job, succeeded=False, message=json.dumps({"refused": "lease is held"}))
    _tick(cluster, TUESDAY + timedelta(minutes=1))
    assert _apr(cluster)["phase"] == "Scheduled"
    assert _apr(cluster)["runs"][0]["message"] == "lease is held"


# --- what the metrics are counted from ------------------------------------------------


def test_each_scheduled_run_is_counted_once(cluster: FakeCluster) -> None:
    for week, verdict in enumerate(("held", "refuted")):
        (job,) = _tick(cluster, TUESDAY + week * WEEK).jobs_created
        _finish(cluster, job, verdict=verdict, restoreSeconds=4.5, abortCause="probe")
        (run,) = _tick(cluster, TUESDAY + week * WEEK + timedelta(minutes=2)).finished
        assert run == FinishedRun(
            experiment=EXP,
            fault="pod-delete",
            phase="Completed",
            verdict=verdict,
            abort_cause="probe",
            restore_ok=True,
            restore_seconds=4.5,
        )
        assert _tick(cluster, TUESDAY + week * WEEK + timedelta(minutes=3)).finished == []


def test_a_failed_restore_that_stops_the_schedule_is_counted_as_one_run(
    cluster: FakeCluster,
) -> None:
    (job,) = _tick(cluster, TUESDAY).jobs_created
    _finish(cluster, job, verdict="refuted", restoreOk=False)
    (run,) = _tick(cluster, TUESDAY + timedelta(minutes=2)).finished
    assert (run.phase, run.verdict, run.restore_ok) == ("Completed", "refuted", False)


def test_missed_and_refused_times_are_counted(cluster: FakeCluster) -> None:
    (missed,) = _tick(cluster, TUESDAY + timedelta(hours=3)).finished
    assert (missed.experiment, missed.phase, missed.verdict) == (EXP, "Missed", None)
    freeze = {"freezes": [{"name": "year-end", "from": "2026-12-18", "to": "2027-01-04"}]}
    (refused,) = _tick(cluster, TUESDAY + WEEK, changeWindows=freeze).finished
    assert (refused.phase, refused.verdict) == ("Refused", None)


def test_the_end_of_a_schedule_is_not_a_run(manifest: dict[str, Any]) -> None:
    manifest["spec"]["schedule"]["until"] = "2026-12-22"
    cluster = FakeCluster()
    cluster.add_experiment(manifest)
    _approve(cluster, manifest)
    _tick(cluster, MONDAY)
    assert _tick(cluster, TUESDAY + WEEK).finished[0].phase == "Missed"
    assert _apr(cluster)["phase"] == "Completed"

    late = FakeCluster()
    late.add_experiment(manifest)
    late.add_approval(
        signed_approval(manifest, "late", namespace=NS, at=MONDAY),
        created="2026-12-23T12:00:00Z",
    )
    assert _tick(late, TUESDAY + WEEK).finished == []
    assert _apr(late, "late")["phase"] == "Completed"


# --- random times ---------------------------------------------------------------------


@pytest.fixture
def random_manifest(valid_yaml: str) -> dict[str, Any]:
    data = yaml.safe_load(valid_yaml)
    data["blastRadius"]["optInLabel"] = "example.com/chaos=allowed"
    data["schedule"] = {"random": {"start": "10:00", "end": "16:00"}}
    return to_manifest(data, namespace=NS)


def _next(cluster: FakeCluster, name: str = "standing") -> datetime:
    at: str = _apr(cluster, name)["schedule"]["nextRunAt"]
    return datetime.fromisoformat(at.replace("Z", "+00:00"))


def test_a_random_schedule_runs_once_in_each_days_window(random_manifest: dict[str, Any]) -> None:
    c = FakeCluster()
    c.add_experiment(random_manifest)
    _approve(c, random_manifest)
    _tick(c, TUESDAY - timedelta(hours=10))
    for day in range(3):
        due = _next(c)
        assert due.date() == (TUESDAY + timedelta(days=day)).date()
        assert 10 <= due.hour < 16
        _tick(c, due - timedelta(seconds=1))
        assert len(c.jobs) == day
        assert _tick(c, due).jobs_created
        _finish(c, _apr(c)["job"])
        _tick(c, due + timedelta(minutes=4))
        assert _apr(c)["phase"] == "Scheduled"


def test_approving_again_does_not_move_the_time_or_add_a_run(
    random_manifest: dict[str, Any],
) -> None:
    c = FakeCluster()
    c.add_experiment(random_manifest)
    _approve(c, random_manifest)
    _tick(c, TUESDAY - timedelta(hours=10))
    due = _next(c)
    del c.approvals["standing"]
    _approve(c, random_manifest, "again")
    _tick(c, TUESDAY - timedelta(hours=9))
    assert _next(c, "again") == due
