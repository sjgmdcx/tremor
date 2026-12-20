"""Schema and tool config for control-plane faults."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import (
    MAX_CONTROL_PLANE_DURATION_SECONDS,
    ControlPlaneStopFault,
    is_control_plane_fault,
    is_node_fault,
    parse_experiment,
)
from tremor.toolconfig import (
    ControlPlaneNotAllowedError,
    ToolConfig,
    ToolConfigError,
    check_control_plane_allowed,
    load_tool_config,
)


def _cp_yaml(valid_yaml: str, **fault: object) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": "control-plane-stop", "component": "kube-scheduler", **fault}
    return str(yaml.safe_dump(data))


def test_scheduler_and_controller_manager_are_accepted(valid_yaml: str) -> None:
    for component in ("kube-scheduler", "kube-controller-manager"):
        exp = parse_experiment(_cp_yaml(valid_yaml, component=component))
        assert isinstance(exp.fault, ControlPlaneStopFault)
        assert exp.fault.component == component
        assert exp.fault.node is None
        assert is_control_plane_fault(exp)
        assert not is_node_fault(exp)


@pytest.mark.parametrize("component", ["kube-apiserver", "etcd"])
def test_api_server_and_etcd_are_refused_with_a_reason(valid_yaml: str, component: str) -> None:
    with pytest.raises(ValidationError, match="the runner depends on"):
        parse_experiment(_cp_yaml(valid_yaml, component=component))


def test_unknown_component_is_refused(valid_yaml: str) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_cp_yaml(valid_yaml, component="cloud-controller-manager"))


def test_node_can_be_named(valid_yaml: str) -> None:
    exp = parse_experiment(_cp_yaml(valid_yaml, node="tremor-control-plane"))
    assert isinstance(exp.fault, ControlPlaneStopFault)
    assert exp.fault.node == "tremor-control-plane"


def test_nodes_block_is_not_for_control_plane_faults(valid_yaml: str) -> None:
    data = yaml.safe_load(_cp_yaml(valid_yaml))
    data["nodes"] = {"names": ["tremor-control-plane"]}
    with pytest.raises(ValidationError, match="nodes is only for node faults"):
        parse_experiment(yaml.safe_dump(data))


def test_control_plane_duration_has_its_own_ceiling(valid_yaml: str) -> None:
    data = yaml.safe_load(_cp_yaml(valid_yaml))
    data["duration"] = MAX_CONTROL_PLANE_DURATION_SECONDS + 1
    with pytest.raises(ValidationError, match="control-plane faults"):
        parse_experiment(yaml.safe_dump(data))


# --- tool config ----------------------------------------------------------------------


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_control_plane_faults_are_off_by_default(tmp_path: Path) -> None:
    config = load_tool_config(tmp_path / "absent.yaml")
    assert config.control_plane_faults.enabled is False
    assert config.control_plane_faults.max_duration_seconds == 120


def test_control_plane_section_is_read(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "c.yaml",
        "allowedContexts: [kind-tremor]\n"
        "controlPlaneFaults:\n  enabled: true\n  maxDurationSeconds: 60\n",
    )
    config = load_tool_config(path)
    assert config.control_plane_faults.enabled is True
    assert config.control_plane_faults.max_duration_seconds == 60


def test_control_plane_duration_cap_has_a_ceiling(tmp_path: Path) -> None:
    path = _write(tmp_path / "c.yaml", "controlPlaneFaults:\n  maxDurationSeconds: 601\n")
    with pytest.raises(ToolConfigError):
        load_tool_config(path)


def test_control_plane_check_needs_opt_in(valid_yaml: str) -> None:
    exp = parse_experiment(_cp_yaml(valid_yaml))
    config = ToolConfig.model_validate({"allowedContexts": ["kind-tremor"]})
    with pytest.raises(ControlPlaneNotAllowedError, match=r"controlPlaneFaults\.enabled"):
        check_control_plane_allowed(exp, config)


def test_control_plane_check_applies_the_duration_cap(valid_yaml: str) -> None:
    data = yaml.safe_load(_cp_yaml(valid_yaml))
    data["duration"] = "90s"
    exp = parse_experiment(yaml.safe_dump(data))
    config = ToolConfig.model_validate(
        {"controlPlaneFaults": {"enabled": True, "maxDurationSeconds": 60}}
    )
    with pytest.raises(ControlPlaneNotAllowedError, match="maxDurationSeconds=60"):
        check_control_plane_allowed(exp, config)


def test_control_plane_check_passes_when_enabled(valid_yaml: str) -> None:
    exp = parse_experiment(_cp_yaml(valid_yaml))
    config = ToolConfig.model_validate({"controlPlaneFaults": {"enabled": True}})
    check_control_plane_allowed(exp, config)
