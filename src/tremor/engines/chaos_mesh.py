"""Engine that triggers faults through Chaos Mesh.

Tremor creates a ``PodChaos`` object (``chaos-mesh.org/v1alpha1``), waits until
the Chaos Mesh controller reports it injected, and deletes it on halt or
restore. Snapshots, dry-run target selection and the restore wait stay on the
Kubernetes API through :class:`KubernetesEngine`, so evidence and recovery are
judged the same way whichever engine injected the fault.

Chaos Mesh itself must already be installed in the cluster; Tremor does not
install it. Only ``pod-delete`` experiments are supported today, mapped to
``PodChaos`` with ``action: pod-kill``.
"""

from __future__ import annotations

import random
import re
import secrets
import time
from collections.abc import Callable
from typing import Any

from tremor.engines.base import (
    EngineError,
    Injection,
    RestoreResult,
    StopCheck,
    TargetSnapshot,
    UndoAction,
    UndoRecorder,
    record_undo,
)
from tremor.engines.kubernetes import DEFAULT_REQUEST_TIMEOUT, KubernetesEngine
from tremor.schema import Experiment, PodDeleteFault

GROUP = "chaos-mesh.org"
VERSION = "v1alpha1"
PLURAL = "podchaos"

#: Seconds to wait for the controller to report the fault injected.
DEFAULT_READY_TIMEOUT = 30.0
_POLL_SECONDS = 1.0

_EQUALITY = re.compile(r"^\s*([A-Za-z0-9][-A-Za-z0-9_./]*)\s*==?\s*([-A-Za-z0-9_.]*)\s*$")


def parse_equality_selector(selector: str) -> dict[str, str]:
    """Turn ``app=demo,tier=web`` into a Chaos Mesh ``labelSelectors`` map.

    Chaos Mesh's map form only expresses equality, so set-based selectors
    (``in``, ``notin``, ``!=``, bare keys) are refused rather than approximated.
    """
    labels: dict[str, str] = {}
    for part in selector.split(","):
        match = _EQUALITY.match(part)
        if match is None:
            raise EngineError(
                f"label selector term {part.strip()!r} is not supported by the Chaos Mesh "
                "engine; use equality terms such as app=demo,tier=web"
            )
        labels[match.group(1)] = match.group(2)
    return labels


def _is_not_found(exc: Exception) -> bool:
    return getattr(exc, "status", None) == 404


def _pod_name(record_id: str) -> str:
    return record_id.rsplit("/", 1)[-1]


#: Label on Chaos Mesh objects naming the Tremor run that created them.
RUN_ID_LABEL = "tremor.dev/run-id"


def _delete_action(namespace: str, name: str) -> UndoAction:
    return UndoAction(
        kind="delete-chaos-object",
        label=f"delete PodChaos {namespace}/{name}",
        manual=f"kubectl -n {namespace} delete podchaos.chaos-mesh.org {name}",
        params={
            "group": GROUP,
            "version": VERSION,
            "plural": PLURAL,
            "kind": "PodChaos",
            "namespace": namespace,
            "name": name,
        },
    )


def chaos_object_undoer(
    custom_objects: Any, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT
) -> Callable[[UndoAction], tuple[str, str]]:
    """Undo a ``delete-chaos-object`` step: delete the object if it is still there."""

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        what = f"{p['kind']} {p['namespace']}/{p['name']}"
        try:
            custom_objects.delete_namespaced_custom_object(
                p["group"],
                p["version"],
                p["namespace"],
                p["plural"],
                p["name"],
                _request_timeout=request_timeout,
            )
        except Exception as exc:
            if _is_not_found(exc):
                return "already-undone", f"{what} is already gone"
            raise EngineError(f"deleting {what} failed: {exc}") from exc
        return "undone", f"deleted {what}; Chaos Mesh recovers the fault as it removes it"

    return undo


class ChaosMeshEngine:
    name = "chaos-mesh"

    def __init__(
        self,
        core_v1: Any,
        custom_objects: Any,
        rng: random.Random | None = None,
        *,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._custom = custom_objects
        self._timeout = request_timeout
        self._ready_timeout = ready_timeout
        self._sleep = sleep
        self._clock = clock
        self._native = KubernetesEngine(
            core_v1, rng, request_timeout=request_timeout, sleep=sleep, clock=clock
        )
        self._active: set[tuple[str, str]] = set()
        self._recorder: UndoRecorder | None = None
        self._run_id: str | None = None
        self._stop_check: StopCheck | None = None

    def set_stop_check(self, check: StopCheck | None) -> None:
        self._stop_check = check

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self._recorder = recorder
        self._run_id = run_id

    @classmethod
    def from_kubeconfig(cls, context: str | None = None) -> ChaosMeshEngine:
        from kubernetes import client

        from tremor.kube import load_config

        load_config(context)
        return cls(core_v1=client.CoreV1Api(), custom_objects=client.CustomObjectsApi())

    # --- observation stays native -------------------------------------------------

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        return self._native.snapshot(experiment)

    # --- injection ----------------------------------------------------------------

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        if not isinstance(experiment.fault, PodDeleteFault):
            raise EngineError(
                f"the {self.name} engine supports only pod-delete, not {experiment.fault.type!r}"
            )
        br = experiment.blast_radius
        labels = parse_equality_selector(br.label_selector)
        plan = self._native.inject(experiment, dry_run=True)
        if dry_run:
            return plan.model_copy(update={"engine": self.name})

        before = self._native.snapshot(experiment)
        obj_name = self._object_name(experiment)
        body = self._body(experiment, obj_name, labels)
        if self._run_id is not None:
            body["metadata"]["labels"][RUN_ID_LABEL] = self._run_id
        started = plan.started_at
        record_undo(self._recorder, _delete_action(br.namespace, obj_name))
        try:
            self._custom.create_namespaced_custom_object(
                GROUP, VERSION, br.namespace, PLURAL, body, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise EngineError(
                f"creating PodChaos {obj_name!r} failed (is Chaos Mesh installed?): {exc}"
            ) from exc
        self._active.add((br.namespace, obj_name))

        try:
            obj = self._wait_injected(br.namespace, obj_name)
        except EngineError:
            self._delete(br.namespace, obj_name)
            raise

        targets, source = self._targets(obj, experiment, before)
        return Injection(
            engine=self.name,
            fault_type=experiment.fault.type,
            targets=targets,
            started_at=started,
            dry_run=False,
            details={
                "chaosObject": obj_name,
                "namespace": br.namespace,
                "mode": "fixed",
                "value": body["spec"]["value"],
                "targetsSource": source,
            },
        )

    @staticmethod
    def _object_name(experiment: Experiment) -> str:
        return f"tremor-{experiment.metadata.name[:40]}-{secrets.token_hex(3)}"

    @staticmethod
    def _body(experiment: Experiment, name: str, labels: dict[str, str]) -> dict[str, Any]:
        br = experiment.blast_radius
        spec: dict[str, Any] = {
            "action": "pod-kill",
            "mode": "fixed",
            "value": str(br.max_pods),
            "selector": {"namespaces": [br.namespace], "labelSelectors": labels},
        }
        fault = experiment.fault
        if isinstance(fault, PodDeleteFault) and fault.grace_period_seconds is not None:
            spec["gracePeriod"] = fault.grace_period_seconds
        return {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "PodChaos",
            "metadata": {
                "name": name,
                "namespace": br.namespace,
                "labels": {
                    "app.kubernetes.io/managed-by": "tremor",
                    "tremor.dev/experiment": experiment.metadata.name,
                },
            },
            "spec": spec,
        }

    def _wait_injected(self, namespace: str, name: str) -> dict[str, Any]:
        start = self._clock()
        while True:
            if self._stop_check is not None:
                self._stop_check()
            try:
                obj: dict[str, Any] = self._custom.get_namespaced_custom_object(
                    GROUP, VERSION, namespace, PLURAL, name, _request_timeout=self._timeout
                )
            except Exception as exc:
                if not _is_not_found(exc):
                    raise EngineError(f"reading PodChaos {name!r} failed: {exc}") from exc
                obj = {}
            conditions = (obj.get("status") or {}).get("conditions") or []
            if any(
                c.get("type") == "AllInjected" and c.get("status") == "True" for c in conditions
            ):
                return obj
            waited = self._clock() - start
            if waited >= self._ready_timeout:
                raise EngineError(
                    f"PodChaos {name!r} not injected after {waited:.0f}s; "
                    "check the Chaos Mesh controller logs"
                )
            self._sleep(min(_POLL_SECONDS, self._ready_timeout - waited))

    def _targets(
        self, obj: dict[str, Any], experiment: Experiment, before: TargetSnapshot
    ) -> tuple[list[str], str]:
        records = ((obj.get("status") or {}).get("experiment") or {}).get("containerRecords") or []
        names = sorted({_pod_name(str(r["id"])) for r in records if r.get("id")})
        if names:
            return names, "controller"
        after = self._native.snapshot(experiment)
        return sorted(set(before.ready) - set(after.ready)), "pod-diff"

    # --- cleanup ------------------------------------------------------------------

    def _delete(self, namespace: str, name: str) -> bool:
        """Ask for deletion. True if the object existed, False if it was already gone.

        Chaos Mesh removes a PodChaos asynchronously (it holds a finalizer while
        it recovers the fault), so a successful call does not mean the object is
        gone. It stays in ``_active`` until :meth:`_wait_gone` confirms that.
        """
        try:
            self._custom.delete_namespaced_custom_object(
                GROUP, VERSION, namespace, PLURAL, name, _request_timeout=self._timeout
            )
        except Exception as exc:
            if _is_not_found(exc):
                self._active.discard((namespace, name))
                return False
            raise EngineError(f"deleting PodChaos {name!r} failed: {exc}") from exc
        return True

    def _wait_gone(self, namespace: str, name: str) -> bool:
        """Poll until the object is gone. False if it is still there after the timeout."""
        start = self._clock()
        while True:
            try:
                self._custom.get_namespaced_custom_object(
                    GROUP, VERSION, namespace, PLURAL, name, _request_timeout=self._timeout
                )
            except Exception as exc:
                if _is_not_found(exc):
                    self._active.discard((namespace, name))
                    return True
                raise EngineError(f"reading PodChaos {name!r} failed: {exc}") from exc
            waited = self._clock() - start
            if waited >= self._ready_timeout:
                return False
            self._sleep(min(_POLL_SECONDS, self._ready_timeout - waited))

    def halt(self, injection: Injection) -> str:
        name = injection.details.get("chaosObject")
        namespace = injection.details.get("namespace")
        if not name or not namespace:
            return "no Chaos Mesh object to delete"
        if self._delete(str(namespace), str(name)):
            return f"deleted PodChaos {name}; the controller replaces killed pods"
        return f"PodChaos {name} already deleted"

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        problems: list[str] = []
        for namespace, name in sorted(self._active):
            try:
                self._delete(namespace, name)
                if not self._wait_gone(namespace, name):
                    problems.append(
                        f"PodChaos {name!r} still present after {self._ready_timeout:.0f}s"
                    )
            except EngineError as exc:
                problems.append(str(exc))
        result = self._native.restore(experiment, before)
        if not problems:
            return result
        return RestoreResult(
            ok=False,
            detail=f"{result.detail}; cleanup incomplete: {'; '.join(problems)}",
            waited_seconds=result.waited_seconds,
        )
