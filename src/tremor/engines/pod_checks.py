"""Checks on the pods a fault would act on, shared by every engine that works inside pods."""

from __future__ import annotations

from typing import Any

from tremor.engines.api_server import check_not_undo_pods
from tremor.engines.base import EngineError
from tremor.engines.kubernetes import KubernetesEngine
from tremor.schema import (
    ContainerKillFault,
    Experiment,
    Fault,
    NetworkFault,
    NetworkPeer,
    PodStressFault,
)
from tremor.targeting import Selection, exclusion_terms


def network_peer(experiment: Experiment) -> NetworkPeer | None:
    return experiment.fault.peer if isinstance(experiment.fault, NetworkFault) else None


def peer_selection(experiment: Experiment) -> Selection:
    """The other end's selector. Excluded pods are spared there too."""
    peer = network_peer(experiment)
    return Selection(
        peer.label_selector if peer is not None else None,
        exclusion_terms(experiment.blast_radius),
    )


def peer_pods(native: KubernetesEngine, experiment: Experiment, eligible: list[Any]) -> list[Any]:
    """The pods at the other end of a network fault, once both ends are safe to touch."""
    if not isinstance(experiment.fault, NetworkFault):
        return []
    peer = experiment.fault.peer
    pods: list[Any] = []
    if peer is not None and peer.label_selector is not None:
        namespace = experiment.blast_radius.namespace
        pods = native.running_pods(namespace, str(peer_selection(experiment)))
        if not pods:
            raise EngineError(
                f"no running pods match peer {peer.label_selector!r} in namespace {namespace!r}"
            )
        if len(pods) > peer.pod_limit:
            raise EngineError(
                f"{len(pods)} pods match peer {peer.label_selector!r}, more than the "
                f"{peer.pod_limit} allowed by peer.maxPods"
            )
    shared = sorted({p.metadata.name for p in pods} & {p.metadata.name for p in eligible})
    if shared:
        raise EngineError(
            f"pod(s) {', '.join(shared)} match both the blast radius and the peer; "
            "the two selectors must not overlap"
        )
    check_not_undo_pods([*eligible, *pods])
    for pod in [*eligible, *pods]:
        if pod.spec.host_network:
            raise EngineError(
                f"pod {pod.metadata.name} uses the host network, so a network fault on it "
                "would hit everything on its node"
            )
    return pods


def not_restarted(
    native: KubernetesEngine, experiment: Experiment, killed: dict[str, int]
) -> str | None:
    """Which killed containers have yet to come back. A replaced pod counts as back.

    ``killed`` is each pod's restart count from before the kill. A pod can still read as
    ready just after it, before the kubelet notices.
    """
    fault = experiment.fault
    if not isinstance(fault, ContainerKillFault) or not killed:
        return None
    namespace = experiment.blast_radius.namespace
    pods = native.running_pods(namespace, str(native.selection(experiment)))
    now = restart_counts(pods, fault.container)
    waiting = [n for n, count in sorted(killed.items()) if n in now and now[n] <= count]
    if not waiting:
        return None
    return f"container {fault.container!r} has not restarted in {', '.join(waiting)}"


def restart_counts(pods: list[Any], container: str) -> dict[str, int]:
    """How often the kubelet has restarted ``container``, by pod name."""
    return {
        pod.metadata.name: status.restart_count
        for pod in pods
        for status in pod.status.container_statuses or []
        if status.name == container
    }


def choose_container(fault: Fault, pods: list[Any]) -> str | None:
    """The container the fault acts on, or None if it does not act on one.

    Raises :class:`EngineError` if any of ``pods`` could not safely be hit.
    """
    if not isinstance(fault, PodStressFault | ContainerKillFault):
        return None
    name = fault.container or _only_container(pods)
    for pod in pods:
        container = next((c for c in pod.spec.containers if c.name == name), None)
        if container is None:
            raise EngineError(
                f"pod {pod.metadata.name} has no container {name!r}; "
                f"it has {', '.join(c.name for c in pod.spec.containers)}"
            )
        if isinstance(fault, ContainerKillFault):
            _check_restarts(pod, container)
        elif fault.stressor == "memory":
            _check_memory_limit(pod, container)
    return name


def _only_container(pods: list[Any]) -> str:
    names = list(dict.fromkeys(c.name for pod in pods for c in pod.spec.containers))
    if len(names) != 1:
        raise EngineError(
            f"set fault.container: the target pods have more than one ({', '.join(names)})"
        )
    return str(names[0])


def _check_restarts(pod: Any, container: Any) -> None:
    policy = getattr(container, "restart_policy", None) or pod.spec.restart_policy
    if policy == "Never":
        raise EngineError(
            f"pod {pod.metadata.name} would not restart container {container.name!r} "
            "(restartPolicy: Never), so the fault could not be undone"
        )


def _check_memory_limit(pod: Any, container: Any) -> None:
    for owner in (container, pod.spec):
        limits = getattr(getattr(owner, "resources", None), "limits", None) or {}
        if "memory" in limits:
            return
    raise EngineError(
        f"container {container.name!r} in pod {pod.metadata.name} has no memory limit, so "
        "memory stress could use up the node's memory and hit other pods"
    )
