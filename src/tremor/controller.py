"""The in-cluster runner's reconcile loop.

The runner is a long-lived Deployment. Every few seconds it lists the
Experiments, ExperimentApprovals and run Jobs in its own namespace and moves
each approval one step on:

``Pending`` / ``Stale`` / ``Waiting``
    Not runnable yet: no valid Experiment, the spec changed since approval, the four-eyes
    rule still needs a second signature, or
    another run holds the experiment or its blast radius, or the kill switch is on.
``Scheduled``
    The experiment has a ``schedule`` and the next time has not come. Such an approval
    stands for every run: it goes through ``Starting`` and ``Running`` each time, keeps
    its latest runs in ``runs`` and comes back here. A time that falls outside the
    change windows is recorded as ``Refused``, and one that could not start within its
    deadline as ``Missed``. It stops for good when the schedule ends, or when a run
    may have left damage behind.
``Ready``
    The approval is for on-demand runs and some are left. It starts nothing itself: an
    ``ExperimentRunRequest`` does, and the approval then goes through ``Starting`` and
    ``Running``, keeps its latest runs in ``runs`` and comes back here. ``Completed`` once
    its runs are used up or its date has passed.
``Starting`` -> ``Running``
    The runner has named a Job for it, then created it, and the Job is active.
``Completed`` / ``Failed`` / ``Refused``
    Final. Without a schedule, an approval is spent once its Job has run, so a new run
    needs a new approval. ``Completed`` means the run finished and has a verdict, whatever the
    verdict. ``Refused`` includes an approval picked up outside the tool config's change
    windows: it does not wait for the next one. ``Failed`` means the Job ended without a
    result, which usually means its pod was killed; the runner then sweeps the fault
    ledger.

A run request is answered at once. Either its Job starts, and its status then follows that
run, or it is ``Refused`` for good, even where an approval would wait: whoever asked is waiting
for an answer now. ``passed`` in its status is true only for a run that held.

The runner is the only writer of status on all three resources. It never injects a
fault itself: each run happens in its own Job under a separate service account,
and the Job checks the approval's hash and signatures again before it starts (see
``tremor run-resource``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, get_args

from pydantic import ValidationError

from tremor.apigroup import API_GROUP_ENV
from tremor.changewindow import refuse_now, seconds_needed
from tremor.handoff import VOLUME_DIR
from tremor.killswitch import HaltFlag
from tremor.lease import LeaseApi, blast_radius_key, holder_of, lease_name
from tremor.resources import (
    EXPERIMENT_KIND,
    ExperimentApproval,
    ResourceError,
    RunRequest,
    api_group,
    api_version,
    label_prefix,
    spec_hash,
)
from tremor.runner import AbortCause, Verdict
from tremor.schedule import Schedule
from tremor.schema import Experiment, ExperimentLoadError, experiment_from_document
from tremor.signed_approval import (
    ApprovalIncompleteError,
    ApprovalRefusedError,
    authenticate,
)
from tremor.toolconfig import IMAGE_ENV, ToolConfig

log = logging.getLogger("tremor.runner")

TERMINAL_PHASES = frozenset({"Completed", "Failed", "Refused"})
IN_FLIGHT_PHASES = frozenset({"Starting", "Running"})

MANAGED_BY = {"app.kubernetes.io/name": "tremor", "app.kubernetes.io/component": "run"}
#: Kept free for restore and the report after the fault window ends.
JOB_DEADLINE_MARGIN_SECONDS = 600
#: How many past runs a standing approval lists in its status.
RUNS_KEPT = 10
#: How long after a request its Job may still be created. Later, nobody may be waiting.
REQUEST_START_SECONDS = 120
#: What each of them keeps from the status it had while it ran.
_RUN_KEYS = (
    "scheduledAt",
    "request",
    "phase",
    "job",
    "startedAt",
    "finishedAt",
    "verdict",
    "runStatus",
    "runId",
    "restoreOk",
    "message",
    "refusal",
    "reports",
)
CONFIG_DIR = "/etc/tremor"
NONROOT_UID = 65532
#: The Job's only writable path: an emptyDir, since the root filesystem is read-only.
TMP_DIR = "/tmp"  # noqa: S108


def experiment_label() -> str:
    return f"{label_prefix()}/experiment"


def approval_label() -> str:
    return f"{label_prefix()}/approval"


def blast_radius_annotation() -> str:
    return f"{label_prefix()}/blast-radius"


class ClusterApi(Protocol):
    def read_halt(self, namespace: str) -> HaltFlag | None: ...

    def get_experiment(self, namespace: str, name: str) -> dict[str, Any] | None: ...

    def get_approval(self, namespace: str, name: str) -> dict[str, Any] | None: ...

    def list_experiments(self, namespace: str) -> list[dict[str, Any]]: ...

    def list_approvals(self, namespace: str) -> list[dict[str, Any]]: ...

    def list_jobs(self, namespace: str) -> list[dict[str, Any]]: ...

    def list_run_requests(self, namespace: str) -> list[dict[str, Any]]: ...

    def get_run_request(self, namespace: str, name: str) -> dict[str, Any] | None: ...

    def patch_run_request_status(
        self, namespace: str, name: str, status: dict[str, Any]
    ) -> None: ...

    def delete_run_request(self, namespace: str, name: str, uid: str) -> None: ...

    def create_job(self, namespace: str, body: dict[str, Any]) -> bool: ...

    def job_message(self, namespace: str, job_name: str) -> str | None: ...

    def patch_experiment_status(
        self, namespace: str, name: str, status: dict[str, Any]
    ) -> None: ...

    def patch_approval_status(self, namespace: str, name: str, status: dict[str, Any]) -> None: ...


@dataclass(frozen=True)
class RunnerContext:
    namespace: str
    config: ToolConfig
    #: This runner replica, for logs.
    holder: str
    #: Image for run Jobs when the tool config names none: the runner's own.
    default_image: str | None = None

    @property
    def job_image(self) -> str | None:
        return self.config.runner.job_image or self.default_image


@dataclass(frozen=True)
class FinishedRun:
    """One run that ended, as the metrics count it."""

    #: Empty when the approval names no valid Experiment here.
    experiment: str
    #: Completed, Failed or Refused, or Missed for a scheduled time that passed.
    phase: str
    fault: str = ""
    verdict: str | None = None
    abort_cause: str | None = None
    restore_ok: bool | None = None
    restore_seconds: float | None = None


@dataclass
class ReconcileResult:
    jobs_created: list[str] = field(default_factory=list)
    #: A Job ended without a result, so a fault may still be open.
    needs_recover: bool = False
    #: Runs whose final status was written in this pass, so each appears once.
    finished: list[FinishedRun] = field(default_factory=list)
    #: The valid Experiments here, by name, with their fault type.
    experiments: dict[str, str] = field(default_factory=dict)
    #: Approvals whose Job was started and has not finished.
    running: int = 0


@dataclass
class _Parsed:
    obj: dict[str, Any]
    experiment: Experiment | None
    error: str | None
    digest: str | None


def _ts(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        # fromisoformat accepts "Z" only from Python 3.11.
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _carried(status: dict[str, Any]) -> dict[str, Any]:
    """What a standing approval keeps from one phase to the next."""
    kept: dict[str, Any] = {}
    if status.get("runs"):
        kept["runs"] = status["runs"]
    if status.get("onDemand"):
        kept["onDemand"] = status["onDemand"]
    last = (status.get("schedule") or {}).get("lastScheduledAt")
    if last:
        kept["schedule"] = {"lastScheduledAt": last}
    return kept


def _with_run(status: dict[str, Any], run: dict[str, Any]) -> list[dict[str, Any]]:
    record = {k: run[k] for k in _RUN_KEYS if run.get(k) is not None}
    if "message" in record:
        record["message"] = str(record["message"])[:500]
    return [record, *(status.get("runs") or [])][:RUNS_KEPT]


def _after_repeated_run(status: dict[str, Any]) -> dict[str, Any]:
    """A standing approval's status once one of its runs is over.

    A run that ended without a result, or whose restore failed, may have left damage. It
    stops the approval, so the next run never starts on top of it.
    """
    runs = _with_run(status, status)
    if status.get("phase") == "Failed" or status.get("restoreOk") is False:
        return {
            **status,
            "phase": "Failed",
            "message": f"{status.get('message')}. "
            f"{'The schedule has' if status.get('scheduledAt') else 'On-demand runs have'} "
            "stopped; approve the experiment again once its target is healthy",
            "runs": runs,
        }
    return {**_carried(status), "runs": runs}


def runs_used(status: dict[str, Any]) -> int:
    """How many on-demand runs an approval has started, from its status."""
    return int((status.get("onDemand") or {}).get("runsUsed") or 0)


def _newly_ended(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]]:
    """The runs a change of an approval's status says are over, oldest first.

    A standing approval lists each of its runs, and its own phase is not one. Any other
    approval is one run.
    """
    known = old.get("runs") or []
    runs = [r for r in new.get("runs") or [] if r not in known]
    if runs:
        return runs[::-1]
    phase = new.get("phase")
    if phase not in TERMINAL_PHASES or old.get("phase") in TERMINAL_PHASES:
        return []
    # Completed without a Job is a schedule or an on-demand approval that reached its end.
    return [] if phase == "Completed" and not new.get("job") else [new]


def job_name_for(experiment: str, approval_uid: str) -> str:
    digest = hashlib.sha256(approval_uid.encode("utf-8")).hexdigest()[:10]
    return f"tremor-{experiment[:40].rstrip('-')}-{digest}"


def _parse(obj: dict[str, Any]) -> _Parsed:
    name = str((obj.get("metadata") or {}).get("name"))
    try:
        exp = experiment_from_document(obj)
    except (ExperimentLoadError, ValidationError) as exc:
        return _Parsed(obj, None, str(exc), None)
    try:
        digest = spec_hash(name, obj.get("spec") or {})
    except ResourceError as exc:
        return _Parsed(obj, None, str(exc), None)
    return _Parsed(obj, exp, None, digest)


def _seed(exp_obj: dict[str, Any]) -> str:
    """What the times of a random schedule are drawn from.

    The Experiment's and not the approval's, so approving again never adds a run.
    """
    return str(exp_obj["metadata"]["uid"])


def _job_finished(job: dict[str, Any]) -> bool:
    status = job.get("status") or {}
    if status.get("succeeded") or status.get("failed"):
        return True
    return any(
        c.get("type") in {"Complete", "Failed"} and c.get("status") == "True"
        for c in status.get("conditions") or []
    )


def _job_active(job: dict[str, Any]) -> bool:
    return bool((job.get("status") or {}).get("active")) and not _job_finished(job)


def _clean(status: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in status.items() if v is not None}


def merge_patch(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """The merge patch that turns ``old`` into ``new``: a key that went away becomes null."""
    patch: dict[str, Any] = {k: None for k in old if k not in new}
    for key, value in new.items():
        before = old.get(key)
        if isinstance(value, dict) and isinstance(before, dict):
            value = merge_patch(before, value)
        patch[key] = value
    return patch


def _created(obj: dict[str, Any]) -> str:
    meta = obj.get("metadata") or {}
    return f"{meta.get('creationTimestamp') or ''}/{meta.get('name') or ''}"


def build_job(
    exp_obj: dict[str, Any],
    experiment: Experiment,
    approval: dict[str, Any],
    ctx: RunnerContext,
    *,
    job_name: str,
    image: str,
    key: str,
    request: str | None = None,
) -> dict[str, Any]:
    """The Job for one approved run, passing Pod Security "restricted"."""
    settings = ctx.config.runner
    exp_name = exp_obj["metadata"]["name"]
    apr_name = approval["metadata"]["name"]
    labels = {**MANAGED_BY, experiment_label(): exp_name, approval_label(): apr_name}
    deadline = (
        experiment.duration_seconds
        + experiment.restore.timeout_seconds
        + JOB_DEADLINE_MARGIN_SECONDS
    )
    container: dict[str, Any] = {
        "name": "tremor",
        "image": image,
        "args": [
            "run-resource",
            exp_name,
            "--approval",
            apr_name,
            "--job-name",
            job_name,
            "--namespace",
            ctx.namespace,
            *([] if request is None else ["--request", request]),
        ],
        "env": [
            {"name": "TREMOR_CONFIG", "value": f"{CONFIG_DIR}/config.yaml"},
            # The runner's own group, so a Job never resolves a different one.
            {"name": API_GROUP_ENV, "value": api_group()},
            # Some faults need a clean-up Job, which runs this same image.
            {"name": IMAGE_ENV, "value": image},
            {"name": "TREMOR_STARTED_BY", "value": f"tremor-runner (approval {apr_name})"},
            {"name": "HOME", "value": TMP_DIR},
        ],
        "volumeMounts": [
            {"name": "config", "mountPath": CONFIG_DIR, "readOnly": True},
            {"name": "tmp", "mountPath": TMP_DIR},
        ],
        "resources": {
            "requests": {"cpu": "50m", "memory": "128Mi"},
            "limits": {"memory": "512Mi"},
        },
        "terminationMessagePath": "/dev/termination-log",
        "terminationMessagePolicy": "File",
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        },
    }
    if settings.credentials_secret:
        container["envFrom"] = [
            {"secretRef": {"name": settings.credentials_secret, "optional": True}}
        ]
    volumes: list[dict[str, Any]] = [
        {"name": "config", "configMap": {"name": settings.config_map}},
        {"name": "tmp", "emptyDir": {"sizeLimit": "256Mi"}},
    ]
    pod_security: dict[str, Any] = {
        "runAsNonRoot": True,
        "runAsUser": NONROOT_UID,
        "runAsGroup": NONROOT_UID,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    reports = ctx.config.reports.volume
    if reports is not None:
        volumes.append({"name": "reports", "persistentVolumeClaim": {"claimName": reports.claim}})
        container["volumeMounts"].append({"name": "reports", "mountPath": VOLUME_DIR})
        # A new volume belongs to root; this gives it to the container's group.
        pod_security["fsGroup"] = NONROOT_UID
        pod_security["fsGroupChangePolicy"] = "OnRootMismatch"
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": ctx.namespace,
            "labels": labels,
            "annotations": {blast_radius_annotation(): key},
            "ownerReferences": [
                {
                    "apiVersion": api_version(),
                    "kind": EXPERIMENT_KIND,
                    "name": exp_name,
                    "uid": exp_obj["metadata"]["uid"],
                    "controller": True,
                    "blockOwnerDeletion": False,
                }
            ],
        },
        "spec": {
            # A chaos run is never retried by Kubernetes: a retry is a new approval.
            "backoffLimit": 0,
            "activeDeadlineSeconds": deadline,
            "ttlSecondsAfterFinished": settings.job_ttl_seconds,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "serviceAccountName": settings.job_service_account,
                    "automountServiceAccountToken": True,
                    "restartPolicy": "Never",
                    "enableServiceLinks": False,
                    "securityContext": pod_security,
                    "containers": [container],
                    "volumes": volumes,
                },
            },
        },
    }


def _reports(body: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, str]:
    """Where the Job stored its report, and a note for people if a store failed."""
    raw = body.get("reports")
    reports = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    failed = [r for r in reports if not r.get("delivered")]
    notes = [f"; report not stored in {r.get('store')}: {r.get('error')}" for r in failed]
    return reports or None, "".join(notes)


def _message_body(message: str | None) -> Any:
    try:
        return json.loads(message) if message else None
    except json.JSONDecodeError:
        return None


def _outcome(body: Any) -> dict[str, Any]:
    """Approval status fields from a finished Job's termination message."""
    if isinstance(body, dict) and body.get("refused"):
        refusal = body.get("refusal")
        return {
            "phase": "Refused",
            "message": str(body["refused"])[:1000],
            "refusal": refusal if isinstance(refusal, dict) else None,
        }
    if isinstance(body, dict) and body.get("verdict"):
        detail = body.get("error") or body.get("abortReason")
        reports, note = _reports(body)
        return {
            "phase": "Completed",
            "verdict": str(body["verdict"]),
            "runStatus": body.get("status"),
            "runId": body.get("runId"),
            "restoreOk": body.get("restoreOk"),
            "message": f"run {body.get('status')}, verdict {body['verdict']}"
            + (f": {detail}" if detail else "")
            + note,
            "reports": reports,
        }
    return {
        "phase": "Failed",
        "message": "the Job ended without a result; tremor recover will undo any fault it "
        "left once its ledger entry is stale",
    }


class _Reconciler:
    def __init__(
        self, api: ClusterApi, leases: LeaseApi, ctx: RunnerContext, now: datetime
    ) -> None:
        self.api = api
        self.leases = leases
        self.ctx = ctx
        self.now = now
        self.result = ReconcileResult()
        ns = ctx.namespace
        self.experiments = {str(o["metadata"]["name"]): _parse(o) for o in api.list_experiments(ns)}
        self.approvals = sorted(api.list_approvals(ns), key=_created)
        self.requests = sorted(api.list_run_requests(ns), key=_created)
        self.jobs = {str(j["metadata"]["name"]): j for j in api.list_jobs(ns)}
        self.busy_keys = {
            ((j.get("metadata") or {}).get("annotations") or {}).get(blast_radius_annotation())
            for j in self.jobs.values()
            if not _job_finished(j)
        } - {None}
        #: Why no Job may start now, or None. The kill switch being unreadable counts.
        self.halted = self._halted()
        #: approval name -> what a standing approval carries on from, where that changed
        self.current: dict[str, dict[str, Any]] = {}
        #: approval name -> desired status
        self.desired: dict[str, dict[str, Any]] = {}
        #: experiment name -> its on-demand approvals that allow a run now, oldest first
        self.ready: dict[str, list[dict[str, Any]]] = {}
        #: run request name -> desired status
        self.answers: dict[str, dict[str, Any]] = {}
        #: approval name -> what its Job said when it finished in this pass
        self.bodies: dict[str, dict[str, Any]] = {}
        self.result.experiments = {
            n: p.experiment.fault.type
            for n, p in self.experiments.items()
            if p.experiment is not None
        }

    def _halted(self) -> str | None:
        try:
            flag = self.api.read_halt(self.ctx.namespace)
        except Exception as exc:
            return f"no run starts while the kill switch cannot be read: {exc}"
        return None if flag is None else f"the kill switch is on: {flag.describe()}"

    # --- approvals ------------------------------------------------------------------

    def _follow(self, apr: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any]:
        job_name = cur["job"]
        job = self.jobs.get(job_name)
        if job is None:
            if cur.get("phase") == "Starting":
                return self._retry_create(apr, cur)
            self.result.needs_recover = True
            return {
                **cur,
                "phase": "Failed",
                "finishedAt": _ts(self.now),
                "message": f"Job {job_name} no longer exists and left no result",
            }
        if _job_finished(job):
            body = _message_body(self.api.job_message(self.ctx.namespace, job_name))
            outcome = _outcome(body)
            if isinstance(body, dict):
                self.bodies[str(apr["metadata"]["name"])] = body
            if outcome["phase"] == "Failed":
                self.result.needs_recover = True
            return {**cur, **outcome, "finishedAt": _ts(self.now)}
        if _job_active(job):
            return {**cur, "phase": "Running", "message": f"Job {job_name} is running"}
        return cur

    def _retry_create(self, apr: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any]:
        name = apr["spec"]["experiment"]
        parsed = self.experiments.get(name)
        due = _time(cur.get("scheduledAt"))
        if parsed is None or parsed.experiment is None or parsed.digest != apr["spec"]["specHash"]:
            return {
                **cur,
                "phase": "Failed" if due is None and not cur.get("request") else "Missed",
                "finishedAt": _ts(self.now),
                "message": "the Experiment changed or was removed before its Job was created",
            }
        schedule = parsed.experiment.schedule
        if schedule is not None and due is not None and self._is_late(schedule, due):
            return {
                **cur,
                "phase": "Missed",
                "finishedAt": _ts(self.now),
                "message": f"Job {cur['job']} could not be created in time",
            }
        gone = self._requester_gone(cur)
        if gone is not None:
            return {**cur, "phase": "Missed", "finishedAt": _ts(self.now), "message": gone}
        image = self.ctx.job_image
        key = blast_radius_key(parsed.experiment)
        if image is None:
            return {**cur, "message": "no image for run Jobs"}
        if self.halted is not None:
            return {**cur, "message": self.halted[:1000]}
        self._create(parsed, apr, cur["job"], image, key)
        return cur

    def _create(
        self, parsed: _Parsed, apr: dict[str, Any], job_name: str, image: str, key: str
    ) -> None:
        if parsed.experiment is None:
            return
        body = build_job(
            parsed.obj,
            parsed.experiment,
            apr,
            self.ctx,
            job_name=job_name,
            image=image,
            key=key,
            request=((apr.get("status") or {}).get("request") or {}).get("name"),
        )
        self.busy_keys.add(key)
        try:
            created = self.api.create_job(self.ctx.namespace, body)
        except Exception as exc:
            log.warning("cannot create Job %s yet: %s", job_name, exc)
            return
        if created:
            self.result.jobs_created.append(job_name)
            log.info("started Job %s for approval %s", job_name, apr["metadata"]["name"])

    def _judge(self, apr: dict[str, Any]) -> tuple[dict[str, Any] | None, _Parsed | None]:
        """Status for an approval not yet started, or None and the experiment if runnable."""
        try:
            approval = ExperimentApproval.from_resource(apr)
        except ResourceError as exc:
            return {"phase": "Refused", "message": str(exc)[:1000]}, None
        name = approval.spec.experiment
        parsed = self.experiments.get(name)
        if parsed is None:
            return {"phase": "Pending", "message": f"no Experiment named {name!r} here"}, None
        if parsed.experiment is None:
            return {
                "phase": "Pending",
                "message": f"Experiment {name!r} is invalid; see its status",
            }, None
        if parsed.digest != approval.spec.spec_hash:
            return {
                "phase": "Stale",
                "message": f"Experiment {name!r} has changed since it was approved",
            }, None
        ended = self._on_demand_ended(approval)
        if ended is not None:
            return {"phase": "Completed", "message": ended}, None
        try:
            authenticate(
                approval,
                self.ctx.config.approvals,
                now=self.now,
                standing=parsed.experiment.schedule is not None,
            )
        except ApprovalIncompleteError as exc:
            return {"phase": "Pending", "message": str(exc)[:1000]}, None
        except ApprovalRefusedError as exc:
            return {"phase": "Refused", "message": str(exc)[:1000]}, None
        return None, parsed

    def _on_demand_ended(self, approval: ExperimentApproval) -> str | None:
        """Why an approval for on-demand runs allows no more of them, or None."""
        limits = approval.spec.on_demand
        if limits is None:
            return None
        if self.now >= limits.until:
            return f"on-demand runs ended on {_ts(limits.until)}"
        used = runs_used(self.current.get(approval.metadata.name) or {})
        if used >= limits.max_runs:
            if limits.max_runs == 1:
                return "the only run of this approval has been used"
            return f"all {limits.max_runs} runs of this approval have been used"
        return None

    def approvals_pass(self) -> None:
        candidates: dict[str, list[dict[str, Any]]] = {}
        in_flight: set[str] = set()
        for apr in self.approvals:
            name = str(apr["metadata"]["name"])
            cur = dict(apr.get("status") or {})
            if cur.get("phase") in TERMINAL_PHASES:
                self.desired[name] = cur
                continue
            if cur.get("job") and cur.get("phase") in IN_FLIGHT_PHASES:
                cur = self._follow(apr, cur)
                over = cur.get("phase") not in IN_FLIGHT_PHASES
                if over and (cur.get("scheduledAt") or cur.get("request")):
                    cur = _after_repeated_run(cur)
                if "phase" in cur:
                    self.desired[name] = cur
                    if not over:
                        in_flight.add(str(apr["spec"]["experiment"]))
                    continue
            self.current[name] = cur
            status, parsed = self._judge(apr)
            if status is not None:
                self.desired[name] = {**_carried(cur), **status}
                continue
            if parsed is None:
                continue
            exp_name = str(parsed.obj["metadata"]["name"])
            if (apr["spec"].get("onDemand")) is not None:
                self._stand_ready(exp_name, apr)
                continue
            candidates.setdefault(exp_name, []).append(apr)
        for exp_name, waiting in candidates.items():
            self._start_one(exp_name, waiting, exp_name in in_flight)

    def _start_one(self, exp_name: str, waiting: list[dict[str, Any]], busy: bool) -> None:
        parsed = self.experiments[exp_name]
        if parsed.experiment is None:
            return
        if parsed.experiment.schedule is not None:
            self._start_scheduled(parsed, parsed.experiment.schedule, waiting, busy)
            return
        refusal = refuse_now(self.ctx.config.change_windows, parsed.experiment, self.now)
        if refusal is not None:
            for apr in waiting:
                self.desired[apr["metadata"]["name"]] = {
                    "phase": "Refused",
                    "finishedAt": _ts(self.now),
                    "message": refusal.message[:1000],
                    "refusal": refusal.to_status(),
                }
            return
        first, rest = waiting[0], waiting[1:]
        for apr in rest:
            self.desired[apr["metadata"]["name"]] = {
                "phase": "Waiting",
                "message": "an earlier approval of this experiment runs first",
            }
        if busy:
            self.desired[first["metadata"]["name"]] = {
                "phase": "Waiting",
                "message": "another run of this experiment is in progress",
            }
            return
        name = str(first["metadata"]["name"])
        reason = self._held_back(parsed.experiment)
        if reason is not None:
            self.desired[name] = {"phase": "Waiting", "message": reason}
            return
        uid = str(first["metadata"].get("uid") or name)
        self._launch(parsed, parsed.experiment, first, job_name_for(exp_name, uid))

    def _held_back(self, experiment: Experiment) -> str | None:
        """Why a run that is otherwise ready must wait: the kill switch or another run."""
        if self.halted is not None:
            return self.halted[:1000]
        key = blast_radius_key(experiment)
        if key in self.busy_keys:
            return f"blast radius {key} is busy with another Tremor run"
        holder = holder_of(self.leases, self.ctx.namespace, lease_name(key), self.now)
        return None if holder is None else f"blast radius {key} is held by {holder}"

    def _launch(
        self,
        parsed: _Parsed,
        experiment: Experiment,
        apr: dict[str, Any],
        job_name: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        name = str(apr["metadata"]["name"])
        image = self.ctx.job_image
        if image is None:
            self.desired[name] = {
                **_carried(self.current.get(name) or {}),
                "phase": "Pending",
                "message": "no image for run Jobs: set runner.jobImage in the tool config "
                "or TREMOR_RUNNER_IMAGE on the runner",
            }
            return
        status = {
            "phase": "Starting",
            "job": job_name,
            "specHash": parsed.digest,
            "startedAt": _ts(self.now),
            "message": f"starting Job {job_name}",
            **(extra or {}),
        }
        # Record the Job's name before creating it, so the Job can check it was meant.
        self._write_approval(apr, status)
        self.desired[name] = status
        self._create(parsed, apr, job_name, image, blast_radius_key(experiment))

    # --- schedules --------------------------------------------------------------------

    def _is_late(self, schedule: Schedule, due: datetime) -> bool:
        return self.now - due > timedelta(seconds=schedule.starting_deadline_seconds)

    def _due(self, schedule: Schedule, apr: dict[str, Any], seed: str) -> datetime | None:
        """The newest scheduled time this approval has not dealt with yet.

        Times from before the approval was created are not its business.
        """
        cur = self.current.get(str(apr["metadata"]["name"])) or {}
        since = _time((cur.get("schedule") or {}).get("lastScheduledAt")) or _time(
            apr["metadata"].get("creationTimestamp")
        )
        return None if since is None else schedule.latest_due(since, self.now, seed)

    def _start_scheduled(
        self, parsed: _Parsed, schedule: Schedule, waiting: list[dict[str, Any]], busy: bool
    ) -> None:
        """Start the run that is due on the oldest approval; the others stand by."""
        standby = waiting if busy else waiting[1:]
        for apr in standby:
            name = str(apr["metadata"]["name"])
            kept = _carried(self.current.get(name) or {})
            passed = self._due(schedule, apr, _seed(parsed.obj))
            if passed is not None:
                # Left to the approval in force, so taking over later catches up on nothing.
                kept["schedule"] = {"lastScheduledAt": _ts(passed)}
            self.desired[name] = {
                **kept,
                "phase": "Waiting",
                "message": "an earlier approval of this schedule is in force",
            }
        if not busy:
            self._advance(parsed, schedule, waiting[0])

    def _advance(self, parsed: _Parsed, schedule: Schedule, apr: dict[str, Any]) -> None:
        if parsed.experiment is None:
            return
        name = str(apr["metadata"]["name"])
        cur = self.current.get(name) or {}
        kept = _carried(cur)
        due = self._due(schedule, apr, _seed(parsed.obj))
        if due is not None:
            run: dict[str, Any] = {"scheduledAt": _ts(due), "finishedAt": _ts(self.now)}
            dealt_with = {"lastScheduledAt": _ts(due)}
            refusal = refuse_now(self.ctx.config.change_windows, parsed.experiment, self.now)
            held_back = self._held_back(parsed.experiment)
            if self._is_late(schedule, due):
                why = cur.get("message") if cur.get("phase") in {"Waiting", "Pending"} else None
                limit = schedule.starting_deadline_seconds
                run["phase"] = "Missed"
                run["message"] = f"not started within {limit}s of its time" + (
                    f": {why}" if why else ""
                )
            elif refusal is not None:
                run["phase"] = "Refused"
                run["message"] = refusal.message
                run["refusal"] = refusal.to_status()
            elif held_back is not None:
                self.desired[name] = {**kept, "phase": "Waiting", "message": held_back}
                return
            else:
                uid = str(apr["metadata"].get("uid") or name)
                job_name = job_name_for(str(parsed.obj["metadata"]["name"]), f"{uid}/{_ts(due)}")
                extra = {**kept, "scheduledAt": _ts(due), "schedule": dealt_with}
                self._launch(parsed, parsed.experiment, apr, job_name, extra)
                return
            log.info("scheduled run of approval %s: %s, %s", name, run["phase"], run["message"])
            kept = {"runs": _with_run(kept, run), "schedule": dealt_with}
        following = schedule.next_after(self.now, _seed(parsed.obj))
        if following is None:
            self.desired[name] = {
                **kept,
                "phase": "Completed",
                "message": f"the schedule ended on {schedule.until}",
            }
            return
        blocked = self.ctx.config.change_windows.blocked(
            following, seconds_needed(parsed.experiment)
        )
        self.desired[name] = {
            **kept,
            "phase": "Scheduled",
            "schedule": {**kept.get("schedule", {}), "nextRunAt": _ts(following)},
            "message": f"the next run will be refused: {blocked}" if blocked else None,
        }

    # --- run requests -----------------------------------------------------------------

    def _stand_ready(self, exp_name: str, apr: dict[str, Any]) -> None:
        name = str(apr["metadata"]["name"])
        kept = _carried(self.current.get(name) or {})
        limits = ExperimentApproval.from_resource(apr).spec.on_demand
        if limits is None:
            return
        left = limits.max_runs - runs_used(kept)
        self.desired[name] = {
            **kept,
            "phase": "Ready",
            "message": f"{left} of {limits.max_runs} runs left, until {_ts(limits.until)}",
        }
        self.ready.setdefault(exp_name, []).append(apr)

    def _requester_gone(self, cur: dict[str, Any]) -> str | None:
        """Why a Job named for a request and not created yet must not be, or None."""
        wanted = cur.get("request")
        if not wanted:
            return None
        named = _time(cur.get("startedAt"))
        if named is not None and self.now - named > timedelta(seconds=REQUEST_START_SECONDS):
            return f"Job {cur['job']} could not be created in time"
        for req in self.requests:
            if req["metadata"].get("uid") == wanted.get("uid"):
                cancelled = (req.get("spec") or {}).get("cancel")
                return "cancelled before it started" if cancelled else None
        return "the run request was deleted before its run started"

    def requests_pass(self) -> None:
        for req in self.requests:
            cur = dict(req.get("status") or {})
            if cur.get("phase") in TERMINAL_PHASES:
                self._tidy(req, cur)
            else:
                self.answers[str(req["metadata"]["name"])] = self._answer(req, cur)

    def _tidy(self, req: dict[str, Any], status: dict[str, Any]) -> None:
        """Remove an answered request once its Job would be gone too."""
        ended = _time(status.get("finishedAt"))
        keep = timedelta(seconds=self.ctx.config.runner.job_ttl_seconds)
        if ended is None or self.now - ended <= keep:
            return
        meta = req["metadata"]
        try:
            self.api.delete_run_request(self.ctx.namespace, meta["name"], str(meta.get("uid")))
        except Exception as exc:
            log.warning("cannot remove run request %s: %s", meta["name"], exc)

    def _answer(self, req: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any]:
        experiment = str((req.get("spec") or {}).get("experiment"))
        # Known from the request alone, so a run is found again even if the runner died
        # before it wrote the request's status.
        job_name = cur.get("job") or job_name_for(experiment, str(req["metadata"].get("uid")))
        run = self._run_of(job_name)
        if run is not None:
            return run
        if cur.get("job"):
            return {
                **cur,
                "phase": "Failed",
                "finishedAt": _ts(self.now),
                "passed": False,
                "message": f"approval {cur.get('approval')} was deleted during the run, so how "
                f"Job {job_name} ended is not known here",
            }
        refusal = self._start_requested(req, experiment, job_name)
        run = self._run_of(job_name)
        if run is not None:
            return run
        return {
            "phase": "Refused",
            "finishedAt": _ts(self.now),
            "passed": False,
            **(refusal or {"message": "the run could not be started"}),
        }

    def _run_of(self, job_name: str) -> dict[str, Any] | None:
        """A request's status, from the approval that its run is recorded on."""
        for apr in self.approvals:
            name = str(apr["metadata"]["name"])
            status = self.desired.get(name, apr.get("status") or {})
            for run in (*(status.get("runs") or []), status):
                if run.get("job") != job_name:
                    continue
                answer = {k: run[k] for k in _RUN_KEYS if k != "request" and k in run}
                answer["approval"] = name
                if answer.get("phase") not in IN_FLIGHT_PHASES:
                    if answer.get("phase") == "Missed":
                        answer["phase"] = "Refused"
                    answer["passed"] = answer.get("verdict") == Verdict.HELD.value
                return answer
        return None

    def _start_requested(
        self, req: dict[str, Any], exp_name: str, job_name: str
    ) -> dict[str, Any] | None:
        """Start the run a new request asks for, or say why not."""
        try:
            request = RunRequest.from_resource(req)
        except ResourceError as exc:
            return {"message": str(exc)[:1000]}
        if request.spec.cancel:
            return {"message": "cancelled before it started"}
        created = _time(req["metadata"].get("creationTimestamp"))
        if created is None or self.now - created > timedelta(seconds=REQUEST_START_SECONDS):
            return {"message": f"the runner did not see it within {REQUEST_START_SECONDS}s"}
        parsed = self.experiments.get(exp_name)
        if parsed is None:
            return {"message": f"no Experiment named {exp_name!r} here"}
        if parsed.experiment is None:
            return {"message": f"Experiment {exp_name!r} is invalid; see its status"}
        ready = self.ready.get(exp_name)
        if not ready:
            return {"message": self._why_not_ready(exp_name)}
        refusal = refuse_now(self.ctx.config.change_windows, parsed.experiment, self.now)
        if refusal is not None:
            return {"message": refusal.message[:1000], "refusal": refusal.to_status()}
        held_back = self._held_back(parsed.experiment)
        if held_back is not None:
            return {"message": held_back}
        if self.ctx.job_image is None:
            return {"message": "no image for run Jobs: see the runner's configuration"}
        apr = ready.pop(0)
        kept = _carried(self.current.get(str(apr["metadata"]["name"])) or {})
        asked_by = {
            "name": request.metadata.name,
            "uid": request.metadata.uid,
            "requestedBy": request.spec.requested_by,
        }
        extra = {
            **kept,
            "request": _clean(asked_by),
            # Counted before the Job exists, so no crash can give a run away for free.
            "onDemand": {"runsUsed": runs_used(kept) + 1},
        }
        self._launch(parsed, parsed.experiment, apr, job_name, extra)
        return None

    def _why_not_ready(self, exp_name: str) -> str:
        found = [
            (str(a["metadata"]["name"]), self.desired.get(a["metadata"]["name"]) or {})
            for a in self.approvals
            if (a.get("spec") or {}).get("experiment") == exp_name
            and a["spec"].get("onDemand") is not None
        ]
        if any(s.get("phase") in IN_FLIGHT_PHASES for _, s in found):
            return f"another requested run of {exp_name!r} is in progress"
        if not found:
            return f"nobody has approved {exp_name!r} for on-demand runs"
        name, status = found[-1]
        return f"approval {name} is {status.get('phase')}: {status.get('message')}"[:1000]

    # --- experiments ----------------------------------------------------------------

    def _experiment_status(self, exp_name: str, parsed: _Parsed) -> dict[str, Any]:
        mine = [
            (a, self.desired.get(a["metadata"]["name"], a.get("status") or {}))
            for a in self.approvals
            if (a.get("spec") or {}).get("experiment") == exp_name
        ]
        base: dict[str, Any] = {
            "observedGeneration": (parsed.obj.get("metadata") or {}).get("generation"),
            "observedSpecHash": parsed.digest,
        }
        # A standing approval's past runs count like those of approvals used once.
        history = [(a, r) for a, s in mine for r in (s, *(s.get("runs") or []))]
        runs = [(a, r) for a, r in history if r.get("job")]
        last = max(runs, key=lambda r: str(r[1].get("startedAt") or ""), default=None)
        if last is not None:
            a, s = last
            base["lastRun"] = _clean(
                {
                    "approval": a["metadata"]["name"],
                    "job": s.get("job"),
                    "phase": s.get("phase"),
                    "runId": s.get("runId"),
                    "verdict": s.get("verdict"),
                    "reports": s.get("reports"),
                    "startedAt": s.get("startedAt"),
                    "finishedAt": s.get("finishedAt"),
                }
            )
        refusals = [
            {
                "approval": a["metadata"]["name"],
                "at": r.get("finishedAt"),
                "message": r.get("message"),
            }
            for a, r in history
            if r.get("refusal") or r.get("phase") == "Missed"
        ]
        if refusals:
            base["lastRefusal"] = max(refusals, key=lambda r: str(r["at"] or ""))
        if parsed.experiment is None:
            return {**base, "phase": "Invalid", "message": (parsed.error or "")[:2000]}
        phases = {s.get("phase") for _, s in mine}
        if phases & IN_FLIGHT_PHASES:
            return {**base, "phase": "Running", "message": None}
        scheduled = [s for _, s in mine if s.get("phase") == "Scheduled"]
        if scheduled:
            status = scheduled[0]
            return {
                **base,
                "phase": "Scheduled",
                "nextRunAt": (status.get("schedule") or {}).get("nextRunAt"),
                "message": status.get("message"),
            }
        waiting = [s for _, s in mine if s.get("phase") == "Waiting"]
        if waiting:
            return {**base, "phase": "Waiting", "message": waiting[0].get("message")}
        ready = [s for _, s in mine if s.get("phase") == "Ready"]
        if ready:
            return {**base, "phase": "Ready", "message": ready[0].get("message")}
        if last is not None:
            phase = "Completed" if last[1].get("phase") == "Completed" else "Failed"
            return {**base, "phase": phase, "message": last[1].get("message")}
        return {**base, "phase": "AwaitingApproval", "message": None}

    # --- writes -----------------------------------------------------------------------

    def _write_approval(self, apr: dict[str, Any], status: dict[str, Any]) -> None:
        status = _clean(status)
        if status == (apr.get("status") or {}):
            return
        patch = merge_patch(apr.get("status") or {}, status)
        self.api.patch_approval_status(self.ctx.namespace, apr["metadata"]["name"], patch)
        for run in _newly_ended(apr.get("status") or {}, status):
            self.result.finished.append(self._finished(apr, run))
        apr["status"] = status

    def _finished(self, apr: dict[str, Any], status: dict[str, Any]) -> FinishedRun:
        name = str((apr.get("spec") or {}).get("experiment") or "")
        parsed = self.experiments.get(name)
        exp = parsed.experiment if parsed is not None else None
        # Only known names become labels: anyone who can create approvals can invent one.
        run = FinishedRun(
            experiment=name if exp is not None else "",
            fault=exp.fault.type if exp is not None else "",
            phase=str(status["phase"]),
        )
        if run.phase != "Completed":
            return run
        body = self.bodies.get(str(apr["metadata"]["name"]), {})
        verdict, cause = body.get("verdict"), body.get("abortCause")
        ok, seconds = body.get("restoreOk"), body.get("restoreSeconds")
        return replace(
            run,
            verdict=verdict if verdict in [v.value for v in Verdict] else None,
            abort_cause=cause if cause in get_args(AbortCause) else None,
            restore_ok=ok if isinstance(ok, bool) else None,
            restore_seconds=float(seconds)
            if isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds >= 0
            else None,
        )

    def write_all(self) -> None:
        for apr in self.approvals:
            name = apr["metadata"]["name"]
            if name in self.desired:
                try:
                    self._write_approval(apr, self.desired[name])
                except Exception as exc:
                    log.warning("cannot update status of approval %s: %s", name, exc)
        for req in self.requests:
            name = str(req["metadata"]["name"])
            old, new = req.get("status") or {}, _clean(self.answers.get(name) or {})
            if name not in self.answers or new == old:
                continue
            try:
                self.api.patch_run_request_status(self.ctx.namespace, name, merge_patch(old, new))
            except Exception as exc:
                log.warning("cannot update status of run request %s: %s", name, exc)
        for exp_name, parsed in self.experiments.items():
            status = _clean(self._experiment_status(exp_name, parsed))
            old = parsed.obj.get("status") or {}
            if status == old:
                continue
            try:
                self.api.patch_experiment_status(
                    self.ctx.namespace, exp_name, merge_patch(old, status)
                )
            except Exception as exc:
                log.warning("cannot update status of experiment %s: %s", exp_name, exc)


def reconcile_once(
    api: ClusterApi, leases: LeaseApi, ctx: RunnerContext, *, now: datetime | None = None
) -> ReconcileResult:
    """One pass over the runner's namespace."""
    r = _Reconciler(api, leases, ctx, now or datetime.now(timezone.utc))
    r.approvals_pass()
    r.requests_pass()
    r.write_all()
    r.result.running = sum(s.get("phase") in IN_FLIGHT_PHASES for s in r.desired.values())
    return r.result
