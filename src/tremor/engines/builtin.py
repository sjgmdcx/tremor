"""The engines that ship with Tremor, and what each can do.

``kubernetes`` is Tremor's own: the Kubernetes API, with EC2, chaosd or docker for the
faults that need them. ``chaos-mesh`` drives an installed Chaos Mesh, ``litmus`` an
installed LitmusChaos, and ``envoy-gateway`` an installed Envoy Gateway. ``istio`` adds HTTP
faults to an Istio mesh's routing, and ``toxiproxy`` TCP faults to a Toxiproxy the
application connects through.

Each fault lists its fields by hand. A field added to the schema is then refused until
somebody has made an engine honour it, and says so here.
"""

from __future__ import annotations

from tremor.engines.base import (
    CHAOS_MESH_ENGINE,
    ENVOY_GATEWAY_ENGINE,
    ISTIO_ENGINE,
    LITMUS_ENGINE,
    NATIVE_ENGINE,
    TOXIPROXY_ENGINE,
    Engine,
    EngineError,
)
from tremor.engines.registry import EngineRequest, EngineSpec, FaultSupport, UndoMethod
from tremor.schema import (
    CONTROL_PLANE_FAULT_TYPES,
    NODE_FAULT_TYPES,
    WORKLOAD_FAULT_TYPES,
    Experiment,
    NodeStopFault,
)

_WATCHED = ("blastRadius.labelSelector", "blastRadius.workloadRef")
_LIMITED = (*_WATCHED, "blastRadius.maxPods", "blastRadius.excludeLabels")
_PICKED = (*_LIMITED, "blastRadius.percent", "blastRadius.optInLabel")
_BUDGETS = "blastRadius.podDisruptionBudgets"
_PEER = (
    "fault.peer.labelSelector",
    "fault.peer.maxPods",
    "fault.peer.cidrs",
    "fault.peer.apiServer",
)


def _support(*fields: str, halt: bool = True, undo: UndoMethod = "reverts") -> FaultSupport:
    return FaultSupport(frozenset(fields), halt=halt, undo=undo)


def _native(request: EngineRequest) -> Engine:
    fault_type = request.experiment.fault.type
    if fault_type == "attack-step":
        # Declared so the schema is honoured, but nothing runs until the executor is built.
        raise EngineError("the attack-step executor is not built yet, so the run is refused")
    if fault_type in CONTROL_PLANE_FAULT_TYPES:
        from tremor.engines.control_plane import ControlPlaneEngine

        return ControlPlaneEngine.from_kubeconfig(request.context, tool_config=request.config)
    if fault_type in NODE_FAULT_TYPES:
        return _nodes(request)
    if fault_type in WORKLOAD_FAULT_TYPES:
        from tremor.engines.workloads import WorkloadEngine

        return WorkloadEngine.from_kubeconfig(context=request.context)
    from tremor.engines.kubernetes import KubernetesEngine

    return KubernetesEngine.from_kubeconfig(context=request.context)


def _nodes(request: EngineRequest) -> Engine:
    """Node faults, with only the adapters this one needs."""
    from tremor.engines.chaosd import HttpsChaosdClient
    from tremor.engines.cloud import build_vm_adapter
    from tremor.engines.nodes import NodeEngine

    fault, config = request.experiment.fault, request.config
    vm = build_vm_adapter(fault.provider) if isinstance(fault, NodeStopFault) else None
    chaosd = HttpsChaosdClient(config.chaosd) if config.chaosd is not None else None
    return NodeEngine.from_kubeconfig(
        request.context, tool_config=config, vm_adapter=vm, chaosd=chaosd
    )


def _chaos_mesh(request: EngineRequest) -> Engine:
    from tremor.engines.chaos_mesh import ChaosMeshEngine

    return ChaosMeshEngine.from_kubeconfig(context=request.context)


def _envoy_gateway(request: EngineRequest) -> Engine:
    from tremor.engines.envoy_gateway import EnvoyGatewayEngine

    return EnvoyGatewayEngine.from_kubeconfig(context=request.context)


def _chaos_mesh_check(experiment: Experiment) -> None:
    from tremor.engines.chaos_mesh import check_supported

    check_supported(experiment)


def _litmus(request: EngineRequest) -> Engine:
    from tremor.engines.litmus import LitmusEngine

    return LitmusEngine.from_kubeconfig(request.context, settings=request.config.litmus)


def _litmus_check(experiment: Experiment) -> None:
    from tremor.engines.litmus_faults import check_supported

    check_supported(experiment)


def _istio(request: EngineRequest) -> Engine:
    from tremor.engines.istio import IstioEngine

    return IstioEngine.from_kubeconfig(context=request.context)


def _toxiproxy(request: EngineRequest) -> Engine:
    from tremor.engines.toxiproxy import ToxiproxyEngine
    from tremor.kube import IN_CLUSTER, in_pod
    from tremor.toolconfig import runner_image

    own_cluster = in_pod() and request.context in (None, IN_CLUSTER)
    return ToxiproxyEngine.from_kubeconfig(
        context=request.context,
        namespace=request.namespace,
        image=runner_image(request.config),
        # It exists only where the runner is installed.
        service_account=request.config.runner.job_service_account if own_cluster else None,
    )


def _toxiproxy_check(experiment: Experiment) -> None:
    from tremor.engines.toxiproxy import check_supported

    check_supported(experiment)


KUBERNETES = EngineSpec(
    name=NATIVE_ENGINE,
    needs="nothing in the cluster; AWS credentials, chaosd or docker for some node and "
    "control-plane faults",
    faults={
        "pod-delete": _support(
            *_PICKED, _BUDGETS, "fault.gracePeriodSeconds", halt=False, undo="heals"
        ),
        "attack-step": _support(*_LIMITED, "fault.step"),
        "scale-down": _support(*_LIMITED, _BUDGETS, "fault.workload", "fault.replicas"),
        "rollout-restart": _support(*_LIMITED, _BUDGETS, "fault.workload"),
        "node-cordon": _support(*_WATCHED),
        "node-drain": _support(
            *_WATCHED,
            "fault.gracePeriodSeconds",
            "fault.evictionTimeoutSeconds",
            "fault.maxEvictions",
            "fault.deleteEmptyDirData",
        ),
        "node-stop": _support(*_WATCHED, "fault.provider"),
        "host-stress": _support(
            *_WATCHED, "fault.stressor", "fault.workers", "fault.load", "fault.size"
        ),
        "runtime-outage": _support(*_WATCHED, "fault.runtime", "fault.mode"),
        "control-plane-stop": _support(*_WATCHED, "fault.component", "fault.node"),
    },
    build=_native,
)

#: What works inside a pod and does not depend on which tool does it.
_IN_POD = {
    "container-kill": _support(*_PICKED, _BUDGETS, "fault.container", halt=False, undo="heals"),
    "pod-stress": _support(
        *_PICKED,
        "fault.stressor",
        "fault.workers",
        "fault.load",
        "fault.size",
        "fault.container",
    ),
    "network-latency": _support(*_PICKED, *_PEER, "fault.latency", "fault.jitter"),
    "network-loss": _support(*_PICKED, _BUDGETS, *_PEER, "fault.percent"),
    "network-bandwidth": _support(*_PICKED, *_PEER, "fault.rate"),
}

CHAOS_MESH = EngineSpec(
    name=CHAOS_MESH_ENGINE,
    needs="Chaos Mesh installed in the cluster",
    faults={
        "pod-delete": _support(
            *_PICKED, _BUDGETS, "fault.gracePeriodSeconds", halt=False, undo="heals"
        ),
        "network-partition": _support(*_PICKED, _BUDGETS, *_PEER),
        **_IN_POD,
    },
    build=_chaos_mesh,
    check=_chaos_mesh_check,
)

LITMUS = EngineSpec(
    name=LITMUS_ENGINE,
    needs="LitmusChaos in the cluster: its operator and Kubernetes experiments, no control plane",
    faults=_IN_POD,
    build=_litmus,
    check=_litmus_check,
    instead={
        "network-partition": "Litmus can drop only what a pod sends, so the nearest is "
        "network-loss with percent: 100",
    },
)

_ROUTE = ("fault.route.kind", "fault.route.name")

ENVOY_GATEWAY = EngineSpec(
    name=ENVOY_GATEWAY_ENGINE,
    needs="Envoy Gateway in the cluster, serving the route",
    faults={
        "http-delay": _support(*_WATCHED, *_ROUTE, "fault.delay", "fault.percent"),
        "http-abort": _support(*_WATCHED, *_ROUTE, "fault.status", "fault.percent"),
    },
    build=_envoy_gateway,
)

_ISTIO_HTTP = (*_WATCHED, "fault.percent", "fault.service", "fault.patchExisting")

ISTIO = EngineSpec(
    name=ISTIO_ENGINE,
    needs="Istio, and callers in the mesh: with sidecars, or through a waypoint",
    faults={
        "http-delay": _support(*_ISTIO_HTTP, "fault.delay"),
        "http-abort": _support(*_ISTIO_HTTP, "fault.status"),
    },
    build=_istio,
)

_TCP = (
    *_WATCHED,
    "fault.percent",
    "fault.direction",
    "fault.proxy.service",
    "fault.proxy.name",
    "fault.proxy.apiPort",
)

TOXIPROXY = EngineSpec(
    name=TOXIPROXY_ENGINE,
    needs="Toxiproxy 2.13 or later that the application connects through, and runner.jobImage "
    "in the tool config for the Job that clears the fault if Tremor dies",
    faults={
        "tcp-latency": _support(*_TCP, "fault.latency", "fault.jitter"),
        "tcp-bandwidth": _support(*_TCP, "fault.rate"),
        "tcp-timeout": _support(*_TCP, "fault.after"),
        "tcp-reset": _support(*_TCP, "fault.after"),
    },
    build=_toxiproxy,
    check=_toxiproxy_check,
)

SPECS = {
    spec.name: spec for spec in (KUBERNETES, CHAOS_MESH, LITMUS, ENVOY_GATEWAY, ISTIO, TOXIPROXY)
}
