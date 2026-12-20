"""Control-plane faults on kind: guard rails, the out-of-band restore and its backstop."""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError
from tremor.engines.control_plane import (
    BACKSTOP_MARGIN_SECONDS,
    MANIFEST_DIR,
    PARKED_DIR,
    ControlPlaneEngine,
    ControlPlaneGuardError,
)
from tremor.engines.nodes import RunnerIdentity
from tremor.schema import Experiment, parse_experiment
from tremor.toolconfig import ToolConfig

from .control_plane_fakes import FakeControlPlaneApi, FakeNodeShell, kind_node
from .fakes import FakeClock
from .node_fakes import make_node

NODE = "tremor-control-plane"
SCHED = f"{MANIFEST_DIR}/kube-scheduler.yaml"
OUTSIDE = RunnerIdentity(in_cluster=False, node_name=None, local_names=frozenset({"laptop"}))
ENABLED = ToolConfig.model_validate(
    {"allowedContexts": ["kind-tremor"], "controlPlaneFaults": {"enabled": True}}
)


def _exp(valid_yaml: str, *, duration: str = "30s", restore: int = 60, **fault: Any) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": "control-plane-stop", "component": "kube-scheduler", **fault}
    data["duration"] = duration
    data["restore"] = {"timeoutSeconds": restore}
    return parse_experiment(yaml.safe_dump(data))


def _engine(
    shell: FakeNodeShell | None = None,
    api: FakeControlPlaneApi | None = None,
    *,
    config: ToolConfig = ENABLED,
    runner: RunnerIdentity = OUTSIDE,
    clock: FakeClock | None = None,
) -> tuple[ControlPlaneEngine, FakeNodeShell, FakeControlPlaneApi, FakeClock]:
    shell = shell or FakeNodeShell.kind()
    api = api or FakeControlPlaneApi(shell=shell, nodes=[kind_node(NODE)])
    clock = clock or FakeClock()
    engine = ControlPlaneEngine(
        api,
        shell=shell,
        tool_config=config,
        context="kind-tremor",
        runner=runner,
        sleep=clock.sleep,
        clock=clock,
        run_id="run1",
    )
    return engine, shell, api, clock


PARKED = f"{PARKED_DIR}/kube-scheduler.run1.yaml"


# --- happy path -----------------------------------------------------------------------


def test_stop_parks_the_manifest_after_arming_the_backstop(valid_yaml: str) -> None:
    engine, shell, api, _ = _engine()
    exp = _exp(valid_yaml)
    injection = engine.inject(exp)

    assert shell.log == ["backstop", "move"]
    assert shell.moves == [(NODE, SCHED, PARKED)]
    assert shell.backstops == [(NODE, 30 + 60 + BACKSTOP_MARGIN_SECONDS, PARKED, SCHED)]
    assert injection.fault_type == "control-plane-stop"
    assert injection.targets == [f"{NODE}/kube-scheduler"]
    assert injection.details["component"] == "kube-scheduler"
    assert injection.details["node"] == NODE
    assert injection.details["cluster"] == "tremor"
    assert injection.details["backstopSeconds"] == 30 + 60 + BACKSTOP_MARGIN_SECONDS


def test_restore_puts_the_manifest_back_and_waits_for_the_component(valid_yaml: str) -> None:
    engine, shell, api, _ = _engine()
    api.start_lag_reads = 3
    exp = _exp(valid_yaml)
    before = engine.snapshot(exp)
    engine.inject(exp)
    result = engine.restore(exp, before)

    assert result.ok, result.detail
    assert shell.exists(NODE, SCHED)
    assert not shell.exists(NODE, PARKED)
    assert result.manual_actions == []


def test_inject_waits_for_the_kubelet_to_stop_the_component(valid_yaml: str) -> None:
    engine, shell, api, clock = _engine()
    api.stop_lag_reads = 4
    injection = engine.inject(_exp(valid_yaml))
    assert injection.details["stoppedAfterSeconds"] > 0
    assert clock.now > 0


def test_component_that_never_stops_is_an_engine_error_and_restore_undoes(
    valid_yaml: str,
) -> None:
    engine, shell, api, _ = _engine()
    api.stop_lag_reads = 10_000
    exp = _exp(valid_yaml)
    with pytest.raises(EngineError, match="still running"):
        engine.inject(exp)
    api.stop_lag_reads = 0
    assert shell.exists(NODE, PARKED)
    engine.restore(exp, None)
    assert shell.exists(NODE, SCHED)


def test_dry_run_checks_everything_and_changes_nothing(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    injection = engine.inject(_exp(valid_yaml), dry_run=True)
    assert injection.dry_run
    assert shell.moves == []
    assert shell.backstops == []


def test_planned_restore_names_the_manual_command_before_injection(valid_yaml: str) -> None:
    engine, _, _, _ = _engine()
    steps = engine.planned_restore(_exp(valid_yaml))
    assert steps == [f"docker exec {NODE} mv {PARKED} {SCHED}"]


def test_backstop_restores_even_if_tremor_dies(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    engine.inject(_exp(valid_yaml))
    # SIGKILL: Tremor never runs restore. The timer inside the node container still fires.
    shell.fire_backstops()
    assert shell.exists(NODE, SCHED)
    assert not shell.exists(NODE, PARKED)


def test_backstop_after_a_normal_restore_is_a_no_op(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    exp = _exp(valid_yaml)
    engine.inject(exp)
    engine.restore(exp, None)
    shell.fire_backstops()
    assert shell.exists(NODE, SCHED)


def test_failed_backstop_stops_before_any_change(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    shell.fail_backstop = True
    with pytest.raises(EngineError):
        engine.inject(_exp(valid_yaml))
    assert shell.moves == []
    assert shell.exists(NODE, SCHED)


def test_controller_manager_is_supported(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    engine.inject(_exp(valid_yaml, component="kube-controller-manager"))
    assert not shell.exists(NODE, f"{MANIFEST_DIR}/kube-controller-manager.yaml")
    assert shell.exists(NODE, SCHED)


# --- restore when things go wrong ---------------------------------------------------


def test_restore_retries_docker_until_it_works(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    exp = _exp(valid_yaml)
    engine.inject(exp)
    shell.move_failures = 3
    result = engine.restore(exp, None)
    assert result.ok, result.detail
    assert shell.exists(NODE, SCHED)


def test_restore_gives_manual_steps_when_docker_stays_down(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    exp = _exp(valid_yaml)
    engine.inject(exp)
    shell.move_failures = -1
    result = engine.restore(exp, None)
    assert not result.ok
    assert result.manual_actions == [f"docker exec {NODE} mv {PARKED} {SCHED}"]


def test_restore_is_out_of_band_when_the_api_server_is_unreachable(valid_yaml: str) -> None:
    engine, shell, api, _ = _engine()
    exp = _exp(valid_yaml)
    engine.inject(exp)
    api.down = True
    result = engine.restore(exp, None)
    # The undo does not need the API server, so the manifest is back.
    assert shell.exists(NODE, SCHED)
    # Recovery cannot be confirmed without the API, so restore is not ok.
    assert not result.ok
    assert "apiserver unavailable" in result.detail


def test_restore_fails_if_the_component_never_becomes_ready(valid_yaml: str) -> None:
    engine, shell, api, _ = _engine()
    exp = _exp(valid_yaml, restore=30)
    engine.inject(exp)
    api.start_lag_reads = 10_000
    result = engine.restore(exp, None)
    assert not result.ok
    assert "kube-scheduler" in result.detail
    assert result.manual_actions


def test_halt_says_restore_undoes(valid_yaml: str) -> None:
    engine, _, _, _ = _engine()
    injection = engine.inject(_exp(valid_yaml))
    assert "restore" in engine.halt(injection)


# --- guard rails ----------------------------------------------------------------------


def _refused(engine: ControlPlaneEngine, shell: FakeNodeShell, exp: Experiment, match: str) -> None:
    with pytest.raises(ControlPlaneGuardError, match=match):
        engine.inject(exp, dry_run=True)
    with pytest.raises(ControlPlaneGuardError, match=match):
        engine.inject(exp)
    assert shell.moves == []
    assert shell.backstops == []


def test_refused_unless_opted_in(valid_yaml: str) -> None:
    config = ToolConfig.model_validate({"allowedContexts": ["kind-tremor"]})
    engine, shell, _, _ = _engine(config=config)
    _refused(engine, shell, _exp(valid_yaml), "controlPlaneFaults.enabled")


def test_refused_over_the_duration_cap(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    _refused(engine, shell, _exp(valid_yaml, duration="5m"), "maxDurationSeconds")


def test_refused_from_inside_the_cluster(valid_yaml: str) -> None:
    runner = RunnerIdentity(in_cluster=True, node_name="w1", local_names=frozenset())
    engine, shell, _, _ = _engine(runner=runner)
    _refused(engine, shell, _exp(valid_yaml), "outside the cluster")


def test_managed_control_plane_is_refused(valid_yaml: str) -> None:
    shell = FakeNodeShell.kind()
    api = FakeControlPlaneApi(
        shell=shell,
        nodes=[make_node("ip-10-0-0-1", provider_id="aws:///eu-west-1a/i-0abc")],
    )
    engine, _, _, _ = _engine(shell, api)
    _refused(engine, shell, _exp(valid_yaml), "managed control plane")


def test_cluster_that_is_not_kind_is_refused(valid_yaml: str) -> None:
    shell = FakeNodeShell.kind()
    api = FakeControlPlaneApi(
        shell=shell,
        nodes=[
            make_node(NODE, control_plane=True, provider_id="gce://proj/zone/cp-1"),
        ],
    )
    engine, _, _, _ = _engine(shell, api)
    _refused(engine, shell, _exp(valid_yaml), "only kind")


def test_node_without_provider_id_is_refused(valid_yaml: str) -> None:
    shell = FakeNodeShell.kind()
    api = FakeControlPlaneApi(shell=shell, nodes=[make_node(NODE, control_plane=True)])
    engine, _, _, _ = _engine(shell, api)
    _refused(engine, shell, _exp(valid_yaml), "only kind")


def test_podman_provider_is_refused(valid_yaml: str) -> None:
    shell = FakeNodeShell.kind()
    node = kind_node(NODE)
    node.spec.provider_id = f"kind://podman/tremor/{NODE}"
    api = FakeControlPlaneApi(shell=shell, nodes=[node])
    engine, _, _, _ = _engine(shell, api)
    _refused(engine, shell, _exp(valid_yaml), "docker")


def test_several_control_planes_need_a_named_node(valid_yaml: str) -> None:
    shell = FakeNodeShell.kind()
    api = FakeControlPlaneApi(shell=shell, nodes=[kind_node(NODE), kind_node(f"{NODE}2")])
    engine, _, _, _ = _engine(shell, api)
    _refused(engine, shell, _exp(valid_yaml), "fault.node")


def test_named_node_must_be_a_control_plane_node(valid_yaml: str) -> None:
    shell = FakeNodeShell.kind()
    api = FakeControlPlaneApi(
        shell=shell, nodes=[kind_node(NODE), kind_node("tremor-worker", control_plane=False)]
    )
    engine, _, _, _ = _engine(shell, api)
    _refused(engine, shell, _exp(valid_yaml, node="tremor-worker"), "not a control-plane node")


def test_container_must_be_the_kind_control_plane_of_that_cluster(valid_yaml: str) -> None:
    shell = FakeNodeShell.kind(cluster="other")
    api = FakeControlPlaneApi(shell=shell, nodes=[kind_node(NODE)])
    engine, _, _, _ = _engine(shell, api)
    _refused(engine, shell, _exp(valid_yaml), "not the kind control plane")


def test_missing_container_is_refused(valid_yaml: str) -> None:
    shell = FakeNodeShell(containers={}, files={})
    api = FakeControlPlaneApi(shell=shell, nodes=[kind_node(NODE)])
    engine, _, _, _ = _engine(shell, api)
    with pytest.raises(ControlPlaneGuardError, match="container"):
        engine.inject(_exp(valid_yaml))


def test_component_must_be_running_before(valid_yaml: str) -> None:
    engine, shell, api, _ = _engine()
    api.start_lag_reads = 10_000
    _refused(engine, shell, _exp(valid_yaml), "not Ready")


def test_missing_manifest_is_refused(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    shell.files[NODE].discard(SCHED)
    with pytest.raises(ControlPlaneGuardError):
        engine.inject(_exp(valid_yaml))
    assert shell.moves == []


def test_leftover_from_an_earlier_run_is_refused(valid_yaml: str) -> None:
    engine, shell, _, _ = _engine()
    shell.files[NODE].add(f"{PARKED_DIR}/kube-controller-manager.old.yaml")
    _refused(engine, shell, _exp(valid_yaml), "earlier run")
