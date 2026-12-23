"""Pod stress and container kill for Chaos Mesh: container choice, checks and specs.

Three facts about Chaos Mesh shape this module:

- With no container named, ``StressChaos`` stresses the pod's first one. An injected
  sidecar can be first, so Tremor always names the container and refuses to guess.
- Chaos Mesh picks the pods itself, so every pod it could pick has to pass the checks.
- The stress joins the container's cgroup. A memory limit is then the only thing that
  keeps memory stress from using up the node.
"""

from __future__ import annotations

from typing import Any

from tremor.engines.base import EngineError
from tremor.schema import ContainerKillFault, Fault, PodStressFault


def stressors(fault: PodStressFault) -> dict[str, Any]:
    """The ``stressors`` block of a ``StressChaos``."""
    if fault.stressor == "cpu":
        return {"cpu": {"workers": fault.workers, "load": fault.load}}
    # Chaos Mesh divides size between the workers, so it is the total, as in the schema.
    return {"memory": {"workers": fault.workers, "size": fault.size}}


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
