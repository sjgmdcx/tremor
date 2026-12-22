"""The in-cluster runner's reconcile loop.

The runner is a long-lived Deployment. Every few seconds it lists the
Experiments, ExperimentApprovals and run Jobs in its own namespace and moves
each approval one step on:

``Pending`` / ``Stale`` / ``Waiting``
    Not runnable yet: no valid Experiment, the spec changed since approval, or
    another run holds the experiment or its blast radius, or the kill switch is on.
``Starting`` -> ``Running``
    The runner has named a Job for it, then created it, and the Job is active.
``Completed`` / ``Failed`` / ``Refused``
    Final. An approval is spent once its Job has run, so a new run needs a new
    approval. ``Completed`` means the run finished and has a verdict, whatever the
    verdict. ``Failed`` means the Job ended without a result, which usually means
    its pod was killed; the runner then sweeps the fault ledger.

The runner is the only writer of status on both resources. It never injects a
fault itself: each run happens in its own Job under a separate service account,
and the Job checks the approval's hash again before it starts (see
``tremor run-resource``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Protocol, get_args

from pydantic import ValidationError

from tremor.apigroup import API_GROUP_ENV
from tremor.handoff import VOLUME_DIR
from tremor.killswitch import HaltFlag
from tremor.lease import LeaseApi, blast_radius_key, holder_of, lease_name
from tremor.resources import (
    EXPERIMENT_KIND,
    ExperimentApproval,
    ResourceError,
    api_group,
    api_version,
    label_prefix,
    spec_hash,
)
from tremor.runner import AbortCause, Verdict
from tremor.schema import Experiment, ExperimentLoadError, experiment_from_document
from tremor.toolconfig import ToolConfig

log = logging.getLogger("tremor.runner")

TERMINAL_PHASES = frozenset({"Completed", "Failed", "Refused"})
IN_FLIGHT_PHASES = frozenset({"Starting", "Running"})

MANAGED_BY = {"app.kubernetes.io/name": "tremor", "app.kubernetes.io/component": "run"}
#: Kept free for restore and the report after the fault window ends.
JOB_DEADLINE_MARGIN_SECONDS = 600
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
    #: Completed, Failed or Refused.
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
        ],
        "env": [
            {"name": "TREMOR_CONFIG", "value": f"{CONFIG_DIR}/config.yaml"},
            # The runner's own group, so a Job never resolves a different one.
            {"name": API_GROUP_ENV, "value": api_group()},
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
        return {"phase": "Refused", "message": str(body["refused"])[:1000]}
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
        self.jobs = {str(j["metadata"]["name"]): j for j in api.list_jobs(ns)}
        self.busy_keys = {
            ((j.get("metadata") or {}).get("annotations") or {}).get(blast_radius_annotation())
            for j in self.jobs.values()
            if not _job_finished(j)
        } - {None}
        #: Why no Job may start now, or None. The kill switch being unreadable counts.
        self.halted = self._halted()
        #: approval name -> desired status
        self.desired: dict[str, dict[str, Any]] = {}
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
        if parsed is None or parsed.experiment is None or parsed.digest != apr["spec"]["specHash"]:
            return {
                **cur,
                "phase": "Failed",
                "finishedAt": _ts(self.now),
                "message": "the Experiment changed or was removed before its Job was created",
            }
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
            parsed.obj, parsed.experiment, apr, self.ctx, job_name=job_name, image=image, key=key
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
        if not self.ctx.config.approvals.allows(approval.spec.approved_by):
            return {
                "phase": "Refused",
                "message": f"{approval.spec.approved_by!r} is not in approvals.approvers in "
                "the tool config",
            }, None
        return None, parsed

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
                self.desired[name] = self._follow(apr, cur)
                if self.desired[name].get("phase") in IN_FLIGHT_PHASES:
                    in_flight.add(str(apr["spec"]["experiment"]))
                continue
            status, parsed = self._judge(apr)
            if status is not None:
                self.desired[name] = status
                continue
            if parsed is None:
                continue
            candidates.setdefault(str(parsed.obj["metadata"]["name"]), []).append(apr)
        for exp_name, waiting in candidates.items():
            self._start_one(exp_name, waiting, exp_name in in_flight)

    def _start_one(self, exp_name: str, waiting: list[dict[str, Any]], busy: bool) -> None:
        parsed = self.experiments[exp_name]
        if parsed.experiment is None:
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
        if self.halted is not None:
            self.desired[first["metadata"]["name"]] = {
                "phase": "Waiting",
                "message": self.halted[:1000],
            }
            return
        key = blast_radius_key(parsed.experiment)
        holder = holder_of(self.leases, self.ctx.namespace, lease_name(key), self.now)
        reason = None
        if key in self.busy_keys:
            reason = f"blast radius {key} is busy with another Tremor run"
        elif holder is not None:
            reason = f"blast radius {key} is held by {holder}"
        image = self.ctx.job_image
        name = str(first["metadata"]["name"])
        if reason:
            self.desired[name] = {"phase": "Waiting", "message": reason}
            return
        if image is None:
            self.desired[name] = {
                "phase": "Pending",
                "message": "no image for run Jobs: set runner.jobImage in the tool config "
                "or TREMOR_RUNNER_IMAGE on the runner",
            }
            return
        job_name = job_name_for(exp_name, str(first["metadata"].get("uid") or name))
        status = {
            "phase": "Starting",
            "job": job_name,
            "specHash": parsed.digest,
            "startedAt": _ts(self.now),
            "message": f"starting Job {job_name}",
        }
        # Record the Job's name before creating it, so the Job can check it was meant.
        self._write_approval(first, status)
        self.desired[name] = status
        self._create(parsed, first, job_name, image, key)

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
        runs = [(a, s) for a, s in mine if s.get("job")]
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
        if parsed.experiment is None:
            return {**base, "phase": "Invalid", "message": (parsed.error or "")[:2000]}
        phases = {s.get("phase") for _, s in mine}
        if phases & IN_FLIGHT_PHASES:
            return {**base, "phase": "Running", "message": None}
        waiting = [s for _, s in mine if s.get("phase") == "Waiting"]
        if waiting:
            return {**base, "phase": "Waiting", "message": waiting[0].get("message")}
        if last is not None:
            phase = "Completed" if last[1].get("phase") == "Completed" else "Failed"
            return {**base, "phase": phase, "message": last[1].get("message")}
        return {**base, "phase": "AwaitingApproval", "message": None}

    # --- writes -----------------------------------------------------------------------

    def _write_approval(self, apr: dict[str, Any], status: dict[str, Any]) -> None:
        status = _clean(status)
        if status == (apr.get("status") or {}):
            return
        self.api.patch_approval_status(self.ctx.namespace, apr["metadata"]["name"], status)
        ended = status.get("phase") in TERMINAL_PHASES
        if ended and (apr.get("status") or {}).get("phase") not in TERMINAL_PHASES:
            self.result.finished.append(self._finished(apr, status))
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
        for exp_name, parsed in self.experiments.items():
            status = _clean(self._experiment_status(exp_name, parsed))
            if status == (parsed.obj.get("status") or {}):
                continue
            try:
                self.api.patch_experiment_status(self.ctx.namespace, exp_name, status)
            except Exception as exc:
                log.warning("cannot update status of experiment %s: %s", exp_name, exc)


def reconcile_once(
    api: ClusterApi, leases: LeaseApi, ctx: RunnerContext, *, now: datetime | None = None
) -> ReconcileResult:
    """One pass over the runner's namespace."""
    r = _Reconciler(api, leases, ctx, now or datetime.now(timezone.utc))
    r.approvals_pass()
    r.write_all()
    r.result.running = sum(s.get("phase") in IN_FLIGHT_PHASES for s in r.desired.values())
    return r.result
