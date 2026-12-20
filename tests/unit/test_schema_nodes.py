"""Schema rules for node faults: explicit node names, hard caps, one fault per file."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import (
    MAX_NODES_CEILING,
    HostStressFault,
    NodeCordonFault,
    NodeDrainFault,
    NodeStopFault,
    is_node_fault,
    parse_experiment,
)


def _node_yaml(valid_yaml: str, fault: dict[str, Any], nodes: Any = "default") -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    if nodes == "default":
        data["nodes"] = {"names": ["worker-1"]}
    elif nodes is not None:
        data["nodes"] = nodes
    return str(yaml.safe_dump(data))


def test_node_cordon_parses(valid_yaml: str) -> None:
    exp = parse_experiment(_node_yaml(valid_yaml, {"type": "node-cordon"}))
    assert isinstance(exp.fault, NodeCordonFault)
    assert exp.nodes is not None
    assert exp.nodes.names == ["worker-1"]
    assert is_node_fault(exp)


def test_node_drain_has_safe_defaults(valid_yaml: str) -> None:
    exp = parse_experiment(_node_yaml(valid_yaml, {"type": "node-drain"}))
    assert isinstance(exp.fault, NodeDrainFault)
    assert exp.fault.delete_empty_dir_data is False
    assert exp.fault.max_evictions == 20
    assert exp.fault.eviction_timeout_seconds == 120


def test_pod_delete_is_not_a_node_fault(valid_yaml: str) -> None:
    assert not is_node_fault(parse_experiment(valid_yaml))


def test_node_fault_needs_explicit_nodes(valid_yaml: str) -> None:
    with pytest.raises(ValidationError, match=r"nodes\.names"):
        parse_experiment(_node_yaml(valid_yaml, {"type": "node-cordon"}, nodes=None))


def test_pod_fault_must_not_name_nodes(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["nodes"] = {"names": ["worker-1"]}
    with pytest.raises(ValidationError, match="only for node faults"):
        parse_experiment(yaml.safe_dump(data))


def test_node_names_have_a_hard_ceiling(valid_yaml: str) -> None:
    names = [f"worker-{i}" for i in range(MAX_NODES_CEILING + 1)]
    with pytest.raises(ValidationError):
        parse_experiment(_node_yaml(valid_yaml, {"type": "node-cordon"}, {"names": names}))


def test_node_names_must_be_unique(valid_yaml: str) -> None:
    nodes = {"names": ["worker-1", "worker-1"]}
    with pytest.raises(ValidationError, match="unique"):
        parse_experiment(_node_yaml(valid_yaml, {"type": "node-cordon"}, nodes))


@pytest.mark.parametrize("bad", ["*", "worker-*", "Worker_1", "", "a" * 254])
def test_node_names_must_be_exact_names(valid_yaml: str, bad: str) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_node_yaml(valid_yaml, {"type": "node-cordon"}, {"names": [bad]}))


def test_node_selectors_are_not_accepted(valid_yaml: str) -> None:
    nodes = {"names": ["worker-1"], "labelSelector": "pool=spot"}
    with pytest.raises(ValidationError):
        parse_experiment(_node_yaml(valid_yaml, {"type": "node-cordon"}, nodes))


def test_node_stop_needs_a_known_provider(valid_yaml: str) -> None:
    exp = parse_experiment(_node_yaml(valid_yaml, {"type": "node-stop", "provider": "aws"}))
    assert isinstance(exp.fault, NodeStopFault)
    with pytest.raises(ValidationError):
        parse_experiment(_node_yaml(valid_yaml, {"type": "node-stop", "provider": "ibm"}))


def test_host_stress_cpu(valid_yaml: str) -> None:
    fault = {"type": "host-stress", "stressor": "cpu", "workers": 2, "load": 80}
    exp = parse_experiment(_node_yaml(valid_yaml, fault))
    assert isinstance(exp.fault, HostStressFault)
    assert exp.fault.load == 80


def test_host_stress_cpu_needs_load(valid_yaml: str) -> None:
    fault = {"type": "host-stress", "stressor": "cpu", "workers": 1}
    with pytest.raises(ValidationError, match="load"):
        parse_experiment(_node_yaml(valid_yaml, fault))


def test_host_stress_memory_needs_a_size(valid_yaml: str) -> None:
    ok = {"type": "host-stress", "stressor": "memory", "workers": 1, "size": "256MiB"}
    assert parse_experiment(_node_yaml(valid_yaml, ok))
    with pytest.raises(ValidationError, match="size"):
        parse_experiment(_node_yaml(valid_yaml, {**ok, "size": None}))
    with pytest.raises(ValidationError):
        parse_experiment(_node_yaml(valid_yaml, {**ok, "size": "256 MiB"}))


def test_host_stress_caps_workers(valid_yaml: str) -> None:
    fault = {"type": "host-stress", "stressor": "cpu", "workers": 500, "load": 50}
    with pytest.raises(ValidationError):
        parse_experiment(_node_yaml(valid_yaml, fault))
