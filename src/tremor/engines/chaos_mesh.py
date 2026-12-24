"""Engine that triggers faults through Chaos Mesh.

Tremor creates a Chaos Mesh object (``chaos-mesh.org/v1alpha1``), waits until
the Chaos Mesh controller reports it injected, and deletes it on halt or
restore. Snapshots, dry-run target selection and the restore wait stay on the
Kubernetes API through :class:`KubernetesEngine`, so evidence and recovery are
judged the same way whichever engine injected the fault.

Chaos Mesh itself must already be installed in the cluster; Tremor does not
install it. ``pod-delete`` and ``container-kill`` map to ``PodChaos``, ``pod-stress`` to
``StressChaos`` (see :mod:`tremor.engines.chaos_mesh_pods`), and the network faults to
``NetworkChaos`` (see :mod:`tremor.engines.chaos_mesh_network`).
"""

from __future__ import annotations

import random
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from tremor.engines.api_server import api_server_targets, check_not_undo_pods, check_webhooks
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
from tremor.engines.chaos_mesh_network import network_spec
from tremor.engines.chaos_mesh_pods import choose_container, restart_counts, stressors
from tremor.engines.kubernetes import (
    DEFAULT_REQUEST_TIMEOUT,
    KubernetesEngine,
    kill_record,
    pods_to_hit,
)
from tremor.schema import (
    ContainerKillFault,
    Experiment,
    NetworkFault,
    NetworkPeer,
    PodDeleteFault,
    PodStressFault,
)
from tremor.targeting import Selection, exclusion_terms

GROUP = "chaos-mesh.org"
VERSION = "v1alpha1"


@dataclass(frozen=True, order=True)
class ChaosKind:
    """One of Chaos Mesh's custom resources."""

    kind: str
    plural: str


POD_CHAOS = ChaosKind("PodChaos", "podchaos")
NETWORK_CHAOS = ChaosKind("NetworkChaos", "networkchaos")
STRESS_CHAOS = ChaosKind("StressChaos", "stresschaos")
_KINDS = {chaos.kind: chaos for chaos in (POD_CHAOS, NETWORK_CHAOS, STRESS_CHAOS)}

#: Seconds to wait for the controller to report the fault injected.
DEFAULT_READY_TIMEOUT = 30.0
_POLL_SECONDS = 1.0
#: How long after the run should be over Chaos Mesh ends a lasting fault by itself, in
#: case Tremor died. Slow probes can stretch a run, so this errs on the long side.
_BACKSTOP_SECONDS = 120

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


def _fault_kind(experiment: Experiment) -> ChaosKind | None:
    if isinstance(experiment.fault, PodDeleteFault | ContainerKillFault):
        return POD_CHAOS
    if isinstance(experiment.fault, PodStressFault):
        return STRESS_CHAOS
    if isinstance(experiment.fault, NetworkFault):
        return NETWORK_CHAOS
    return None


def check_supported(experiment: Experiment) -> ChaosKind:
    """The Chaos Mesh resource for this experiment. Needs no cluster.

    Raises :class:`EngineError` if the engine cannot run it exactly as written.
    """
    kind = _fault_kind(experiment)
    if kind is None:
        raise EngineError(
            f"the {ChaosMeshEngine.name} engine supports only pod-delete, container-kill, "
            f"pod-stress and network faults, not {experiment.fault.type!r}"
        )
    if experiment.blast_radius.label_selector is not None:
        parse_equality_selector(experiment.blast_radius.label_selector)
    peer = _peer(experiment)
    if peer is not None and peer.label_selector is not None:
        parse_equality_selector(peer.label_selector)
    return kind


def _peer(experiment: Experiment) -> NetworkPeer | None:
    return experiment.fault.peer if isinstance(experiment.fault, NetworkFault) else None


def _pods(namespace: str, selection: Selection, count: int) -> dict[str, Any]:
    """The part of a Chaos Mesh spec that picks ``count`` of the selected pods."""
    selector: dict[str, Any] = {"namespaces": [namespace]}
    if selection.written is not None:
        selector["labelSelectors"] = parse_equality_selector(selection.written)
    if selection.terms:
        selector["expressionSelectors"] = [term.as_expression() for term in selection.terms]
    return {"mode": "fixed", "value": str(count), "selector": selector}


def is_not_found(exc: Exception) -> bool:
    return getattr(exc, "status", None) == 404


def was_refused(exc: Exception) -> bool:
    """True if the API server answered no, so the object certainly does not exist."""
    status = getattr(exc, "status", None)
    return isinstance(status, int) and 400 <= status < 500


def _pod_name(record_id: str) -> str:
    """The pod in ``namespace/pod`` or ``namespace/pod/container``."""
    parts = record_id.split("/")
    return parts[1] if len(parts) > 1 else record_id


def _records(obj: dict[str, Any]) -> list[dict[str, Any]]:
    return ((obj.get("status") or {}).get("experiment") or {}).get("containerRecords") or []


def _last_failure(obj: dict[str, Any]) -> str | None:
    """What went wrong on a pod, in the controller's words."""
    for record in _records(obj):
        for event in reversed(record.get("events") or []):
            if event.get("type") == "Failed" and event.get("message"):
                return f"Chaos Mesh reports for {record.get('id')}: {event['message']}"
    return None


#: Label on Chaos Mesh objects naming the Tremor run that created them.
RUN_ID_LABEL = "tremor.dev/run-id"


def _delete_action(chaos: ChaosKind, namespace: str, name: str) -> UndoAction:
    return UndoAction(
        kind="delete-chaos-object",
        label=f"delete {chaos.kind} {namespace}/{name}",
        manual=f"kubectl -n {namespace} delete {chaos.plural}.{GROUP} {name}",
        params={
            "group": GROUP,
            "version": VERSION,
            "plural": chaos.plural,
            "kind": chaos.kind,
            "namespace": namespace,
            "name": name,
        },
    )


def chaos_object_undoer(
    custom_objects: Any, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT
) -> Callable[[UndoAction], tuple[str, str]]:
    """Undo a ``delete-chaos-object`` step: delete the object if it is still there.

    Any engine whose fault is one object of its own can use it, not only Chaos Mesh.
    """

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
            if is_not_found(exc):
                return "already-undone", f"{what} is already gone"
            raise EngineError(f"deleting {what} failed: {exc}") from exc
        if p["group"] == GROUP:
            return "undone", f"deleted {what}; Chaos Mesh recovers the fault as it removes it"
        return "undone", f"deleted {what}"

    return undo


class ChaosMeshEngine:
    name = "chaos-mesh"

    def __init__(
        self,
        core_v1: Any,
        custom_objects: Any,
        rng: random.Random | None = None,
        *,
        apps_v1: Any = None,
        policy_v1: Any = None,
        discovery_v1: Any = None,
        admission_v1: Any = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = core_v1
        self._custom = custom_objects
        self._discovery = discovery_v1
        self._admission = admission_v1
        self._timeout = request_timeout
        self._ready_timeout = ready_timeout
        self._sleep = sleep
        self._clock = clock
        self._native = KubernetesEngine(
            core_v1,
            rng,
            apps_v1=apps_v1,
            policy_v1=policy_v1,
            request_timeout=request_timeout,
            sleep=sleep,
            clock=clock,
        )
        self._active: set[tuple[ChaosKind, str, str]] = set()
        #: Restart count of the container in each pod where it was killed, before the kill.
        self._killed: dict[str, int] = {}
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
        return cls(
            core_v1=client.CoreV1Api(),
            custom_objects=client.CustomObjectsApi(),
            apps_v1=client.AppsV1Api(),
            policy_v1=client.PolicyV1Api(),
            discovery_v1=client.DiscoveryV1Api(),
            admission_v1=client.AdmissionregistrationV1Api(),
        )

    # --- observation stays native -------------------------------------------------

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        return self._native.snapshot(experiment)

    # --- injection ----------------------------------------------------------------

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        chaos = check_supported(experiment)
        br = experiment.blast_radius
        started = datetime.now(timezone.utc)
        eligible = self._native.eligible(experiment)
        planned = self._native.choose(experiment, eligible)
        peers = self._peers(experiment, eligible)
        container = choose_container(experiment.fault, eligible)
        details = self._native.targeting_details(experiment, eligible)
        if container is not None:
            details["container"] = container
        if isinstance(experiment.fault, PodDeleteFault):
            details["gracePeriodSeconds"] = experiment.fault.grace_period_seconds
        if peers:
            details["peers"] = peers
        addresses = self._addresses(experiment, eligible)
        peer = _peer(experiment)
        if peer is not None and peer.api_server:
            details["apiServer"] = addresses
        if dry_run:
            return Injection(
                engine=self.name,
                fault_type=experiment.fault.type,
                targets=planned,
                started_at=started,
                dry_run=True,
                details=details,
            )

        before = self._native.snapshot(experiment)
        restarts = restart_counts(eligible, container) if container is not None else {}
        obj_name = self._object_name(experiment)
        body = self._body(
            experiment,
            chaos,
            obj_name,
            targets=_pods(
                br.namespace,
                self._native.selection(experiment),
                pods_to_hit(br, len(eligible)),
            ),
            peers=_pods(br.namespace, self._peer_selection(experiment), len(peers))
            if peers
            else None,
            addresses=addresses,
            container=container,
        )
        if self._run_id is not None:
            body["metadata"]["labels"][RUN_ID_LABEL] = self._run_id
        key = (chaos, br.namespace, obj_name)
        record_undo(self._recorder, _delete_action(*key))
        # Before the call: if it times out or is interrupted, the object may exist anyway.
        self._active.add(key)
        try:
            self._custom.create_namespaced_custom_object(
                GROUP, VERSION, br.namespace, chaos.plural, body, _request_timeout=self._timeout
            )
        except Exception as exc:
            if was_refused(exc):
                self._active.discard(key)
            raise EngineError(
                f"creating {chaos.kind} {obj_name!r} failed (is Chaos Mesh installed?): {exc}"
            ) from exc

        try:
            obj = self._wait_injected(*key)
            targets, source = self._targets(obj, chaos, experiment, before)
        except EngineError:
            self._delete(*key)
            raise

        if isinstance(experiment.fault, ContainerKillFault):
            self._killed = {name: restarts.get(name, 0) for name in targets}
        if isinstance(experiment.fault, PodDeleteFault):
            known = {p.metadata.name: p for p in eligible}
            # Chaos Mesh deletes them itself, so the time is when it was seen to have done so.
            details["kills"] = [kill_record(known[name]) for name in targets if name in known]
        if peers:
            details["peers"] = self._recorded(obj, ".Target")
        return Injection(
            engine=self.name,
            fault_type=experiment.fault.type,
            targets=targets,
            started_at=started,
            dry_run=False,
            details={
                **details,
                "chaosObject": obj_name,
                "chaosKind": chaos.kind,
                "namespace": br.namespace,
                "mode": "fixed",
                "value": body["spec"]["value"],
                "targetsSource": source,
            },
        )

    @staticmethod
    def _peer_selection(experiment: Experiment) -> Selection:
        """The other end's selector. Excluded pods are spared there too."""
        peer = _peer(experiment)
        return Selection(
            peer.label_selector if peer is not None else None,
            exclusion_terms(experiment.blast_radius),
        )

    def _peers(self, experiment: Experiment, eligible: list[Any]) -> list[str]:
        """The pods at the other end of a network fault, checked against its limits."""
        if not isinstance(experiment.fault, NetworkFault):
            return []
        peer = experiment.fault.peer
        pods: list[Any] = []
        if peer is not None and peer.label_selector is not None:
            namespace = experiment.blast_radius.namespace
            pods = self._native.running_pods(namespace, str(self._peer_selection(experiment)))
            if not pods:
                raise EngineError(
                    f"no running pods match peer {peer.label_selector!r} in namespace {namespace!r}"
                )
            if len(pods) > peer.pod_limit:
                raise EngineError(
                    f"{len(pods)} pods match peer {peer.label_selector!r}, more than the "
                    f"{peer.pod_limit} allowed by peer.maxPods"
                )
        names = [p.metadata.name for p in pods]
        shared = sorted(set(names) & {p.metadata.name for p in eligible})
        if shared:
            raise EngineError(
                f"pod(s) {', '.join(shared)} match both the blast radius and the peer; "
                "the two selectors must not overlap"
            )
        # Chaos Mesh picks the targets, so every pod it could pick has to be safe.
        check_not_undo_pods([*eligible, *pods])
        for pod in [*eligible, *pods]:
            if pod.spec.host_network:
                raise EngineError(
                    f"pod {pod.metadata.name} uses the host network, so a network fault on it "
                    "would hit everything on its node"
                )
        return names

    def _addresses(self, experiment: Experiment, eligible: list[Any]) -> list[str]:
        """The addresses at the other end of a network fault, if it names any."""
        peer = _peer(experiment)
        if peer is None:
            return []
        if not peer.api_server:
            return list(peer.cidrs or [])
        namespace = experiment.blast_radius.namespace
        check_webhooks(self._api, self._admission, namespace, eligible, timeout=self._timeout)
        return api_server_targets(self._api, self._discovery, eligible, timeout=self._timeout)

    @staticmethod
    def _object_name(experiment: Experiment) -> str:
        return f"tremor-{experiment.metadata.name[:40]}-{secrets.token_hex(3)}"

    def _body(
        self,
        experiment: Experiment,
        chaos: ChaosKind,
        name: str,
        *,
        targets: dict[str, Any],
        peers: dict[str, Any] | None,
        addresses: list[str],
        container: str | None,
    ) -> dict[str, Any]:
        spec = dict(targets)
        fault = experiment.fault
        # For a fault that lasts, in case Tremor dies.
        backstop = experiment.duration_seconds + int(self._ready_timeout) + _BACKSTOP_SECONDS
        if container is not None:
            spec["containerNames"] = [container]
        if isinstance(fault, PodDeleteFault):
            spec["action"] = "pod-kill"
            if fault.grace_period_seconds is not None:
                spec["gracePeriod"] = fault.grace_period_seconds
        elif isinstance(fault, ContainerKillFault):
            spec["action"] = "container-kill"
        elif isinstance(fault, PodStressFault):
            spec["stressors"] = stressors(fault)
            spec["duration"] = f"{backstop}s"
        elif isinstance(fault, NetworkFault):
            spec.update(network_spec(fault))
            spec["duration"] = f"{backstop}s"
            if peers is not None:
                spec["target"] = peers
            elif addresses:
                spec["externalTargets"] = addresses
        return {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": chaos.kind,
            "metadata": {
                "name": name,
                "namespace": experiment.blast_radius.namespace,
                "labels": {
                    "app.kubernetes.io/managed-by": "tremor",
                    "tremor.dev/experiment": experiment.metadata.name,
                },
            },
            "spec": spec,
        }

    def _wait_injected(self, chaos: ChaosKind, namespace: str, name: str) -> dict[str, Any]:
        start = self._clock()
        while True:
            if self._stop_check is not None:
                self._stop_check()
            try:
                obj: dict[str, Any] = self._custom.get_namespaced_custom_object(
                    GROUP, VERSION, namespace, chaos.plural, name, _request_timeout=self._timeout
                )
            except Exception as exc:
                if not is_not_found(exc):
                    raise EngineError(f"reading {chaos.kind} {name!r} failed: {exc}") from exc
                obj = {}
            conditions = (obj.get("status") or {}).get("conditions") or []
            if any(
                c.get("type") == "AllInjected" and c.get("status") == "True" for c in conditions
            ):
                return obj
            waited = self._clock() - start
            if waited >= self._ready_timeout:
                raise EngineError(
                    f"{chaos.kind} {name!r} not injected after {waited:.0f}s; "
                    + (_last_failure(obj) or "check the Chaos Mesh controller logs")
                )
            self._sleep(min(_POLL_SECONDS, self._ready_timeout - waited))

    @staticmethod
    def _recorded(obj: dict[str, Any], selector_key: str) -> list[str]:
        """Pods the controller says it hit through one of the object's selectors."""
        return sorted(
            {
                _pod_name(str(r["id"]))
                for r in _records(obj)
                if r.get("id") and r.get("selectorKey", ".") == selector_key
            }
        )

    def _targets(
        self,
        obj: dict[str, Any],
        chaos: ChaosKind,
        experiment: Experiment,
        before: TargetSnapshot,
    ) -> tuple[list[str], str]:
        names = self._recorded(obj, ".")
        if names:
            return names, "controller"
        if not isinstance(experiment.fault, PodDeleteFault):
            raise EngineError(f"{chaos.kind} was injected but does not say which pods it hit")
        after = self._native.snapshot(experiment)
        return sorted(set(before.ready) - set(after.ready)), "pod-diff"

    # --- cleanup ------------------------------------------------------------------

    def _delete(self, chaos: ChaosKind, namespace: str, name: str) -> bool:
        """Ask for deletion. True if the object existed, False if it was already gone.

        Chaos Mesh removes an object asynchronously (it holds a finalizer while
        it recovers the fault), so a successful call does not mean the object is
        gone. It stays in ``_active`` until :meth:`_wait_gone` confirms that.
        """
        try:
            self._custom.delete_namespaced_custom_object(
                GROUP, VERSION, namespace, chaos.plural, name, _request_timeout=self._timeout
            )
        except Exception as exc:
            if is_not_found(exc):
                self._active.discard((chaos, namespace, name))
                return False
            raise EngineError(f"deleting {chaos.kind} {name!r} failed: {exc}") from exc
        return True

    def _wait_gone(self, chaos: ChaosKind, namespace: str, name: str) -> bool:
        """Poll until the object is gone. False if it is still there after the timeout."""
        start = self._clock()
        while True:
            try:
                self._custom.get_namespaced_custom_object(
                    GROUP, VERSION, namespace, chaos.plural, name, _request_timeout=self._timeout
                )
            except Exception as exc:
                if is_not_found(exc):
                    self._active.discard((chaos, namespace, name))
                    return True
                raise EngineError(f"reading {chaos.kind} {name!r} failed: {exc}") from exc
            waited = self._clock() - start
            if waited >= self._ready_timeout:
                return False
            self._sleep(min(_POLL_SECONDS, self._ready_timeout - waited))

    def halt(self, injection: Injection) -> str:
        chaos = _KINDS.get(str(injection.details.get("chaosKind")), POD_CHAOS)
        name = injection.details.get("chaosObject")
        namespace = injection.details.get("namespace")
        if not name or not namespace:
            return "no Chaos Mesh object to delete"
        if self._delete(chaos, str(namespace), str(name)):
            effect = {
                "pod-delete": "the controller replaces killed pods",
                "container-kill": "the kubelet restarts killed containers",
            }.get(injection.fault_type, "Chaos Mesh removes the fault from the pods")
            return f"deleted {chaos.kind} {name}; {effect}"
        return f"{chaos.kind} {name} already deleted"

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        problems: list[str] = []
        for chaos, namespace, name in sorted(self._active):
            try:
                self._delete(chaos, namespace, name)
                if not self._wait_gone(chaos, namespace, name):
                    waited = f"{self._ready_timeout:.0f}s"
                    problem = f"{chaos.kind} {name!r} still present after {waited}"
                    if chaos == NETWORK_CHAOS:
                        # The fault lives in the pod's own network, which goes with the pod.
                        problem += "; deleting the affected pods also ends it"
                    problems.append(problem)
            except EngineError as exc:
                problems.append(str(exc))
        result = self._native.restore(
            experiment, before, outstanding=lambda: self._not_restarted(experiment)
        )
        if not problems:
            return result
        return RestoreResult(
            ok=False,
            detail=f"{result.detail}; cleanup incomplete: {'; '.join(problems)}",
            waited_seconds=result.waited_seconds,
        )

    def _not_restarted(self, experiment: Experiment) -> str | None:
        """Which killed containers have yet to come back. A replaced pod counts as back.

        A pod can still read as ready just after the kill, before the kubelet notices.
        """
        fault = experiment.fault
        if not isinstance(fault, ContainerKillFault) or not self._killed:
            return None
        br = experiment.blast_radius
        pods = self._native.running_pods(br.namespace, str(self._native.selection(experiment)))
        now = restart_counts(pods, fault.container)
        waiting = [n for n, count in sorted(self._killed.items()) if n in now and now[n] <= count]
        if not waiting:
            return None
        return f"container {fault.container!r} has not restarted in {', '.join(waiting)}"
