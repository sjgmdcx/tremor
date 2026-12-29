"""Which class the built-in engines hand each fault to, with no cluster."""

from __future__ import annotations

from typing import Any

import pytest

from tremor.engines import builtin
from tremor.engines.base import RecordsUndo
from tremor.engines.chaos_mesh import ChaosMeshEngine
from tremor.engines.control_plane import ControlPlaneEngine
from tremor.engines.envoy_gateway import EnvoyGatewayEngine
from tremor.engines.istio import IstioEngine
from tremor.engines.kubernetes import KubernetesEngine
from tremor.engines.litmus import LitmusEngine
from tremor.engines.nodes import NodeEngine
from tremor.engines.registry import EngineRequest
from tremor.engines.workloads import WorkloadEngine
from tremor.schema import FAULT_MODELS, HTTP_FAULT_TYPES, parse_experiment
from tremor.toolconfig import ToolConfig

CLASSES: list[Any] = [
    KubernetesEngine,
    NodeEngine,
    WorkloadEngine,
    ControlPlaneEngine,
    ChaosMeshEngine,
    EnvoyGatewayEngine,
    IstioEngine,
    LitmusEngine,
]
NATIVE = {
    "pod-delete": KubernetesEngine,
    "scale-down": WorkloadEngine,
    "rollout-restart": WorkloadEngine,
    "node-cordon": NodeEngine,
    "node-drain": NodeEngine,
    "node-stop": NodeEngine,
    "host-stress": NodeEngine,
    "runtime-outage": NodeEngine,
    "control-plane-stop": ControlPlaneEngine,
}


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[tuple[type, dict[str, Any]]]:
    calls: list[tuple[type, dict[str, Any]]] = []

    def fake(cls: type) -> Any:
        def from_kubeconfig(context: str | None = None, **kwargs: Any) -> Any:
            calls.append((cls, {"context": context, **kwargs}))
            return object.__new__(cls)

        return from_kubeconfig

    for cls in CLASSES:
        monkeypatch.setattr(cls, "from_kubeconfig", fake(cls))
    return calls


def _request(valid_yaml: str, fault_type: str) -> EngineRequest:
    exp = parse_experiment(valid_yaml)
    # Only the type decides, so the other fields can stay unset.
    values: dict[str, Any] = {"type": fault_type, "provider": "aws"}
    fault = FAULT_MODELS[fault_type].model_construct(**values)
    return EngineRequest("ctx", exp.model_copy(update={"fault": fault}), ToolConfig())


# attack-step is refused until its executor exists; test_attack_step_engine covers it.
@pytest.mark.parametrize(
    "fault_type", sorted(f for f in builtin.KUBERNETES.faults if f != "attack-step")
)
def test_the_native_engine_uses_the_right_class(
    valid_yaml: str, built: list[tuple[type, dict[str, Any]]], fault_type: str
) -> None:
    request = _request(valid_yaml, fault_type)
    engine = builtin.KUBERNETES.start(request)
    ((cls, kwargs),) = built
    assert cls is NATIVE[fault_type]
    assert kwargs["context"] == "ctx"
    if cls in (NodeEngine, ControlPlaneEngine):
        assert kwargs["tool_config"] is request.config
    if builtin.KUBERNETES.faults[fault_type].undo == "reverts":
        assert isinstance(engine, RecordsUndo)
    assert (kwargs.get("vm_adapter") is not None) == (fault_type == "node-stop")


@pytest.mark.parametrize("fault_type", sorted(builtin.CHAOS_MESH.faults))
def test_chaos_mesh_runs_all_it_declares(
    valid_yaml: str, built: list[tuple[type, dict[str, Any]]], fault_type: str
) -> None:
    builtin.CHAOS_MESH.start(_request(valid_yaml, fault_type))
    assert [cls for cls, _ in built] == [ChaosMeshEngine]


@pytest.mark.parametrize("fault_type", sorted(builtin.ENVOY_GATEWAY.faults))
def test_envoy_gateway_runs_all_it_declares(
    valid_yaml: str, built: list[tuple[type, dict[str, Any]]], fault_type: str
) -> None:
    engine = builtin.ENVOY_GATEWAY.start(_request(valid_yaml, fault_type))
    assert built == [(EnvoyGatewayEngine, {"context": "ctx"})]
    assert isinstance(engine, RecordsUndo)


@pytest.mark.parametrize("fault_type", sorted(HTTP_FAULT_TYPES))
def test_istio_runs_http_faults(
    valid_yaml: str, built: list[tuple[type, dict[str, Any]]], fault_type: str
) -> None:
    support = builtin.ISTIO.faults[fault_type]
    assert (support.halt, support.undo) == (True, "reverts")
    assert "fault.route.name" not in support.fields
    assert isinstance(builtin.ISTIO.start(_request(valid_yaml, fault_type)), RecordsUndo)
    assert [cls for cls, _ in built] == [IstioEngine]


@pytest.mark.parametrize("fault_type", sorted(builtin.LITMUS.faults))
def test_litmus_runs_all_it_declares(
    valid_yaml: str, built: list[tuple[type, dict[str, Any]]], fault_type: str
) -> None:
    request = _request(valid_yaml, fault_type)
    assert isinstance(builtin.LITMUS.start(request), RecordsUndo)
    assert built == [(LitmusEngine, {"context": "ctx", "settings": request.config.litmus})]


def test_litmus_covers_what_only_chaos_mesh_had_but_a_partition() -> None:
    """Whatever Chaos Mesh honours for these, Litmus has to honour as well."""
    ours, theirs = builtin.LITMUS.faults, builtin.CHAOS_MESH.faults
    assert set(theirs) - set(ours) == {"pod-delete", "network-partition"}
    for fault_type, support in ours.items():
        assert support == theirs[fault_type], fault_type
