"""Schema rules for workload faults: one named workload, and an explicit replica count."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import (
    RolloutRestartFault,
    ScaleDownFault,
    is_node_fault,
    is_workload_fault,
    parse_experiment,
)

DEMO = {"kind": "Deployment", "name": "demo"}


def _yaml(valid_yaml: str, fault: dict[str, Any], **extra: Any) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data.update(extra)
    return str(yaml.safe_dump(data))


def test_scale_down_parses(valid_yaml: str) -> None:
    fault = {"type": "scale-down", "workload": DEMO, "replicas": 0}
    exp = parse_experiment(_yaml(valid_yaml, fault))
    assert isinstance(exp.fault, ScaleDownFault)
    assert exp.fault.workload.ref == "deployment/demo"
    assert exp.fault.replicas == 0
    assert is_workload_fault(exp)
    assert not is_node_fault(exp)


@pytest.mark.parametrize(
    "fault",
    [
        {"type": "scale-down", "workload": DEMO},
        {"type": "scale-down", "workload": DEMO, "replicas": -1},
        {"type": "scale-down", "replicas": 0},
        {"type": "scale-down", "workload": {"kind": "DaemonSet", "name": "x"}, "replicas": 0},
        {"type": "scale-down", "workload": {"kind": "Deployment", "name": "*"}, "replicas": 0},
    ],
)
def test_scale_down_needs_one_named_workload_and_a_count(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_yaml(valid_yaml, fault))


def test_workload_faults_take_no_nodes(valid_yaml: str) -> None:
    fault = {"type": "scale-down", "workload": DEMO, "replicas": 0}
    with pytest.raises(ValidationError, match="only for node faults"):
        parse_experiment(_yaml(valid_yaml, fault, nodes={"names": ["worker-1"]}))


def test_rollout_restart_parses(valid_yaml: str) -> None:
    exp = parse_experiment(_yaml(valid_yaml, {"type": "rollout-restart", "workload": DEMO}))
    assert isinstance(exp.fault, RolloutRestartFault)
    assert is_workload_fault(exp)


def test_rollout_restart_takes_no_replica_count(valid_yaml: str) -> None:
    fault = {"type": "rollout-restart", "workload": DEMO, "replicas": 0}
    with pytest.raises(ValidationError):
        parse_experiment(_yaml(valid_yaml, fault))
