"""Workload faults: scale a Deployment or StatefulSet down.

These need no privileged pod, no daemon and no right to change nodes: only
namespaced rights on the workload itself.

Before the change, and on a dry run, :class:`WorkloadEngine` refuses the run if:

- the workload does not exist, or is not settled with every replica ready;
- any of its pods is outside the blast radius's label selector;
- it would lose more pods than ``blastRadius.maxPods``;
- a HorizontalPodAutoscaler targets it, as the autoscaler would undo the fault;
- it is a StatefulSet that deletes its volume claims when scaled down.

The undo is recorded in the fault ledger before the change. It reads the workload
first and acts only if it still looks as this run left it, so a change someone made
since is never overwritten. Restore and ``tremor recover`` run the same undo.

PodDisruptionBudgets do not apply: Kubernetes checks them for evictions only.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from tremor.engines.base import (
    EngineError,
    Injection,
    RestoreResult,
    TargetSnapshot,
    UndoAction,
    UndoRecorder,
    record_undo,
)
from tremor.engines.kubernetes import (
    DEFAULT_REQUEST_TIMEOUT,
    RESTORE_POLL_SECONDS,
    KubernetesEngine,
    _describe,
    _is_eligible,
)
from tremor.schema import Experiment, ScaleDownFault, Workload

#: How often an undo re-reads a workload that changed while it was being written.
CONFLICT_TRIES = 5
_METHODS = {"Deployment": "deployment", "StatefulSet": "stateful_set"}

Undo = Callable[[UndoAction], tuple[str, str]]


def _status_code(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


class _Apps:
    """The few ``AppsV1Api`` calls these faults make, for either kind of workload."""

    def __init__(self, apps_v1: Any, request_timeout: float) -> None:
        self._api = apps_v1
        self._timeout = request_timeout

    def read(self, kind: str, namespace: str, name: str, *, scale: bool = False) -> Any | None:
        """The workload, or its scale. None if it does not exist."""
        method = f"read_namespaced_{_METHODS[kind]}{'_scale' if scale else ''}"
        try:
            return getattr(self._api, method)(name, namespace, _request_timeout=self._timeout)
        except Exception as exc:
            if _status_code(exc) == 404:
                return None
            raise EngineError(
                f"reading {kind.lower()}/{name} in {namespace!r} failed: {_describe(exc)}"
            ) from exc

    def patch(
        self, kind: str, namespace: str, name: str, body: dict[str, Any], *, scale: bool = False
    ) -> bool:
        """Apply the patch. False if the object changed since the version in ``body``."""
        method = f"patch_namespaced_{_METHODS[kind]}{'_scale' if scale else ''}"
        try:
            getattr(self._api, method)(name, namespace, body, _request_timeout=self._timeout)
        except Exception as exc:
            if _status_code(exc) == 409:
                return False
            raise EngineError(
                f"changing {kind.lower()}/{name} in {namespace!r} failed: {_describe(exc)}"
            ) from exc
        return True


def _selector(workload: Any) -> str:
    """The workload's pod selector in the form list calls take."""
    selector = workload.spec.selector
    labels = getattr(selector, "match_labels", None) or {}
    terms = [f"{key}={value}" for key, value in sorted(labels.items())]
    for expr in getattr(selector, "match_expressions", None) or []:
        values = ",".join(expr.values or [])
        terms.append(
            {
                "In": f"{expr.key} in ({values})",
                "NotIn": f"{expr.key} notin ({values})",
                "Exists": expr.key,
                "DoesNotExist": f"!{expr.key}",
            }[expr.operator]
        )
    return ",".join(terms)


def _all_ready(workload: Any) -> bool:
    """True if the controller has seen the current spec and every replica is ready."""
    status, want = workload.status, workload.spec.replicas or 0
    return (
        (getattr(status, "observed_generation", None) or 0) >= workload.metadata.generation
        and (getattr(status, "replicas", None) or 0) == want
        and (getattr(status, "ready_replicas", None) or 0) == want
    )


class WorkloadEngine:
    """Runs workload faults and restores them. Pod observation reuses the native engine."""

    name = "kubernetes"

    def __init__(
        self,
        core_v1: Any,
        apps_v1: Any,
        autoscaling_v2: Any,
        *,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._core = core_v1
        self._apps = _Apps(apps_v1, request_timeout)
        self._autoscaling = autoscaling_v2
        self._timeout = request_timeout
        self._sleep = sleep
        self._clock = clock
        self._pods = KubernetesEngine(
            core_v1, request_timeout=request_timeout, sleep=sleep, clock=clock
        )
        self._undoers: dict[str, Undo] = {
            "restore-replicas": replicas_undoer(apps_v1, request_timeout=request_timeout),
        }
        #: The undo of the change this engine made, or tried to make.
        self._action: UndoAction | None = None
        self._recorder: UndoRecorder | None = None

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self._recorder = recorder

    @classmethod
    def from_kubeconfig(cls, context: str | None = None) -> WorkloadEngine:
        from kubernetes import client

        from tremor.kube import load_config

        load_config(context)
        return cls(client.CoreV1Api(), client.AppsV1Api(), client.AutoscalingV2Api())

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        return self._pods.snapshot(experiment)

    # --- checks before the change ---------------------------------------------------

    def _settled_target(self, experiment: Experiment, target: Workload) -> Any:
        """The workload, if it is healthy and its pods are inside the blast radius."""
        br = experiment.blast_radius
        found = self._apps.read(target.kind, br.namespace, target.name)
        if found is None:
            raise EngineError(f"{target.ref} not found in namespace {br.namespace!r}")
        if not _all_ready(found):
            raise EngineError(
                f"{target.ref} is not settled: every replica must be ready, with no change in "
                "progress, before the fault"
            )
        inside = set(self._running(br.namespace, br.label_selector))
        outside = [p for p in self._running(br.namespace, _selector(found)) if p not in inside]
        if outside:
            raise EngineError(
                f"{target.ref} has pods outside the blast radius {br.label_selector!r}: "
                f"{', '.join(outside)}"
            )
        return found

    def _running(self, namespace: str, selector: str) -> list[str]:
        try:
            resp = self._core.list_namespaced_pod(
                namespace, label_selector=selector, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise EngineError(f"listing pods in {namespace!r} failed: {_describe(exc)}") from exc
        return sorted(p.metadata.name for p in resp.items if _is_eligible(p))

    def _refuse_autoscaled(self, namespace: str, target: Workload) -> None:
        try:
            resp = self._autoscaling.list_namespaced_horizontal_pod_autoscaler(
                namespace, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise EngineError(
                f"listing HorizontalPodAutoscalers in {namespace!r} failed: {_describe(exc)}"
            ) from exc
        for hpa in resp.items:
            ref = hpa.spec.scale_target_ref
            if (ref.kind, ref.name) == (target.kind, target.name):
                raise EngineError(
                    f"HorizontalPodAutoscaler {hpa.metadata.name!r} sets the replicas of "
                    f"{target.ref} and would undo a scale-down"
                )

    # --- injection --------------------------------------------------------------------

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        fault = experiment.fault
        if not isinstance(fault, ScaleDownFault):
            raise EngineError(f"the workload engine cannot run fault {fault.type!r}")
        found = self._settled_target(experiment, fault.workload)
        started = datetime.now(timezone.utc)
        details = self._scale_down(experiment, fault, found, dry_run=dry_run)
        return Injection(
            engine=self.name,
            fault_type=fault.type,
            targets=[fault.workload.ref],
            started_at=started,
            dry_run=dry_run,
            details=details,
        )

    def _scale_down(
        self, experiment: Experiment, fault: ScaleDownFault, found: Any, *, dry_run: bool
    ) -> dict[str, Any]:
        br, target = experiment.blast_radius, fault.workload
        now = found.spec.replicas or 0
        losing = now - fault.replicas
        if losing < 1:
            raise EngineError(
                f"{target.ref} has {now} replicas and would not lose any at {fault.replicas}"
            )
        if losing > br.max_pods:
            raise EngineError(
                f"scaling {target.ref} from {now} to {fault.replicas} removes {losing} pods, "
                f"but blastRadius.maxPods is {br.max_pods}"
            )
        retention = getattr(found.spec, "persistent_volume_claim_retention_policy", None)
        if getattr(retention, "when_scaled", None) == "Delete":
            raise EngineError(
                f"{target.ref} deletes its volume claims when scaled down "
                "(persistentVolumeClaimRetentionPolicy.whenScaled), so its data would be lost"
            )
        self._refuse_autoscaled(br.namespace, target)
        if not dry_run:
            self._change(
                UndoAction(
                    kind="restore-replicas",
                    label=f"scale {target.ref} back to {now} replicas",
                    manual=f"kubectl -n {br.namespace} scale {target.ref} --replicas={now}",
                    params={
                        "namespace": br.namespace,
                        "kind": target.kind,
                        "name": target.name,
                        "uid": found.metadata.uid,
                        "replicas": str(now),
                        "replicasDuring": str(fault.replicas),
                    },
                ),
                {"spec": {"replicas": fault.replicas}},
                found,
                scale=True,
            )
        return {"replicasBefore": now, "replicasDuring": fault.replicas}

    def _change(
        self, action: UndoAction, body: dict[str, Any], found: Any, *, scale: bool = False
    ) -> None:
        """Record the undo, then make the change if the workload is still as it was checked."""
        record_undo(self._recorder, action)
        self._action = action
        p = action.params
        body = {"metadata": {"resourceVersion": found.metadata.resource_version}, **body}
        if not self._apps.patch(p["kind"], p["namespace"], p["name"], body, scale=scale):
            raise EngineError(
                f"{p['kind'].lower()}/{p['name']} changed while it was being checked; "
                "nothing was done to it"
            )

    # --- halt and restore ---------------------------------------------------------------

    def _undo(self, action: UndoAction) -> str:
        _, detail = self._undoers[action.kind](action)
        return detail

    def halt(self, injection: Injection) -> str:
        if self._action is None:
            return "nothing was changed"
        return self._undo(self._action)

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        action = self._action
        if action is None:
            return self._pods.restore(experiment, before)
        want = max(len(before.ready), 1) if before is not None else 1
        timeout = experiment.restore.timeout_seconds
        start = self._clock()
        undone: str | None = None
        ready = 0
        while True:
            error = ""
            try:
                if undone is None:
                    undone = self._undo(action)
                ready = len(self.snapshot(experiment).ready)
            except EngineError as exc:
                error = str(exc)
            waited = self._clock() - start
            progress = f"{ready}/{want} pods ready after {waited:.1f}s"
            if not error and ready >= want:
                return RestoreResult(ok=True, detail=f"{undone}; {progress}", waited_seconds=waited)
            if waited >= timeout:
                detail = f"{undone or 'not undone'}; {progress} (timeout {timeout}s)"
                return RestoreResult(
                    ok=False,
                    detail=f"{detail}; last error: {error}" if error else detail,
                    waited_seconds=waited,
                    manual_actions=[] if undone else [action.manual],
                )
            self._sleep(min(RESTORE_POLL_SECONDS, timeout - waited))


# --- undo, by the run itself or later from the fault ledger ------------------------------


def _undo_when_current(
    apps: _Apps,
    action: UndoAction,
    decide: Callable[[Any], tuple[str, str] | dict[str, Any]],
    done: str,
    *,
    scale: bool = False,
) -> tuple[str, str]:
    """Read the object, let ``decide`` return either an outcome or the spec to write, and
    write that only if nothing changed in between."""
    p = action.params
    what = f"{p['kind'].lower()}/{p['name']}"
    for _ in range(CONFLICT_TRIES):
        found = apps.read(p["kind"], p["namespace"], p["name"], scale=scale)
        if found is None:
            return "left-alone", f"{what} no longer exists"
        if found.metadata.uid != p["uid"]:
            return "left-alone", f"{what} was deleted and created again since the fault"
        decision = decide(found)
        if isinstance(decision, tuple):
            return decision
        body = {
            "metadata": {"resourceVersion": found.metadata.resource_version},
            "spec": decision,
        }
        if apps.patch(p["kind"], p["namespace"], p["name"], body, scale=scale):
            return "undone", done
    raise EngineError(f"{what} kept changing while its fault was being undone")


def replicas_undoer(apps_v1: Any, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT) -> Undo:
    """Undo a scale-down, unless someone else has set the replica count since."""
    apps = _Apps(apps_v1, request_timeout)

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        what = f"{p['kind'].lower()}/{p['name']}"
        before, during = int(p["replicas"]), int(p["replicasDuring"])

        def decide(scale: Any) -> tuple[str, str] | dict[str, Any]:
            now = scale.spec.replicas or 0
            if now == before:
                return "already-undone", f"{what} is set to {before} replicas"
            if now != during:
                return (
                    "left-alone",
                    f"{what} is set to {now} replicas, not the {during} this run set, so it "
                    "was left as it is",
                )
            return {"replicas": before}

        return _undo_when_current(
            apps, action, decide, f"scaled {what} back to {before} replicas", scale=True
        )

    return undo
