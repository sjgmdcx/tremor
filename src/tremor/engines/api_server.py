"""What a network fault between pods and the Kubernetes API server needs to know first.

Where the API server is. A pod normally calls the ``kubernetes`` Service. With kube-proxy
its packets carry the Service's address until they leave the pod. Cilium's socket load
balancer swaps in the real address before the packet exists. Some platforms hand pods a
domain name instead. The engines match packets inside the pod, so the fault has to name
every address the pod could be using, or it could silently do nothing.

Whether the fault can still be undone. The API server, Tremor and the tool that injects all
have to keep working while the fault is on, because that is how it is taken off again.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from tremor.engines.base import EngineError, describe_error
from tremor.targeting import matches_labels

SERVICE = "kubernetes"
SERVICE_NAMESPACE = "default"
_HOST_VARIABLE = "KUBERNETES_SERVICE_HOST"
_PORT_VARIABLE = "KUBERNETES_SERVICE_PORT"

#: Labels of pods that a fault is undone through, and what they are.
_UNDO_PODS = {
    ("app.kubernetes.io/name", "chaos-mesh"): "Chaos Mesh",
    ("app.kubernetes.io/part-of", "chaos-mesh"): "Chaos Mesh",
    ("app.kubernetes.io/name", "litmus"): "LitmusChaos",
    ("app.kubernetes.io/part-of", "litmus"): "LitmusChaos",
    ("app.kubernetes.io/name", "tremor"): "Tremor",
    # On GKE and AKS the API server reaches webhooks through these.
    ("k8s-app", "konnectivity-agent"): "the API server's tunnel into the cluster",
}

#: What is written while a fault is on and as it is undone, as (API group, resource). None
#: is every resource in the group.
_UNDO_WRITES = (
    ("chaos-mesh.org", None),
    ("litmuschaos.io", None),
    ("coordination.k8s.io", "leases"),
    ("", "configmaps"),
)


def check_not_undo_pods(pods: list[Any]) -> None:
    """Refuse pods that the fault is undone through."""
    for pod in pods:
        labels = pod.metadata.labels or {}
        for (key, value), what in _UNDO_PODS.items():
            if labels.get(key) == value:
                raise EngineError(
                    f"pod {pod.metadata.name} is part of {what}, which is needed to undo the fault"
                )


def _with_port(host: str, port: int | str) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _service_target(address: str) -> str:
    return str(ipaddress.ip_network(address))


def _named_in(pod: Any, default_port: int) -> list[str]:
    """Addresses the pod's own spec gives it for the API server."""
    found = []
    for container in pod.spec.containers:
        env = {e.name: e.value for e in getattr(container, "env", None) or []}
        if _HOST_VARIABLE not in env:
            continue
        host, port = env[_HOST_VARIABLE], env.get(_PORT_VARIABLE, str(default_port))
        if not host or not port or "$(" in host + port:
            raise EngineError(
                f"pod {pod.metadata.name} sets {_HOST_VARIABLE} or {_PORT_VARIABLE} to something "
                "Tremor cannot read from its spec, so it cannot tell which address to cut"
            )
        found.append(_with_port(host, port))
    return found


def api_server_targets(
    core_v1: Any, discovery_v1: Any, pods: list[Any], *, timeout: float
) -> list[str]:
    """Every address the pods could reach the API server at, as ``address/bits`` or ``host:port``.

    The Service address belongs to nothing else, so it is named whole. The others carry a
    port: on a cluster that runs its own control plane they are nodes, and the kubelet's
    probes may come from there.
    """
    if discovery_v1 is None:
        raise EngineError("cannot find the API server: no client for the discovery API")
    try:
        service = core_v1.read_namespaced_service(
            SERVICE, SERVICE_NAMESPACE, _request_timeout=timeout
        )
        slices = discovery_v1.list_namespaced_endpoint_slice(
            SERVICE_NAMESPACE,
            label_selector=f"kubernetes.io/service-name={SERVICE}",
            _request_timeout=timeout,
        ).items
    except Exception as exc:
        raise EngineError(
            f"reading the API server's addresses failed, so nothing was done: {describe_error(exc)}"
        ) from exc
    real = sorted(
        {
            _with_port(address, port.port)
            for found in slices
            for endpoint in found.endpoints or []
            for address in endpoint.addresses or []
            for port in found.ports or []
            if port.port
        }
    )
    if not service.spec.cluster_ip or not real:
        raise EngineError(
            f"Service {SERVICE_NAMESPACE}/{SERVICE} does not say at which address the API "
            "server is, so nothing was done"
        )
    named = {target for pod in pods for target in _named_in(pod, service.spec.ports[0].port)}
    return [_service_target(service.spec.cluster_ip), *real, *sorted(named - set(real))]


def _covers(rule: Any, group: str, resource: str | None) -> bool:
    if not {"*", group} & set(rule.api_groups or []):
        return False
    return resource is None or bool({"*", "*/*", resource} & set(rule.resources or []))


def _can_block_the_undo(webhook: Any) -> bool:
    if webhook.failure_policy == "Ignore":  # left out means Fail
        return False
    return any(_covers(rule, *write) for rule in webhook.rules or [] for write in _UNDO_WRITES)


def check_webhooks(
    core_v1: Any, admission_v1: Any, namespace: str, pods: list[Any], *, timeout: float
) -> None:
    """Refuse pods behind an admission webhook that could block undoing the fault.

    A controller that cannot reach the API server often exits, and stops answering for its
    webhook. With ``failurePolicy: Fail`` the API server then refuses every write the webhook
    covers. The webhook's namespace and object selectors are not weighed: it is refused.
    """
    if admission_v1 is None:
        raise EngineError("cannot check admission webhooks: no client for the admission API")
    try:
        configurations = [
            *admission_v1.list_validating_webhook_configuration(_request_timeout=timeout).items,
            *admission_v1.list_mutating_webhook_configuration(_request_timeout=timeout).items,
        ]
    except Exception as exc:
        raise EngineError(
            f"listing admission webhooks failed, so nothing was done: {describe_error(exc)}"
        ) from exc
    selectors: dict[str, dict[str, str]] = {}
    for webhook in (w for c in configurations for w in c.webhooks or []):
        service = webhook.client_config.service
        if service is None or service.namespace != namespace or not _can_block_the_undo(webhook):
            continue
        if service.name not in selectors:
            selectors[service.name] = _service_selector(core_v1, namespace, service.name, timeout)
        selector = selectors[service.name]
        for pod in pods:
            if selector and matches_labels(selector, pod.metadata.labels or {}):
                raise EngineError(
                    f"pod {pod.metadata.name} answers for the admission webhook {webhook.name}; "
                    "if it goes down, the API server would refuse the writes that undo the fault"
                )


def _service_selector(core_v1: Any, namespace: str, name: str, timeout: float) -> dict[str, str]:
    try:
        service = core_v1.read_namespaced_service(name, namespace, _request_timeout=timeout)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return {}
        raise EngineError(
            f"reading Service {namespace}/{name} of an admission webhook failed, so nothing was "
            f"done: {describe_error(exc)}"
        ) from exc
    return dict(service.spec.selector or {})
