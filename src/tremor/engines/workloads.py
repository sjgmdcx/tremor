"""Workload faults: scale a Deployment or StatefulSet down, or restart its rollout.

These need no privileged pod, no daemon and no right to change nodes: only
namespaced rights on the workload itself.

Before the change, and on a dry run, :class:`WorkloadEngine` refuses the run if:

- the workload does not exist, or is not settled with every replica ready;
- any of its pods is outside the blast radius's label selector;
- it would lose more pods than ``blastRadius.maxPods``;
- it would take down more pods than a PodDisruptionBudget allows;
- for a scale-down, a HorizontalPodAutoscaler targets it and would undo the fault, or it
  is a StatefulSet that deletes its volume claims when scaled down;
- for a restart, its settings mean the restart would not reach every pod.

The undo is recorded in the fault ledger before the change. It reads the workload
first and acts only if it still looks as this run left it, so a change someone made
since is never overwritten. Restore and ``tremor recover`` run the same undo.

A restart that finishes needs no undo: the pods are new and the workload is whole. One
that does not finish is rolled back to the previous pod template, which keeps the old
pods that are still running. A run whose restart had to be rolled back at the end of
restore is reported as not restored, because the workload could not complete a rollout.

Kubernetes checks PodDisruptionBudgets for evictions only, so nothing in the cluster would
stop either fault from breaking one. Tremor refuses the run instead, unless the blast radius
says to ignore them. A restart is judged by the most pods its update strategy takes down.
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
    describe_error,
    record_undo,
)
from tremor.engines.kubernetes import (
    DEFAULT_REQUEST_TIMEOUT,
    RESTORE_POLL_SECONDS,
    KubernetesEngine,
)
from tremor.schema import Experiment, RolloutRestartFault, ScaleDownFault, Workload
from tremor.targeting import Selection, selector_terms

#: The annotation ``kubectl rollout restart`` sets on the pod template.
RESTART_ANNOTATION = "kubectl.kubernetes.io/restartedAt"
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
                f"reading {kind.lower()}/{name} in {namespace!r} failed: {describe_error(exc)}"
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
                f"changing {kind.lower()}/{name} in {namespace!r} failed: {describe_error(exc)}"
            ) from exc
        return True


def _of(value: int | str, replicas: int, *, up: bool) -> int:
    """A number of pods, or a percentage of ``replicas`` rounded ``up`` or down."""
    if isinstance(value, int):
        return value
    share = replicas * int(value.rstrip("%"))
    return -(-share // 100) if up else share // 100


def _down_during_restart(kind: str, spec: Any, replicas: int) -> int:
    """The most replicas the update strategy lets a restart take down at once.

    The defaults and the rounding are Kubernetes' own.
    """
    if kind == "StatefulSet":
        rolling = getattr(getattr(spec, "update_strategy", None), "rolling_update", None)
        most = getattr(rolling, "max_unavailable", None)
        return min(replicas, max(1, _of(1 if most is None else most, replicas, up=True)))
    strategy = getattr(spec, "strategy", None)
    if getattr(strategy, "type", None) == "Recreate":
        return replicas
    rolling = getattr(strategy, "rolling_update", None)
    down, extra = (
        "25%" if value is None else value
        for value in (
            getattr(rolling, "max_unavailable", None),
            getattr(rolling, "max_surge", None),
        )
    )
    most_down = _of(down, replicas, up=False)
    if most_down == 0 and _of(extra, replicas, up=True) == 0:
        return 1  # otherwise the rollout could never move
    return min(replicas, most_down)


def _all_ready(workload: Any) -> bool:
    """True if the controller has seen the current spec and every replica is ready."""
    status, want = workload.status, workload.spec.replicas or 0
    return (
        (getattr(status, "observed_generation", None) or 0) >= workload.metadata.generation
        and (getattr(status, "replicas", None) or 0) == want
        and (getattr(status, "ready_replicas", None) or 0) == want
    )


def _rollout_done(workload: Any) -> bool:
    """True if every replica runs the current pod template and is ready."""
    status, want = workload.status, workload.spec.replicas or 0
    if not _all_ready(workload) or (getattr(status, "updated_replicas", None) or 0) != want:
        return False
    # Set on StatefulSets only. They differ until the last pod is updated.
    return bool(
        getattr(status, "current_revision", None) == getattr(status, "update_revision", None)
    )


def _restarted_at(workload: Any) -> str | None:
    metadata = workload.spec.template.metadata
    found = (getattr(metadata, "annotations", None) or {}).get(RESTART_ANNOTATION)
    return None if found is None else str(found)


def _restart_spec(stamp: str | None) -> dict[str, Any]:
    return {"template": {"metadata": {"annotations": {RESTART_ANNOTATION: stamp}}}}


class WorkloadEngine:
    """Runs workload faults and restores them. Pod observation reuses the native engine."""

    name = "kubernetes"

    def __init__(
        self,
        core_v1: Any,
        apps_v1: Any,
        autoscaling_v2: Any,
        policy_v1: Any,
        *,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._apps = _Apps(apps_v1, request_timeout)
        self._autoscaling = autoscaling_v2
        self._timeout = request_timeout
        self._sleep = sleep
        self._clock = clock
        self._pods = KubernetesEngine(
            core_v1,
            apps_v1=apps_v1,
            policy_v1=policy_v1,
            request_timeout=request_timeout,
            sleep=sleep,
            clock=clock,
        )
        self._undoers: dict[str, Undo] = {
            "restore-replicas": replicas_undoer(apps_v1, request_timeout=request_timeout),
            "undo-restart": restart_undoer(apps_v1, request_timeout=request_timeout),
        }
        #: The undo of the change this engine made, or tried to make.
        self._action: UndoAction | None = None
        #: False while a restart is left to finish by itself.
        self._undo_wanted = True
        self._recorder: UndoRecorder | None = None

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self._recorder = recorder

    @classmethod
    def from_kubeconfig(cls, context: str | None = None) -> WorkloadEngine:
        from kubernetes import client

        from tremor.kube import load_config

        load_config(context)
        return cls(
            client.CoreV1Api(), client.AppsV1Api(), client.AutoscalingV2Api(), client.PolicyV1Api()
        )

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
        inside = {
            p.metadata.name
            for p in self._pods.running_pods(br.namespace, str(self._pods.selection(experiment)))
        }
        pods = self._own_pods(br.namespace, found)
        outside = [p.metadata.name for p in pods if p.metadata.name not in inside]
        if outside:
            raise EngineError(
                f"{target.ref} has pods outside the blast radius (pods {br.pods_text()}): "
                f"{', '.join(outside)}"
            )
        return found

    def _own_pods(self, namespace: str, workload: Any) -> list[Any]:
        selector = Selection(None, selector_terms(workload.spec.selector))
        return self._pods.running_pods(namespace, str(selector))

    def _within_budgets(self, experiment: Experiment, found: Any, down: int) -> dict[str, Any]:
        """For the injection record. Refuses to take ``down`` pods if a budget forbids it."""
        br = experiment.blast_radius
        allowed = self._pods.check_budgets(br, self._own_pods(br.namespace, found), down)
        return {"disruptionsAllowed": allowed} if allowed else {}

    def _refuse_autoscaled(self, namespace: str, target: Workload) -> None:
        try:
            resp = self._autoscaling.list_namespaced_horizontal_pod_autoscaler(
                namespace, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise EngineError(
                f"listing HorizontalPodAutoscalers in {namespace!r} failed: {describe_error(exc)}"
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
        if not isinstance(fault, ScaleDownFault | RolloutRestartFault):
            raise EngineError(f"the workload engine cannot run fault {fault.type!r}")
        found = self._settled_target(experiment, fault.workload)
        started = datetime.now(timezone.utc)
        if isinstance(fault, ScaleDownFault):
            details = self._scale_down(experiment, fault, found, dry_run=dry_run)
        else:
            details = self._restart(experiment, fault, found, started, dry_run=dry_run)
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
        budgets = self._within_budgets(experiment, found, losing)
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
        return {"replicasBefore": now, "replicasDuring": fault.replicas, **budgets}

    def _restart(
        self,
        experiment: Experiment,
        fault: RolloutRestartFault,
        found: Any,
        started: datetime,
        *,
        dry_run: bool,
    ) -> dict[str, Any]:
        br, target = experiment.blast_radius, fault.workload
        replicas = found.spec.replicas or 0
        if replicas < 1:
            raise EngineError(f"{target.ref} has no replicas to restart")
        if replicas > br.max_pods:
            raise EngineError(
                f"restarting {target.ref} replaces all {replicas} of its pods, but "
                f"blastRadius.maxPods is {br.max_pods}"
            )
        if getattr(found.spec, "paused", None):
            raise EngineError(f"{target.ref} is paused, so a restart would not start")
        strategy = getattr(found.spec, "update_strategy", None)
        if getattr(strategy, "type", None) == "OnDelete":
            raise EngineError(
                f"{target.ref} uses the OnDelete update strategy, so a restart would replace no pod"
            )
        if getattr(getattr(strategy, "rolling_update", None), "partition", None):
            raise EngineError(
                f"{target.ref} has an update partition, so a restart would not reach every pod"
            )
        stamp = started.strftime("%Y-%m-%dT%H:%M:%SZ")
        params = {
            "namespace": br.namespace,
            "kind": target.kind,
            "name": target.name,
            "uid": found.metadata.uid,
            "restartedAt": stamp,
        }
        previous = _restarted_at(found)
        if previous == stamp:
            raise EngineError(f"{target.ref} was restarted within the last second")
        if previous is not None:
            params["previous"] = previous
        budgets = self._within_budgets(
            experiment, found, _down_during_restart(target.kind, found.spec, replicas)
        )
        if not dry_run:
            self._change(
                UndoAction(
                    kind="undo-restart",
                    label=f"roll {target.ref} back if its restart has not finished",
                    manual=f"kubectl -n {br.namespace} rollout undo {target.ref}",
                    params=params,
                ),
                {"spec": _restart_spec(stamp)},
                found,
            )
            self._undo_wanted = False
        return {"replicas": replicas, "restartedAt": stamp, **budgets}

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
        self._undo_wanted = True
        return self._undo(self._action)

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        action = self._action
        if action is None:
            return self._pods.restore(experiment, before)
        want = max(len(before.ready), 1) if before is not None else 1
        timeout = experiment.restore.timeout_seconds
        start = self._clock()
        note = "" if self._undo_wanted else "restart finished"
        undone = not self._undo_wanted
        ready, settled = 0, False
        while True:
            error = ""
            try:
                if not undone:
                    note, undone = self._undo(action), True
                settled = self._settled(action)
                ready = len(self.snapshot(experiment).ready)
            except EngineError as exc:
                error = str(exc)
            waited = self._clock() - start
            progress = f"{ready}/{want} pods ready after {waited:.1f}s"
            if not error and settled and ready >= want:
                return RestoreResult(ok=True, detail=f"{note}; {progress}", waited_seconds=waited)
            if waited >= timeout:
                break
            self._sleep(min(RESTORE_POLL_SECONDS, timeout - waited))

        manual: list[str] = [] if undone else [action.manual]
        if not self._undo_wanted:
            note = "the restart did not finish"
            try:
                note += f"; {self._undo(action)}"
            except EngineError as exc:
                note += f" and could not be rolled back: {exc}"
                manual = [action.manual]
        if action.kind == "undo-restart" and action.params["kind"] == "StatefulSet":
            manual.append(
                f"delete any pod of statefulset/{action.params['name']} in namespace "
                f"{action.params['namespace']} that is not Ready: a StatefulSet can wait for a "
                "broken pod for ever, even after its template is put back"
            )
        detail = f"{note or 'not undone'}; {progress} (timeout {timeout}s)"
        return RestoreResult(
            ok=False,
            detail=f"{detail}; last error: {error}" if error else detail,
            waited_seconds=waited,
            manual_actions=manual,
        )

    def _settled(self, action: UndoAction) -> bool:
        """For a restart, whether the rollout in progress is complete. The ready pods alone
        cannot tell: old pods stay ready until they are replaced."""
        if action.kind != "undo-restart":
            return True
        p = action.params
        found = self._apps.read(p["kind"], p["namespace"], p["name"])
        return found is not None and _rollout_done(found)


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


def restart_undoer(apps_v1: Any, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT) -> Undo:
    """Roll an unfinished restart back to the previous pod template. A finished one stays."""
    apps = _Apps(apps_v1, request_timeout)

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        what = f"{p['kind'].lower()}/{p['name']}"

        def decide(workload: Any) -> tuple[str, str] | dict[str, Any]:
            stamp = _restarted_at(workload)
            if stamp == p.get("previous"):
                return "already-undone", f"{what} has its previous pod template"
            if stamp != p["restartedAt"]:
                return "left-alone", f"{what} was restarted again since, by someone else"
            if _rollout_done(workload):
                return "already-undone", f"the restart of {what} finished"
            return _restart_spec(p.get("previous"))

        return _undo_when_current(
            apps, action, decide, f"put back the previous pod template of {what}"
        )

    return undo
