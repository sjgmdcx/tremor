"""Engines record each undo step in the fault ledger before the change, and can undo it later."""

from __future__ import annotations

import random
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, RecordsUndo, UndoAction
from tremor.engines.chaos_mesh import ChaosMeshEngine, chaos_object_undoer
from tremor.engines.control_plane import (
    MANIFEST_DIR,
    PARKED_DIR,
    ControlPlaneEngine,
    manifest_undoer,
)
from tremor.engines.kubernetes import KubernetesEngine
from tremor.engines.nodes import (
    CORDON_ANNOTATION,
    RUN_ID_ANNOTATION,
    NodeEngine,
    RunnerIdentity,
    chaosd_undoer,
    uncordon_undoer,
    vm_undoer,
)
from tremor.schema import Experiment, parse_experiment
from tremor.toolconfig import ChaosdConfig, ToolConfig

from .control_plane_fakes import FakeControlPlaneApi, FakeNodeShell, kind_node
from .fakes import FakeClock, FakeCoreV1Api, FakeCustomObjectsApi, FakePolicyApi, make_pod
from .node_fakes import FakeChaosd, FakeNodeCoreApi, FakeVmAdapter, make_node, make_node_pod

OUTSIDE = RunnerIdentity(in_cluster=False, node_name=None, local_names=frozenset({"laptop"}))
PROVIDER_ID = "aws:///eu-west-1a/i-0123456789abcdef0"


class Recorder:
    """Records undo steps and notes what the world looked like at each one."""

    def __init__(self, probe: Any = None, fail: bool = False) -> None:
        self.actions: list[UndoAction] = []
        self.seen: list[Any] = []
        self._probe = probe
        self._fail = fail

    def __call__(self, action: UndoAction) -> None:
        if self._fail:
            raise EngineError("ledger unavailable")
        self.actions.append(action)
        if self._probe is not None:
            self.seen.append(self._probe())


def _exp(valid_yaml: str, fault: dict[str, Any] | None = None, **extra: Any) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    if fault is not None:
        data["fault"] = fault
    data.update(extra)
    return parse_experiment(yaml.safe_dump(data))


# --- pod delete -------------------------------------------------------------------


def test_native_pod_delete_has_nothing_to_record() -> None:
    engine = KubernetesEngine(FakeCoreV1Api(pods=[]))
    assert not isinstance(engine, RecordsUndo)


# --- Chaos Mesh -------------------------------------------------------------------


def _chaos_mesh() -> tuple[ChaosMeshEngine, FakeCustomObjectsApi]:
    core = FakeCoreV1Api(pods=[make_pod(f"demo-{c}") for c in "abc"])
    custom = FakeCustomObjectsApi(core=core)
    clock = FakeClock()
    engine = ChaosMeshEngine(
        core_v1=core,
        custom_objects=custom,
        policy_v1=FakePolicyApi(),
        rng=random.Random(3),
        sleep=clock.sleep,
        clock=clock,
        ready_timeout=10,
    )
    return engine, custom


def test_chaos_mesh_records_the_object_before_creating_it(valid_yaml: str) -> None:
    engine, custom = _chaos_mesh()
    recorder = Recorder(probe=lambda: len(custom.created))
    engine.set_undo_recorder(recorder, "run0001")
    injection = engine.inject(_exp(valid_yaml))
    (action,) = recorder.actions
    assert recorder.seen == [0]
    assert action.kind == "delete-chaos-object"
    assert action.params == {
        "group": "chaos-mesh.org",
        "version": "v1alpha1",
        "plural": "podchaos",
        "kind": "PodChaos",
        "namespace": "tremor-demo",
        "name": injection.details["chaosObject"],
    }
    assert "kubectl" in action.manual
    assert custom.created[0]["metadata"]["labels"]["tremor.dev/run-id"] == "run0001"


def test_chaos_mesh_creates_nothing_if_the_ledger_refuses(valid_yaml: str) -> None:
    engine, custom = _chaos_mesh()
    engine.set_undo_recorder(Recorder(fail=True), "run0001")
    with pytest.raises(EngineError, match="ledger"):
        engine.inject(_exp(valid_yaml))
    assert custom.created == []


def test_chaos_mesh_dry_run_records_nothing(valid_yaml: str) -> None:
    engine, _ = _chaos_mesh()
    recorder = Recorder()
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(_exp(valid_yaml), dry_run=True)
    assert recorder.actions == []


def test_chaos_object_undoer_deletes_then_reports_already_gone(valid_yaml: str) -> None:
    engine, custom = _chaos_mesh()
    recorder = Recorder()
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(_exp(valid_yaml))
    undo = chaos_object_undoer(custom)
    result, _detail = undo(recorder.actions[0])
    assert result == "undone"
    assert custom.objects == {}
    assert undo(recorder.actions[0])[0] == "already-undone"


# --- node cordon and drain ------------------------------------------------------------


def _nodes(**kw: Any) -> tuple[NodeEngine, FakeNodeCoreApi]:
    api = FakeNodeCoreApi(
        nodes=[
            make_node("control-plane", control_plane=True, taints=[("cp", "NoSchedule")]),
            make_node("worker-1", internal_ip="10.0.0.11"),
            make_node("worker-2", internal_ip="10.0.0.12"),
        ],
        pods=[make_node_pod("demo-a", "worker-1"), make_node_pod("demo-b", "worker-2")],
    )
    clock = FakeClock()
    engine = NodeEngine(
        api,
        tool_config=kw.pop("config", None) or ToolConfig(allowed_contexts=["kind-x"]),
        context="kind-x",
        runner=OUTSIDE,
        sleep=clock.sleep,
        clock=clock,
        **kw,
    )
    return engine, api


def _node_exp(valid_yaml: str, fault: dict[str, Any]) -> Experiment:
    return _exp(valid_yaml, fault, nodes={"names": ["worker-1"]}, restore={"timeoutSeconds": 30})


def test_cordon_records_uncordon_first_and_marks_the_node_with_the_run(valid_yaml: str) -> None:
    engine, api = _nodes()
    recorder = Recorder(probe=lambda: len(api.patches))
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(_node_exp(valid_yaml, {"type": "node-cordon"}))
    (action,) = recorder.actions
    assert recorder.seen == [0]
    assert action.kind == "uncordon"
    assert action.params == {"node": "worker-1", "runId": "run0001"}
    worker = api.nodes[1]
    assert worker.spec.unschedulable
    assert worker.metadata.annotations[RUN_ID_ANNOTATION] == "run0001"


def test_cordon_changes_nothing_if_the_ledger_refuses(valid_yaml: str) -> None:
    engine, api = _nodes()
    engine.set_undo_recorder(Recorder(fail=True), "run0001")
    with pytest.raises(EngineError, match="ledger"):
        engine.inject(_node_exp(valid_yaml, {"type": "node-cordon"}))
    assert api.patches == []


def test_restore_clears_the_run_marker(valid_yaml: str) -> None:
    engine, api = _nodes()
    engine.set_undo_recorder(Recorder(), "run0001")
    exp = _node_exp(valid_yaml, {"type": "node-cordon"})
    engine.inject(exp)
    assert engine.restore(exp, None).ok
    annotations = api.nodes[1].metadata.annotations
    assert RUN_ID_ANNOTATION not in annotations
    assert CORDON_ANNOTATION not in annotations


def test_drain_records_uncordon_before_cordoning(valid_yaml: str) -> None:
    engine, api = _nodes()
    recorder = Recorder(probe=lambda: (len(api.patches), len(api.evictions)))
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(_node_exp(valid_yaml, {"type": "node-drain"}))
    assert [a.kind for a in recorder.actions] == ["uncordon"]
    assert recorder.seen == [(0, 0)]


def test_uncordon_undoer_only_touches_nodes_cordoned_by_this_run(valid_yaml: str) -> None:
    engine, api = _nodes()
    recorder = Recorder()
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(_node_exp(valid_yaml, {"type": "node-cordon"}))
    action = recorder.actions[0]
    undo = uncordon_undoer(api)

    other = action.model_copy(update={"params": {**action.params, "runId": "someone-else"}})
    assert undo(other)[0] == "left-alone"
    assert api.nodes[1].spec.unschedulable

    assert undo(action)[0] == "undone"
    assert not api.nodes[1].spec.unschedulable
    assert RUN_ID_ANNOTATION not in api.nodes[1].metadata.annotations
    assert undo(action)[0] == "already-undone"


def test_uncordon_undoer_on_a_deleted_node_leaves_it_alone() -> None:
    api = FakeNodeCoreApi(nodes=[])
    action = UndoAction(
        kind="uncordon", label="uncordon gone", manual="", params={"node": "gone", "runId": "r"}
    )
    result, detail = uncordon_undoer(api)(action)
    assert result == "left-alone"
    assert "not found" in detail


# --- node stop -------------------------------------------------------------------------


def test_node_stop_records_start_before_stopping(valid_yaml: str) -> None:
    vm = FakeVmAdapter()
    engine, api = _nodes(vm_adapter=vm)
    api.nodes[1].spec.provider_id = PROVIDER_ID
    recorder = Recorder(probe=lambda: [c for c in vm.calls if c.startswith("stop")])
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(_node_exp(valid_yaml, {"type": "node-stop", "provider": "aws"}))
    (action,) = recorder.actions
    assert recorder.seen == [[]]
    assert action.kind == "start-vm"
    assert action.params == {
        "provider": "aws",
        "instanceId": "i-0123456789abcdef0",
        "region": "eu-west-1",
        "node": "worker-1",
    }
    assert action.manual.startswith("aws ec2 start-instances")


def test_vm_undoer_starts_a_stopped_instance_once() -> None:
    vm = FakeVmAdapter(states={"i-0123456789abcdef0": "stopped"})
    action = UndoAction(
        kind="start-vm",
        label="start",
        manual="",
        params={"provider": "aws", "instanceId": "i-0123456789abcdef0", "region": "eu-west-1"},
    )
    undo = vm_undoer(lambda provider: vm)
    assert undo(action)[0] == "undone"
    assert undo(action)[0] == "already-undone"
    assert vm.calls.count("start i-0123456789abcdef0") == 1


def test_vm_undoer_fails_while_the_instance_is_still_stopping() -> None:
    vm = FakeVmAdapter(states={"i-0123456789abcdef0": "stopping"})
    action = UndoAction(
        kind="start-vm",
        label="start",
        manual="",
        params={"provider": "aws", "instanceId": "i-0123456789abcdef0", "region": "eu-west-1"},
    )
    with pytest.raises(EngineError, match="stopping"):
        vm_undoer(lambda provider: vm)(action)


# --- host stress -------------------------------------------------------------------------


def test_host_stress_records_recover_before_attacking(valid_yaml: str) -> None:
    chaosd = FakeChaosd()
    config = ToolConfig(
        allowed_contexts=["kind-x"], chaosd=ChaosdConfig(ca_file="/etc/tremor/ca.pem")
    )
    engine, _ = _nodes(chaosd=chaosd, config=config)
    recorder = Recorder(probe=lambda: len(chaosd.created))
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(
        _node_exp(valid_yaml, {"type": "host-stress", "stressor": "cpu", "workers": 1, "load": 50})
    )
    (action,) = recorder.actions
    assert recorder.seen == [0]
    assert action.kind == "recover-chaosd"
    assert action.params["host"] == "10.0.0.11"
    assert action.params["uid"] == chaosd.created[0][1]["uid"]
    assert action.params["node"] == "worker-1"


def test_chaosd_undoer_recovers_then_reports_gone() -> None:
    chaosd = FakeChaosd()
    action = UndoAction(
        kind="recover-chaosd", label="r", manual="", params={"host": "10.0.0.11", "uid": "u1"}
    )
    assert chaosd_undoer(chaosd)(action)[0] == "undone"
    chaosd.recover_not_found = True
    assert chaosd_undoer(chaosd)(action)[0] == "already-undone"


# --- control plane -------------------------------------------------------------------


def _control_plane() -> tuple[ControlPlaneEngine, FakeNodeShell]:
    shell = FakeNodeShell.kind()
    api = FakeControlPlaneApi(shell=shell, nodes=[kind_node("tremor-control-plane")])
    clock = FakeClock()
    engine = ControlPlaneEngine(
        api,
        shell=shell,
        tool_config=ToolConfig.model_validate(
            {"allowedContexts": ["kind-tremor"], "controlPlaneFaults": {"enabled": True}}
        ),
        context="kind-tremor",
        runner=OUTSIDE,
        sleep=clock.sleep,
        clock=clock,
        run_id="run1",
    )
    return engine, shell


def _cp_exp(valid_yaml: str) -> Experiment:
    return _exp(
        valid_yaml,
        {"type": "control-plane-stop", "component": "kube-scheduler"},
        restore={"timeoutSeconds": 60},
    )


def test_control_plane_records_after_backstop_and_before_the_move(valid_yaml: str) -> None:
    engine, shell = _control_plane()
    recorder = Recorder(probe=lambda: list(shell.log))
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(_cp_exp(valid_yaml))
    (action,) = recorder.actions
    assert recorder.seen == [["backstop"]]
    assert action.kind == "restore-manifest"
    assert action.params == {
        "container": "tremor-control-plane",
        "parked": f"{PARKED_DIR}/kube-scheduler.run0001.yaml",
        "manifest": f"{MANIFEST_DIR}/kube-scheduler.yaml",
    }


def test_control_plane_uses_the_ledger_run_id_for_the_parked_file(valid_yaml: str) -> None:
    engine, shell = _control_plane()
    engine.set_undo_recorder(Recorder(), "run0001")
    engine.inject(_cp_exp(valid_yaml))
    assert f"{PARKED_DIR}/kube-scheduler.run0001.yaml" in shell.files["tremor-control-plane"]


def test_control_plane_moves_nothing_if_the_ledger_refuses(valid_yaml: str) -> None:
    engine, shell = _control_plane()
    engine.set_undo_recorder(Recorder(fail=True), "run0001")
    with pytest.raises(EngineError, match="ledger"):
        engine.inject(_cp_exp(valid_yaml))
    assert shell.moves == []


def test_manifest_undoer_moves_back_once(valid_yaml: str) -> None:
    engine, shell = _control_plane()
    recorder = Recorder()
    engine.set_undo_recorder(recorder, "run0001")
    engine.inject(_cp_exp(valid_yaml))
    undo = manifest_undoer(shell)
    assert undo(recorder.actions[0])[0] == "undone"
    assert f"{MANIFEST_DIR}/kube-scheduler.yaml" in shell.files["tremor-control-plane"]
    assert undo(recorder.actions[0])[0] == "already-undone"


def test_manifest_undoer_fails_when_the_manifest_is_nowhere() -> None:
    shell = FakeNodeShell.kind()
    shell.files["tremor-control-plane"].clear()
    action = UndoAction(
        kind="restore-manifest",
        label="m",
        manual="docker exec ...",
        params={
            "container": "tremor-control-plane",
            "parked": f"{PARKED_DIR}/kube-scheduler.r.yaml",
            "manifest": f"{MANIFEST_DIR}/kube-scheduler.yaml",
        },
    )
    with pytest.raises(EngineError, match="neither"):
        manifest_undoer(shell)(action)
