"""Pod stress and container kill in the experiment schema."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import (
    ContainerKillFault,
    PodStressFault,
    is_in_pod_fault,
    is_network_fault,
    parse_experiment,
)

CPU = {"type": "pod-stress", "stressor": "cpu", "workers": 2, "load": 80}
MEMORY = {"type": "pod-stress", "stressor": "memory", "workers": 1, "size": "64MiB"}
KILL = {"type": "container-kill", "container": "web"}


def _parse(valid_yaml: str, fault: dict[str, Any]) -> Any:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    return parse_experiment(yaml.safe_dump(data))


@pytest.mark.parametrize(
    ("fault", "model"),
    [(CPU, PodStressFault), (MEMORY, PodStressFault), (KILL, ContainerKillFault)],
)
def test_each_fault_parses(valid_yaml: str, fault: dict[str, Any], model: type) -> None:
    exp = _parse(valid_yaml, fault)
    assert isinstance(exp.fault, model)
    assert is_in_pod_fault(exp)
    assert not is_network_fault(exp)


def test_network_faults_act_inside_pods_and_pod_delete_does_not(valid_yaml: str) -> None:
    assert is_in_pod_fault(_parse(valid_yaml, {"type": "network-partition"}))
    assert not is_in_pod_fault(parse_experiment(valid_yaml))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"load": None}, "needs load"),
        ({"load": 0}, "greater than or equal to 1"),
        ({"load": 101}, "less than or equal to 100"),
        ({"size": "64MiB"}, "only to stressor memory"),
        ({"workers": 0}, "greater than or equal to 1"),
        ({"workers": 65}, "less than or equal to 64"),
        ({"container": "Not A Name"}, "pattern"),
    ],
)
def test_bad_cpu_stress_is_refused(valid_yaml: str, change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _parse(valid_yaml, {**CPU, **change})


@pytest.mark.parametrize("size", [None, "0", "0MiB", "64 MiB", "lots", "-1MiB", "64Mi", "1.5GiB"])
def test_bad_memory_size_is_refused(valid_yaml: str, size: object) -> None:
    with pytest.raises(ValidationError, match="size"):
        _parse(valid_yaml, {**MEMORY, "size": size})


def test_a_percentage_is_refused_because_it_would_be_of_the_nodes_memory(valid_yaml: str) -> None:
    with pytest.raises(ValidationError, match="node's memory"):
        _parse(valid_yaml, {**MEMORY, "size": "50%"})


def test_load_does_not_apply_to_memory(valid_yaml: str) -> None:
    with pytest.raises(ValidationError, match="only to stressor cpu"):
        _parse(valid_yaml, {**MEMORY, "load": 50})


def test_container_kill_needs_a_container(valid_yaml: str) -> None:
    with pytest.raises(ValidationError, match="container"):
        _parse(valid_yaml, {"type": "container-kill"})


@pytest.mark.parametrize(
    ("fault", "summary"),
    [
        (CPU, "80% load on 2 CPU workers in the pod's only container"),
        ({**CPU, "workers": 1}, "80% load on 1 CPU worker in the pod's only container"),
        ({**CPU, "container": "app"}, "80% load on 2 CPU workers in container 'app'"),
        (MEMORY, "64MiB of memory held in the pod's only container"),
        (KILL, "SIGKILL to container 'web'"),
    ],
)
def test_summary(valid_yaml: str, fault: dict[str, Any], summary: str) -> None:
    assert _parse(valid_yaml, fault).fault.summary() == summary
