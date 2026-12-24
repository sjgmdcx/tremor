"""Run requests: another tool asks, a signed approval allows, the runner starts one Job."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import yaml

from tremor.controller import ReconcileResult, RunnerContext, reconcile_once
from tremor.killswitch import HaltFlag
from tremor.lease import lease_name, try_acquire
from tremor.resources import run_request_manifest, to_manifest
from tremor.toolconfig import ToolConfig

from .runner_fakes import FakeCluster
from .signers import APPROVALS, signed_approval

NS = "tremor-system"
EXP = "demo-survives-pod-loss"
IMAGE = "registry.example/tremor-runner@sha256:" + "a" * 64
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
UNTIL = "2027-01-31T17:00:00Z"


@pytest.fixture
def manifest(valid_yaml: str) -> dict[str, Any]:
    return to_manifest(yaml.safe_load(valid_yaml), namespace=NS)


@pytest.fixture
def cluster(manifest: dict[str, Any]) -> FakeCluster:
    c = FakeCluster()
    c.add_experiment(manifest)
    _approve(c, manifest)
    return c


def _approve(
    cluster: FakeCluster,
    manifest: dict[str, Any],
    name: str = "standing",
    *by: str,
    runs: int | None = 3,
) -> None:
    limits = None if runs is None else {"maxRuns": runs, "until": UNTIL}
    cluster.add_approval(
        signed_approval(manifest, name, *by, namespace=NS, at=NOW, on_demand=limits),
        created="2026-12-21T11:00:00Z",
    )


def _ask(cluster: FakeCluster, name: str = "ask-1", *, at: datetime = NOW, **spec: Any) -> None:
    doc = run_request_manifest(EXP, name=name, namespace=NS, requested_by="steadybit")
    doc["spec"].update(spec)
    cluster.add_run_request(doc, created=at.strftime("%Y-%m-%dT%H:%M:%SZ"))


def _tick(cluster: FakeCluster, now: datetime = NOW, **config: Any) -> ReconcileResult:
    ctx = RunnerContext(
        namespace=NS,
        config=ToolConfig.model_validate(
            {"runner": {"jobImage": IMAGE}, "approvals": APPROVALS, **config}
        ),
        holder="runner-0",
    )
    return reconcile_once(cluster, cluster.leases, ctx, now=now)


def _req(cluster: FakeCluster, name: str = "ask-1") -> dict[str, Any]:
    status: dict[str, Any] = cluster.run_requests[name]["status"]
    return status


def _apr(cluster: FakeCluster, name: str = "standing") -> dict[str, Any]:
    status: dict[str, Any] = cluster.approvals[name]["status"]
    return status


def _finish(cluster: FakeCluster, job: str, **kw: Any) -> None:
    body = {"status": "completed", "verdict": "held", "runId": "abc", "restoreOk": True, **kw}
    cluster.finish_job(job, succeeded=body["verdict"] == "held", message=json.dumps(body))


def _refused(cluster: FakeCluster, why: str, **config: Any) -> None:
    _tick(cluster, **config)
    assert cluster.jobs == {}
    status = _req(cluster)
    assert status["phase"] == "Refused"
    assert status["passed"] is False
    assert status["finishedAt"]
    assert why in status["message"]


# --- the approval -----------------------------------------------------------------------


def test_an_on_demand_approval_starts_nothing_itself(cluster: FakeCluster) -> None:
    _tick(cluster)
    assert cluster.jobs == {}
    assert _apr(cluster)["phase"] == "Ready"
    assert "3 of 3 runs left" in _apr(cluster)["message"]
    assert cluster.experiments[EXP]["status"]["phase"] == "Ready"


def test_waiting_for_a_request_writes_nothing(cluster: FakeCluster) -> None:
    _tick(cluster)
    cluster.status_writes.clear()
    _tick(cluster, NOW + timedelta(hours=1))
    assert cluster.status_writes == []


def test_an_approval_that_ended_is_completed(cluster: FakeCluster) -> None:
    _tick(cluster)
    result = _tick(cluster, datetime(2027, 1, 31, 17, 0, tzinfo=timezone.utc))
    assert _apr(cluster)["phase"] == "Completed"
    assert UNTIL in _apr(cluster)["message"]
    assert result.finished == []


# --- a request that may run --------------------------------------------------------------


def test_a_request_starts_one_job(cluster: FakeCluster) -> None:
    _ask(cluster)
    (job,) = _tick(cluster).jobs_created
    args = cluster.jobs[job]["spec"]["template"]["spec"]["containers"][0]["args"]
    assert args[args.index("--request") + 1] == "ask-1"
    assert args[args.index("--approval") + 1] == "standing"
    status = _req(cluster)
    assert (status["phase"], status["job"], status["approval"]) == ("Starting", job, "standing")
    assert "passed" not in status
    assert _apr(cluster)["request"] == {
        "name": "ask-1",
        "uid": cluster.run_requests["ask-1"]["metadata"]["uid"],
        "requestedBy": "steadybit",
    }
    assert _apr(cluster)["onDemand"] == {"runsUsed": 1}
    assert _tick(cluster).jobs_created == []


def test_the_request_shows_the_verdict_and_only_held_passes(cluster: FakeCluster) -> None:
    for i, verdict in enumerate(["held", "refuted", "inconclusive"]):
        _ask(cluster, f"ask-{i}")
        (job,) = _tick(cluster).jobs_created
        cluster.start_job(job)
        _tick(cluster)
        assert _req(cluster, f"ask-{i}")["phase"] == "Running"
        _finish(cluster, job, verdict=verdict, runId=f"run{i}")
        assert len(_tick(cluster).finished) == 1
        status = _req(cluster, f"ask-{i}")
        assert status["phase"] == "Completed"
        assert status["verdict"] == verdict
        assert status["runId"] == f"run{i}"
        assert status["passed"] is (verdict == "held")
    assert [r["request"]["name"] for r in _apr(cluster)["runs"]] == ["ask-2", "ask-1", "ask-0"]
    assert cluster.experiments[EXP]["status"]["lastRun"]["runId"] == "run2"


def test_no_more_runs_than_were_signed_for(cluster: FakeCluster) -> None:
    for i in range(3):
        _ask(cluster, f"ask-{i}")
        (job,) = _tick(cluster).jobs_created
        _finish(cluster, job)
        _tick(cluster)
    assert _apr(cluster)["phase"] == "Completed"
    assert "all 3 runs" in _apr(cluster)["message"]
    _ask(cluster, "one-too-many")
    assert _tick(cluster).jobs_created == []
    assert _req(cluster, "one-too-many")["phase"] == "Refused"
    assert "all 3 runs" in _req(cluster, "one-too-many")["message"]


def test_a_second_approval_takes_over_when_the_first_is_used_up(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    del cluster.approvals["standing"]
    _approve(cluster, manifest, "a", runs=1)
    _approve(cluster, manifest, "b", runs=1)
    for expected in ("a", "b"):
        _ask(cluster, f"for-{expected}")
        (job,) = _tick(cluster).jobs_created
        assert _req(cluster, f"for-{expected}")["approval"] == expected
        _finish(cluster, job)
        _tick(cluster)


def test_two_requests_at_once_get_one_run(cluster: FakeCluster) -> None:
    _ask(cluster, "a")
    _ask(cluster, "b")
    assert len(_tick(cluster).jobs_created) == 1
    assert _req(cluster, "a")["phase"] == "Starting"
    assert _req(cluster, "b")["phase"] == "Refused"
    assert "in progress" in _req(cluster, "b")["message"]
    assert _apr(cluster)["onDemand"] == {"runsUsed": 1}


def test_a_one_off_approval_still_runs_beside_an_on_demand_one(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest, "once", runs=None)
    (job,) = _tick(cluster).jobs_created
    assert "--request" not in cluster.jobs[job]["spec"]["template"]["spec"]["containers"][0]["args"]
    assert _apr(cluster, "once")["phase"] == "Starting"
    assert _apr(cluster)["phase"] == "Ready"
    _ask(cluster)
    _tick(cluster)
    assert "busy" in _req(cluster)["message"]


def test_a_name_used_again_is_a_new_request(cluster: FakeCluster) -> None:
    _ask(cluster)
    (first,) = _tick(cluster).jobs_created
    _finish(cluster, first)
    _tick(cluster)
    del cluster.run_requests["ask-1"]
    _ask(cluster)
    (second,) = _tick(cluster).jobs_created
    assert second != first


# --- a request that may not ----------------------------------------------------------------


def test_nothing_runs_without_an_approval(cluster: FakeCluster) -> None:
    cluster.approvals.clear()
    _ask(cluster)
    _refused(cluster, "nobody has approved")


def test_an_approval_of_one_run_does_not_allow_requests(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    cluster.approvals.clear()
    _approve(cluster, manifest, "once", runs=None)
    cluster.fail_create_job = True
    _ask(cluster)
    _tick(cluster)
    assert "nobody has approved" in _req(cluster)["message"]


def test_an_unsigned_approval_allows_nothing(cluster: FakeCluster) -> None:
    del cluster.approvals["standing"]["spec"]["signatures"]
    _ask(cluster)
    _refused(cluster, "not signed")


def test_a_changed_experiment_is_refused(cluster: FakeCluster) -> None:
    cluster.experiments[EXP]["spec"]["duration"] = "45s"
    _ask(cluster)
    _refused(cluster, "changed since it was approved")


def test_a_missing_second_signature_is_refused(cluster: FakeCluster) -> None:
    _ask(cluster)
    _refused(cluster, "fourEyes", approvals={**APPROVALS, "fourEyes": True})


def test_an_unknown_or_invalid_experiment_is_refused(cluster: FakeCluster) -> None:
    _ask(cluster, experiment="nothing-here")
    _refused(cluster, "no Experiment named 'nothing-here'")
    cluster.experiments[EXP]["spec"]["blastRadius"]["maxPods"] = 99
    del cluster.run_requests["ask-1"]
    _ask(cluster)
    _refused(cluster, "invalid")


def test_the_kill_switch_refuses(cluster: FakeCluster) -> None:
    cluster.halt = HaltFlag(reason="incident")
    _ask(cluster)
    _refused(cluster, "incident")
    cluster.halt = None
    assert _tick(cluster).jobs_created == []


def test_a_busy_blast_radius_refuses(cluster: FakeCluster) -> None:
    try_acquire(
        cluster.leases,
        NS,
        lease_name("namespace/tremor-demo"),
        holder="someone-else",
        duration_seconds=600,
        now=NOW,
    )
    _ask(cluster)
    _refused(cluster, "someone-else")


def test_a_change_window_refuses_and_says_which(cluster: FakeCluster) -> None:
    freeze = {"name": "year end", "from": "2026-12-20", "to": "2027-01-03"}
    _ask(cluster)
    _refused(cluster, "year end", changeWindows={"freezes": [freeze]})
    assert _req(cluster)["refusal"]


def test_a_request_cancelled_before_it_started(cluster: FakeCluster) -> None:
    _ask(cluster, cancel=True)
    _refused(cluster, "cancelled")
    assert "onDemand" not in _apr(cluster) or _apr(cluster)["onDemand"] == {"runsUsed": 0}


def test_a_request_found_too_late_is_refused(cluster: FakeCluster) -> None:
    """The runner was down. Whoever asked has long given up."""
    _ask(cluster, at=NOW - timedelta(minutes=10))
    _refused(cluster, "120s")


def test_a_malformed_request_is_refused(cluster: FakeCluster) -> None:
    _ask(cluster, fault={"type": "node-stop"})
    _refused(cluster, "fault")


# --- when something goes wrong ---------------------------------------------------------------


def test_a_job_that_could_not_be_created_is_tried_again_for_a_while(cluster: FakeCluster) -> None:
    cluster.fail_create_job = True
    _ask(cluster)
    _tick(cluster)
    assert _req(cluster)["phase"] == "Starting"
    cluster.fail_create_job = False
    (job,) = _tick(cluster, NOW + timedelta(seconds=30)).jobs_created
    assert "--request" in cluster.jobs[job]["spec"]["template"]["spec"]["containers"][0]["args"]


@pytest.mark.parametrize("why", ["late", "cancelled", "deleted"])
def test_a_job_is_not_created_for_nobody(cluster: FakeCluster, why: str) -> None:
    cluster.fail_create_job = True
    _ask(cluster)
    _tick(cluster)
    cluster.fail_create_job = False
    now = NOW + timedelta(seconds=30)
    if why == "late":
        now = NOW + timedelta(minutes=5)
    elif why == "cancelled":
        cluster.run_requests["ask-1"]["spec"]["cancel"] = True
    else:
        del cluster.run_requests["ask-1"]
    assert _tick(cluster, now).jobs_created == []
    assert _apr(cluster)["phase"] == "Ready"
    if why != "deleted":
        assert _req(cluster)["phase"] == "Refused"


def test_a_lost_job_stops_the_approval(cluster: FakeCluster) -> None:
    """The fault may still be there, so nobody can ask for the next one on top of it."""
    _ask(cluster)
    (job,) = _tick(cluster).jobs_created
    cluster.start_job(job)
    _tick(cluster)
    cluster.finish_job(job, succeeded=False)
    result = _tick(cluster)
    assert result.needs_recover
    assert _req(cluster)["phase"] == "Failed"
    assert _req(cluster)["passed"] is False
    assert _apr(cluster)["phase"] == "Failed"
    _ask(cluster, "ask-2")
    assert _tick(cluster).jobs_created == []
    assert _req(cluster, "ask-2")["phase"] == "Refused"


def test_a_failed_restore_stops_the_approval(cluster: FakeCluster) -> None:
    _ask(cluster)
    (job,) = _tick(cluster).jobs_created
    _finish(cluster, job, verdict="refuted", restoreOk=False)
    _tick(cluster)
    assert _req(cluster)["verdict"] == "refuted"
    assert _apr(cluster)["phase"] == "Failed"
    assert "approve the experiment again" in _apr(cluster)["message"]


def test_the_job_refusing_is_the_requests_answer(cluster: FakeCluster) -> None:
    _ask(cluster)
    (job,) = _tick(cluster).jobs_created
    cluster.finish_job(job, succeeded=False, message='{"refused": "no sink credential"}')
    _tick(cluster)
    assert _req(cluster)["phase"] == "Refused"
    assert "no sink credential" in _req(cluster)["message"]
    assert _apr(cluster)["phase"] == "Ready"


def test_an_approval_deleted_during_the_run_fails_the_request(cluster: FakeCluster) -> None:
    _ask(cluster)
    _tick(cluster)
    del cluster.approvals["standing"]
    _tick(cluster)
    assert _req(cluster)["phase"] == "Failed"
    assert "deleted" in _req(cluster)["message"]


def test_a_runner_that_died_between_two_writes_does_not_start_twice(cluster: FakeCluster) -> None:
    _ask(cluster)
    _tick(cluster)
    del cluster.run_requests["ask-1"]["status"]
    assert _tick(cluster).jobs_created == []
    assert _req(cluster)["phase"] == "Starting"
    assert _apr(cluster)["onDemand"] == {"runsUsed": 1}


def test_finished_requests_are_removed_after_a_while(cluster: FakeCluster) -> None:
    _ask(cluster)
    (job,) = _tick(cluster).jobs_created
    _finish(cluster, job)
    _tick(cluster)
    ttl = ToolConfig().runner.job_ttl_seconds
    _tick(cluster, NOW + timedelta(seconds=ttl - 1))
    assert "ask-1" in cluster.run_requests
    _tick(cluster, NOW + timedelta(seconds=ttl + 1))
    assert cluster.run_requests == {}
