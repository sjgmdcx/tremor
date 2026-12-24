"""The runner's reconcile loop: approvals become Jobs, Jobs become status."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import yaml

from tremor import controller
from tremor.controller import FinishedRun, RunnerContext, job_name_for, reconcile_once
from tremor.killswitch import HaltFlag
from tremor.lease import lease_name, try_acquire
from tremor.resources import (
    api_group,
    api_version,
    approval_manifest,
    label_prefix,
    to_manifest,
)
from tremor.toolconfig import ToolConfig

from .runner_fakes import FakeCluster
from .signers import APPROVALS, approver, sign, signed_approval

NS = "tremor-system"
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def manifest(valid_yaml: str) -> dict[str, Any]:
    return to_manifest(yaml.safe_load(valid_yaml), namespace=NS)


@pytest.fixture
def cluster(manifest: dict[str, Any]) -> FakeCluster:
    c = FakeCluster()
    c.add_experiment(manifest)
    return c


def _ctx(config: ToolConfig | None = None, **runner: Any) -> RunnerContext:
    settings = {"jobImage": "registry.example/tremor-runner@sha256:" + "a" * 64, **runner}
    base = (config or ToolConfig()).model_dump(by_alias=True, exclude_none=True)
    if config is None or not config.approvals.approvers:
        base["approvals"] = APPROVALS
    base["runner"] = {**base.get("runner", {}), **settings}
    return RunnerContext(namespace=NS, config=ToolConfig.model_validate(base), holder="runner-0")


def _approve(
    cluster: FakeCluster, manifest: dict[str, Any], name: str = "run-1", **kw: Any
) -> None:
    by = kw.pop("approved_by", "alice")
    cluster.add_approval(
        signed_approval(
            manifest, name, *([by] if isinstance(by, str) else by), namespace=NS, at=NOW
        ),
        **kw,
    )


def _reconcile(cluster: FakeCluster, ctx: RunnerContext | None = None, now: datetime = NOW) -> Any:
    return reconcile_once(cluster, cluster.leases, ctx or _ctx(), now=now)


def _exp_status(cluster: FakeCluster) -> dict[str, Any]:
    status = cluster.experiments["demo-survives-pod-loss"].get("status")
    assert isinstance(status, dict)
    return status


def _apr_status(cluster: FakeCluster, name: str = "run-1") -> dict[str, Any]:
    status = cluster.approvals[name].get("status")
    assert isinstance(status, dict)
    return status


def _summary(**kw: Any) -> str:
    body = {
        "experiment": "demo-survives-pod-loss",
        "status": "completed",
        "verdict": "held",
        "runId": "abc123",
        "restoreOk": True,
        "exitCode": 0,
    }
    body.update(kw)
    return json.dumps(body)


# --- experiments without a runnable approval --------------------------------------


def test_unapproved_experiment_awaits_approval(cluster: FakeCluster) -> None:
    result = _reconcile(cluster)
    status = _exp_status(cluster)
    assert status["phase"] == "AwaitingApproval"
    assert status["observedSpecHash"].startswith("sha256:")
    assert cluster.jobs == {}
    assert result.jobs_created == []


def test_invalid_experiment_is_reported_and_never_run(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    cluster.experiments["demo-survives-pod-loss"]["spec"]["blastRadius"]["maxPods"] = 99
    _approve(cluster, cluster.experiments["demo-survives-pod-loss"])
    _reconcile(cluster)
    status = _exp_status(cluster)
    assert status["phase"] == "Invalid"
    assert "maxPods" in status["message"]
    assert cluster.jobs == {}
    assert _apr_status(cluster)["phase"] == "Pending"


def test_approval_for_a_missing_experiment_is_pending(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    del cluster.experiments["demo-survives-pod-loss"]
    _reconcile(cluster)
    status = _apr_status(cluster)
    assert status["phase"] == "Pending"
    assert "no Experiment" in status["message"]


def test_stale_approval_does_not_run(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    _approve(cluster, manifest)
    cluster.experiments["demo-survives-pod-loss"]["spec"]["duration"] = "45s"
    _reconcile(cluster)
    assert _apr_status(cluster)["phase"] == "Stale"
    assert cluster.jobs == {}
    assert _exp_status(cluster)["phase"] == "AwaitingApproval"


def test_approver_not_on_the_list_is_refused(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest, approved_by="mallory")
    config = ToolConfig.model_validate({"approvals": {"approvers": [approver("alice")]}})
    _reconcile(cluster, _ctx(config))
    status = _apr_status(cluster)
    assert status["phase"] == "Refused"
    assert "approvers" in status["message"]
    assert cluster.jobs == {}


# --- starting a run -----------------------------------------------------------------


def test_an_unsigned_approval_is_refused(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    cluster.add_approval(
        approval_manifest(manifest, approval_name="run-1", approved_by="alice", namespace=NS)
    )
    _reconcile(cluster)
    status = _apr_status(cluster)
    assert status["phase"] == "Refused"
    assert "not signed" in status["message"]
    assert cluster.jobs == {}


def test_four_eyes_waits_for_the_second_signature(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    config = ToolConfig.model_validate({"approvals": {**APPROVALS, "fourEyes": True}})
    _approve(cluster, manifest)
    _reconcile(cluster, _ctx(config))
    status = _apr_status(cluster)
    assert status["phase"] == "Pending"
    assert "second approver" in status["message"]
    assert cluster.jobs == {}
    cluster.approvals["run-1"] = sign(cluster.approvals["run-1"], "bob", at=NOW)
    _reconcile(cluster, _ctx(config))
    assert _apr_status(cluster)["phase"] == "Starting"
    assert len(cluster.jobs) == 1


def test_an_approval_that_waited_too_long_is_refused(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    reconcile_once(cluster, cluster.leases, _ctx(), now=NOW + timedelta(days=8))
    assert _apr_status(cluster)["phase"] == "Refused"
    assert "validHours" in _apr_status(cluster)["message"]


def test_matching_approval_starts_one_job(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    _approve(cluster, manifest)
    result = _reconcile(cluster)
    (job_name,) = cluster.jobs
    assert result.jobs_created == [job_name]
    apr = _apr_status(cluster)
    assert apr["phase"] == "Starting"
    assert apr["job"] == job_name
    assert _exp_status(cluster)["phase"] == "Running"


def test_job_name_is_short_and_stable() -> None:
    name = job_name_for("x" * 63, "uid-1")
    assert len(name) <= 63
    assert name == job_name_for("x" * 63, "uid-1")
    assert name != job_name_for("x" * 63, "uid-2")
    assert not name.endswith("-")


def test_job_shape(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    _approve(cluster, manifest)
    _reconcile(cluster, _ctx(credentialsSecret="tremor-credentials"))
    (job,) = cluster.jobs.values()
    name = job["metadata"]["name"]
    assert job["apiVersion"] == "batch/v1"
    labels = job["metadata"]["labels"]
    assert labels[f"{label_prefix()}/experiment"] == "demo-survives-pod-loss"
    assert labels[f"{label_prefix()}/approval"] == "run-1"
    assert (
        job["metadata"]["annotations"][f"{label_prefix()}/blast-radius"] == "namespace/tremor-demo"
    )
    (owner,) = job["metadata"]["ownerReferences"]
    assert owner["apiVersion"] == api_version()
    assert owner["kind"] == "Experiment"
    assert owner["blockOwnerDeletion"] is False
    spec = job["spec"]
    assert spec["backoffLimit"] == 0  # a chaos run is never retried by Kubernetes
    assert spec["activeDeadlineSeconds"] >= 30 + 120
    assert spec["ttlSecondsAfterFinished"] == 86400
    pod = spec["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["serviceAccountName"] == "tremor-job"
    (container,) = pod["containers"]
    assert container["image"].startswith("registry.example/tremor-runner@sha256:")
    assert container["args"] == [
        "run-resource",
        "demo-survives-pod-loss",
        "--approval",
        "run-1",
        "--job-name",
        name,
        "--namespace",
        NS,
    ]
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["TREMOR_CONFIG"] == "/etc/tremor/config.yaml"
    # The Job uses the runner's group, whatever its own environment would resolve.
    assert env["TREMOR_API_GROUP"] == api_group()
    # A TCP fault starts its clean-up Job from the image the run itself uses.
    assert env["TREMOR_RUNNER_IMAGE"] == container["image"]
    assert container["envFrom"] == [{"secretRef": {"name": "tremor-credentials", "optional": True}}]
    mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
    assert mounts["/etc/tremor"]["readOnly"] is True
    assert "/tmp" in mounts  # noqa: S108
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["config"]["configMap"]["name"] == "tremor-config"


def test_job_passes_pod_security_restricted(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    from .psa import restricted_violations

    _approve(cluster, manifest)
    _reconcile(cluster)
    (job,) = cluster.jobs.values()
    assert restricted_violations(job["spec"]["template"]["spec"]) == []


def test_no_image_means_no_job(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    _approve(cluster, manifest)
    ctx = RunnerContext(
        namespace=NS,
        config=ToolConfig.model_validate({"approvals": APPROVALS}),
        holder="runner-0",
        default_image=None,
    )
    _reconcile(cluster, ctx)
    assert cluster.jobs == {}
    assert "image" in _apr_status(cluster)["message"]


def test_default_image_comes_from_the_runner(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    ctx = RunnerContext(
        namespace=NS,
        config=ToolConfig.model_validate({"approvals": APPROVALS}),
        holder="runner-0",
        default_image="img@sha256:" + "b" * 64,
    )
    _reconcile(cluster, ctx)
    (job,) = cluster.jobs.values()
    assert job["spec"]["template"]["spec"]["containers"][0]["image"].startswith("img@")


def test_failed_job_create_is_retried(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    _approve(cluster, manifest)
    cluster.fail_create_job = True
    _reconcile(cluster)
    assert cluster.jobs == {}
    assert _apr_status(cluster)["phase"] == "Starting"
    cluster.fail_create_job = False
    _reconcile(cluster)
    assert len(cluster.jobs) == 1


def test_second_approval_waits_for_the_first_run(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest, "run-1", created="2026-12-21T11:00:00Z")
    _approve(cluster, manifest, "run-2", created="2026-12-21T11:05:00Z")
    _reconcile(cluster)
    assert len(cluster.jobs) == 1
    assert _apr_status(cluster, "run-1")["phase"] == "Starting"
    assert _apr_status(cluster, "run-2")["phase"] == "Waiting"


def test_busy_blast_radius_waits(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    _approve(cluster, manifest)
    try_acquire(
        cluster.leases,
        NS,
        lease_name("namespace/tremor-demo"),
        holder="tremor-other-job",
        duration_seconds=600,
        now=NOW,
    )
    _reconcile(cluster)
    assert cluster.jobs == {}
    status = _apr_status(cluster)
    assert status["phase"] == "Waiting"
    assert "tremor-other-job" in status["message"]
    assert _exp_status(cluster)["phase"] == "Waiting"


def test_two_experiments_on_one_namespace_do_not_start_together(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    other = json.loads(json.dumps(manifest))
    other["metadata"]["name"] = "second-experiment"
    cluster.add_experiment(other)
    _approve(cluster, manifest, "run-1")
    _approve(cluster, other, "run-2")
    _reconcile(cluster)
    assert len(cluster.jobs) == 1
    _reconcile(cluster)
    assert len(cluster.jobs) == 1  # the first Job is still active


# --- following a run ------------------------------------------------------------------


def _started(cluster: FakeCluster, manifest: dict[str, Any]) -> str:
    _approve(cluster, manifest)
    _reconcile(cluster)
    (name,) = cluster.jobs
    return name


def test_active_job_is_running(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    name = _started(cluster, manifest)
    cluster.start_job(name)
    _reconcile(cluster)
    assert _apr_status(cluster)["phase"] == "Running"
    assert _exp_status(cluster)["phase"] == "Running"


def test_finished_job_reports_its_verdict(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    name = _started(cluster, manifest)
    cluster.finish_job(name, succeeded=True, message=_summary())
    later = NOW + timedelta(minutes=2)
    result = _reconcile(cluster, now=later)
    apr = _apr_status(cluster)
    assert apr["phase"] == "Completed"
    assert apr["verdict"] == "held"
    assert apr["runId"] == "abc123"
    exp = _exp_status(cluster)
    assert exp["phase"] == "Completed"
    assert exp["lastRun"]["approval"] == "run-1"
    assert exp["lastRun"]["job"] == name
    assert exp["lastRun"]["verdict"] == "held"
    assert exp["lastRun"]["runId"] == "abc123"
    assert not result.needs_recover


def test_refuted_run_is_completed_not_failed(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    name = _started(cluster, manifest)
    cluster.finish_job(
        name, succeeded=False, message=_summary(verdict="refuted", status="aborted", exitCode=1)
    )
    _reconcile(cluster)
    assert _apr_status(cluster)["phase"] == "Completed"
    assert _exp_status(cluster)["lastRun"]["verdict"] == "refuted"


def test_job_refusal_is_reported(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    name = _started(cluster, manifest)
    cluster.finish_job(
        name, succeeded=False, message=json.dumps({"refused": "spec changed since approval"})
    )
    _reconcile(cluster)
    status = _apr_status(cluster)
    assert status["phase"] == "Refused"
    assert "spec changed" in status["message"]


def test_job_without_a_result_asks_for_recovery(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    name = _started(cluster, manifest)
    cluster.finish_job(name, succeeded=False)
    result = _reconcile(cluster)
    assert _apr_status(cluster)["phase"] == "Failed"
    assert _exp_status(cluster)["phase"] == "Failed"
    assert result.needs_recover


def test_vanished_job_is_failed(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    name = _started(cluster, manifest)
    cluster.start_job(name)
    _reconcile(cluster)
    del cluster.jobs[name]
    result = _reconcile(cluster)
    assert _apr_status(cluster)["phase"] == "Failed"
    assert "no longer exists" in _apr_status(cluster)["message"]
    assert result.needs_recover


def test_garbled_message_is_failed(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    name = _started(cluster, manifest)
    cluster.finish_job(name, succeeded=False, message="Traceback (most recent call last)")
    _reconcile(cluster)
    assert _apr_status(cluster)["phase"] == "Failed"


def test_used_approval_never_runs_again(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    name = _started(cluster, manifest)
    cluster.finish_job(name, succeeded=True, message=_summary())
    _reconcile(cluster)
    del cluster.jobs[name]  # TTL cleaned it up
    _reconcile(cluster)
    assert cluster.jobs == {}
    assert _apr_status(cluster)["phase"] == "Completed"


def test_used_approval_survives_experiment_recreation(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    name = _started(cluster, manifest)
    cluster.finish_job(name, succeeded=True, message=_summary())
    _reconcile(cluster)
    del cluster.jobs[name]
    cluster.experiments.clear()
    cluster.add_experiment(manifest)  # same spec, new object, empty status
    _reconcile(cluster)
    assert cluster.jobs == {}


def test_unchanged_state_writes_nothing(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    _approve(cluster, manifest)
    _reconcile(cluster)
    cluster.status_writes.clear()
    _reconcile(cluster)
    assert cluster.status_writes == []


def test_one_broken_object_does_not_stop_the_others(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    cluster.approvals["garbage"] = {
        "apiVersion": api_version(),
        "kind": "ExperimentApproval",
        "metadata": {"name": "garbage", "uid": "u", "creationTimestamp": "2026-12-21T09:00:00Z"},
        "spec": {"experiment": "demo-survives-pod-loss"},
    }
    _approve(cluster, manifest)
    _reconcile(cluster)
    assert len(cluster.jobs) == 1
    assert cluster.approvals["garbage"]["status"]["phase"] == "Refused"


# --- the kill switch ----------------------------------------------------------------


def test_no_job_starts_while_halted_and_approvals_wait(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    cluster.halt = HaltFlag(reason="incident", by="alice")
    assert _reconcile(cluster).jobs_created == []
    assert cluster.jobs == {}
    status = _apr_status(cluster)
    assert status["phase"] == "Waiting"
    assert "incident" in status["message"]

    cluster.halt = None
    assert len(_reconcile(cluster).jobs_created) == 1


def test_an_unreadable_switch_starts_nothing(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    cluster.fail_read_halt = True
    assert _reconcile(cluster).jobs_created == []
    assert "API server unavailable" in _apr_status(cluster)["message"]


def test_a_job_named_but_not_created_waits_for_the_switch(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    cluster.fail_create_job = True
    _reconcile(cluster)
    cluster.fail_create_job = False
    cluster.halt = HaltFlag()
    assert _reconcile(cluster).jobs_created == []
    assert _apr_status(cluster)["phase"] == "Starting"
    cluster.halt = None
    assert len(_reconcile(cluster).jobs_created) == 1


def test_running_jobs_are_still_followed_while_halted(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    (job,) = _reconcile(cluster).jobs_created
    cluster.halt = HaltFlag()
    cluster.finish_job(job, succeeded=False, message=_summary(verdict="inconclusive"))
    _reconcile(cluster)
    assert _apr_status(cluster)["phase"] == "Completed"


def test_module_exposes_phases() -> None:
    assert frozenset({"Completed", "Failed", "Refused"}) == controller.TERMINAL_PHASES


# --- report handoff ---------------------------------------------------------------------


def _created_job(cluster: FakeCluster) -> dict[str, Any]:
    (job,) = cluster.jobs.values()
    return job


def test_job_mounts_the_reports_volume_when_one_is_configured(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    config = ToolConfig.model_validate({"reports": {"volume": {"claim": "tremor-reports"}}})
    _approve(cluster, manifest)
    _reconcile(cluster, _ctx(config))
    pod = _created_job(cluster)["spec"]["template"]["spec"]
    assert {
        "name": "reports",
        "persistentVolumeClaim": {"claimName": "tremor-reports"},
    } in pod["volumes"]
    assert {"name": "reports", "mountPath": "/var/lib/tremor/reports"} in pod["containers"][0][
        "volumeMounts"
    ]
    # The container is not root, so the volume must be given to its group.
    assert pod["securityContext"]["fsGroup"] == 65532
    assert pod["securityContext"]["fsGroupChangePolicy"] == "OnRootMismatch"


@pytest.mark.parametrize("reports", [{}, {"bucket": {"name": "acme-chaos", "region": "eu-west-1"}}])
def test_job_has_no_claim_without_a_reports_volume(
    cluster: FakeCluster, manifest: dict[str, Any], reports: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    _reconcile(cluster, _ctx(ToolConfig.model_validate({"reports": reports})))
    pod = _created_job(cluster)["spec"]["template"]["spec"]
    assert [v["name"] for v in pod["volumes"]] == ["config", "tmp"]
    assert "fsGroup" not in pod["securityContext"]


def _finish(cluster: FakeCluster, manifest: dict[str, Any], **summary: Any) -> dict[str, Any]:
    _approve(cluster, manifest)
    _reconcile(cluster)
    (name,) = cluster.jobs
    cluster.finish_job(name, succeeded=True, message=_summary(**summary))
    _reconcile(cluster)
    return _apr_status(cluster)


def test_status_says_where_the_report_is(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    reports = [{"store": "bucket", "delivered": True, "location": "s3://acme-chaos/r/demo/run"}]
    status = _finish(cluster, manifest, reports=reports)
    assert status["reports"] == reports
    assert _exp_status(cluster)["lastRun"]["reports"] == reports


def test_status_message_says_when_a_report_was_not_stored(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    status = _finish(
        cluster,
        manifest,
        reports=[{"store": "bucket", "delivered": False, "error": "HTTP 403 AccessDenied"}],
    )
    assert status["phase"] == "Completed"
    assert status["verdict"] == "held"
    assert "report not stored in bucket: HTTP 403 AccessDenied" in status["message"]


# --- what the metrics are counted from ------------------------------------------------


def test_a_finished_run_is_handed_over_once(cluster: FakeCluster, manifest: dict[str, Any]) -> None:
    name = _started(cluster, manifest)
    message = _summary(
        verdict="refuted",
        status="aborted",
        abortCause="probe",
        restoreOk=True,
        restoreSeconds=4.5,
    )
    cluster.finish_job(name, succeeded=False, message=message)
    (run,) = _reconcile(cluster).finished
    assert run == FinishedRun(
        experiment="demo-survives-pod-loss",
        fault="pod-delete",
        phase="Completed",
        verdict="refuted",
        abort_cause="probe",
        restore_ok=True,
        restore_seconds=4.5,
    )
    assert _reconcile(cluster).finished == []


def test_a_run_is_not_handed_over_until_its_status_is_written(
    cluster: FakeCluster, manifest: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    name = _started(cluster, manifest)
    cluster.finish_job(name, succeeded=True, message=_summary())
    write = cluster.patch_approval_status

    def refuse(*args: Any) -> None:
        raise RuntimeError("API server unavailable")

    monkeypatch.setattr(cluster, "patch_approval_status", refuse)
    assert _reconcile(cluster).finished == []
    monkeypatch.setattr(cluster, "patch_approval_status", write)
    assert len(_reconcile(cluster).finished) == 1


def test_nonsense_in_a_result_is_not_counted(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    name = _started(cluster, manifest)
    message = _summary(
        verdict="held", abortCause="made-up", restoreOk="yes", restoreSeconds=float("nan")
    )
    cluster.finish_job(name, succeeded=True, message=message)
    (run,) = _reconcile(cluster).finished
    assert (run.abort_cause, run.restore_ok, run.restore_seconds) == (None, None, None)


def test_a_refused_approval_of_no_known_experiment_has_no_name(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    """Otherwise anyone who can create approvals could add a series per approval."""
    cluster.add_approval({"metadata": {"name": "bad"}, "spec": {"experiment": "invented"}})
    (run,) = _reconcile(cluster).finished
    assert (run.phase, run.experiment) == ("Refused", "")


def test_the_result_names_valid_experiments_and_counts_running_ones(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _started(cluster, manifest)
    result = _reconcile(cluster)
    assert result.experiments == {"demo-survives-pod-loss": "pod-delete"}
    assert result.running == 1


# --- status patches ----------------------------------------------------------------------


def test_status_that_no_longer_applies_is_removed(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    """The API server merges a status patch, so a key that is left out would stay."""
    _approve(cluster, manifest)
    cluster.halt = HaltFlag(reason="incident")
    _reconcile(cluster)
    assert "incident" in _exp_status(cluster)["message"]
    cluster.halt = None
    _reconcile(cluster)
    assert _exp_status(cluster)["phase"] == "Running"
    assert "message" not in _exp_status(cluster)


# --- change windows ----------------------------------------------------------------------

FROZEN = ToolConfig.model_validate(
    {"changeWindows": {"freezes": [{"name": "year-end", "from": "2026-12-18", "to": "2027-01-04"}]}}
)


def test_approval_outside_the_change_window_is_refused(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    _reconcile(cluster, _ctx(FROZEN))
    assert cluster.jobs == {}
    status = _apr_status(cluster)
    assert status["phase"] == "Refused"
    assert "year-end" in status["message"]
    assert status["refusal"] == {"by": "change-window", "nextOpening": "2027-01-05T00:00:00Z"}
    assert status["finishedAt"] == "2026-12-21T12:00:00Z"


def test_a_window_refusal_is_recorded_on_the_experiment(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    _reconcile(cluster, _ctx(FROZEN))
    status = _exp_status(cluster)
    assert status["phase"] == "AwaitingApproval"
    assert "lastRun" not in status
    assert status["lastRefusal"]["approval"] == "run-1"
    assert status["lastRefusal"]["at"] == "2026-12-21T12:00:00Z"
    assert "year-end" in status["lastRefusal"]["message"]


def test_a_refused_approval_does_not_run_when_the_window_opens(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    _approve(cluster, manifest)
    _reconcile(cluster, _ctx(FROZEN))
    _reconcile(cluster, _ctx(FROZEN), now=datetime(2027, 1, 6, 12, 0, tzinfo=timezone.utc))
    assert cluster.jobs == {}
    assert _apr_status(cluster)["phase"] == "Refused"


def test_a_job_refused_by_the_window_is_recorded_the_same_way(
    cluster: FakeCluster, manifest: dict[str, Any]
) -> None:
    name = _started(cluster, manifest)
    message = json.dumps({"refused": "freeze", "refusal": {"by": "change-window"}})
    cluster.finish_job(name, succeeded=False, message=message)
    _reconcile(cluster)
    assert _apr_status(cluster)["refusal"] == {"by": "change-window"}
    assert _exp_status(cluster)["lastRefusal"]["message"] == "freeze"
