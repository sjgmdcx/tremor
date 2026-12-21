"""Node faults: guard rails, cordon, drain, VM stop and host stress, with restore."""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError
from tremor.engines.nodes import (
    CORDON_ANNOTATION,
    NodeEngine,
    NodeGuardError,
    RunnerIdentity,
    detect_runner,
)
from tremor.schema import Experiment, parse_experiment
from tremor.toolconfig import ChaosdConfig, NodeFaultConfig, ToolConfig

from .fakes import FakeClock
from .node_fakes import (
    FakeChaosd,
    FakeNodeCoreApi,
    FakeVmAdapter,
    make_node,
    make_node_pod,
)

CONTEXT = "kind-tremor-nodes"
OUTSIDE = RunnerIdentity(in_cluster=False, node_name=None, local_names=frozenset({"laptop"}))


def _experiment(
    valid_yaml: str, fault: dict[str, Any], names: list[str] | None = None
) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["nodes"] = {"names": names or ["worker-1"]}
    data["restore"] = {"timeoutSeconds": 30}
    return parse_experiment(yaml.safe_dump(data))


def _cluster() -> FakeNodeCoreApi:
    return FakeNodeCoreApi(
        nodes=[
            make_node("control-plane", control_plane=True, taints=[("cp", "NoSchedule")]),
            make_node("worker-1", internal_ip="10.0.0.11"),
            make_node("worker-2", internal_ip="10.0.0.12"),
        ],
        pods=[
            make_node_pod("demo-a", "worker-1"),
            make_node_pod("demo-b", "worker-2"),
            make_node_pod("demo-c", "worker-2"),
        ],
    )


def _engine(
    api: FakeNodeCoreApi,
    *,
    runner: RunnerIdentity = OUTSIDE,
    config: ToolConfig | None = None,
    vm: FakeVmAdapter | None = None,
    chaosd: FakeChaosd | None = None,
) -> NodeEngine:
    clock = FakeClock()
    return NodeEngine(
        api,
        tool_config=config or ToolConfig(allowed_contexts=[CONTEXT]),
        context=CONTEXT,
        runner=runner,
        vm_adapter=vm,
        chaosd=chaosd,
        sleep=clock.sleep,
        clock=clock,
    )


CORDON = {"type": "node-cordon"}
DRAIN = {"type": "node-drain", "evictionTimeoutSeconds": 20}


# --- guard rails --------------------------------------------------------------


def test_refuses_an_unknown_node(valid_yaml: str) -> None:
    api = _cluster()
    with pytest.raises(NodeGuardError, match="not found"):
        _engine(api).inject(_experiment(valid_yaml, CORDON, ["worker-9"]))
    assert api.patches == []


def test_refuses_more_nodes_than_the_tool_config_allows(valid_yaml: str) -> None:
    api = _cluster()
    api.nodes.append(make_node("worker-3"))
    exp = _experiment(valid_yaml, CORDON, ["worker-1", "worker-2"])
    with pytest.raises(NodeGuardError, match="maxNodes"):
        _engine(api).inject(exp)
    assert api.patches == []


def test_operator_can_raise_the_node_cap(valid_yaml: str) -> None:
    api = _cluster()
    api.nodes.append(make_node("worker-3"))
    config = ToolConfig(allowed_contexts=[CONTEXT], node_faults=NodeFaultConfig(max_nodes=2))
    exp = _experiment(valid_yaml, CORDON, ["worker-1", "worker-2"])
    injection = _engine(api, config=config).inject(exp)
    assert injection.targets == ["worker-1", "worker-2"]


def test_refuses_a_control_plane_node(valid_yaml: str) -> None:
    with pytest.raises(NodeGuardError, match="control-plane"):
        _engine(_cluster()).inject(_experiment(valid_yaml, CORDON, ["control-plane"]))


def test_refuses_the_runners_own_node_in_cluster(valid_yaml: str) -> None:
    runner = RunnerIdentity(in_cluster=True, node_name="worker-1", local_names=frozenset())
    with pytest.raises(NodeGuardError, match="runner"):
        _engine(_cluster(), runner=runner).inject(_experiment(valid_yaml, CORDON))


def test_refuses_in_cluster_when_the_runners_node_is_unknown(valid_yaml: str) -> None:
    runner = RunnerIdentity(in_cluster=True, node_name=None, local_names=frozenset())
    with pytest.raises(NodeGuardError, match="TREMOR_NODE_NAME"):
        _engine(_cluster(), runner=runner).inject(_experiment(valid_yaml, CORDON))


def test_refuses_a_node_whose_address_matches_this_host(valid_yaml: str) -> None:
    runner = RunnerIdentity(in_cluster=False, node_name=None, local_names=frozenset({"10.0.0.11"}))
    with pytest.raises(NodeGuardError, match="runner"):
        _engine(_cluster(), runner=runner).inject(_experiment(valid_yaml, CORDON))


def test_refuses_the_last_ready_schedulable_node(valid_yaml: str) -> None:
    api = _cluster()
    api.nodes[2].spec.unschedulable = True  # worker-2 already cordoned by someone else
    with pytest.raises(NodeGuardError, match="last ready"):
        _engine(api).inject(_experiment(valid_yaml, CORDON))
    assert api.patches == []


def test_tainted_control_plane_does_not_count_as_a_spare_node(valid_yaml: str) -> None:
    config = ToolConfig(allowed_contexts=[CONTEXT], node_faults=NodeFaultConfig(max_nodes=2))
    exp = _experiment(valid_yaml, CORDON, ["worker-1", "worker-2"])
    with pytest.raises(NodeGuardError, match="last ready"):
        _engine(_cluster(), config=config).inject(exp)


@pytest.mark.parametrize("state", ["not-ready", "cordoned"])
def test_refuses_a_target_that_is_not_ready_and_schedulable(valid_yaml: str, state: str) -> None:
    api = _cluster()
    api.nodes.append(make_node("worker-3"))
    if state == "not-ready":
        api.nodes[1].status.conditions[0].status = "False"
    else:
        api.nodes[1].spec.unschedulable = True
    with pytest.raises(NodeGuardError, match="Ready and schedulable"):
        _engine(api).inject(_experiment(valid_yaml, CORDON))


def test_dry_run_checks_guard_rails_and_changes_nothing(valid_yaml: str) -> None:
    api = _cluster()
    injection = _engine(api).inject(_experiment(valid_yaml, DRAIN), dry_run=True)
    assert injection.dry_run
    assert injection.targets == ["worker-1"]
    assert injection.details["evictions"] == ["tremor-demo/demo-a"]
    assert api.patches == []
    assert api.evictions == []


def test_detect_runner_in_cluster_reads_node_name_env() -> None:
    env = {"KUBERNETES_SERVICE_HOST": "10.96.0.1", "TREMOR_NODE_NAME": "worker-1"}
    runner = detect_runner(_cluster(), env=env)
    assert runner.in_cluster
    assert runner.node_name == "worker-1"


def test_detect_runner_in_cluster_falls_back_to_own_pod() -> None:
    api = _cluster()
    api.own_pod = make_node_pod("tremor-runner", "worker-2")
    env = {"KUBERNETES_SERVICE_HOST": "10.96.0.1", "HOSTNAME": "tremor-runner"}
    runner = detect_runner(api, env=env, namespace_reader=lambda: "tremor")
    assert runner.node_name == "worker-2"


def test_detect_runner_outside_cluster_collects_local_names() -> None:
    runner = detect_runner(_cluster(), env={}, hostname=lambda: "Laptop.local")
    assert not runner.in_cluster
    assert "laptop.local" in runner.local_names


# --- cordon -------------------------------------------------------------------


def test_cordon_marks_the_node_and_restore_uncordons_it(valid_yaml: str) -> None:
    api = _cluster()
    engine = _engine(api)
    exp = _experiment(valid_yaml, CORDON)
    before = engine.snapshot(exp)
    engine.inject(exp)
    node = api.nodes[1]
    assert node.spec.unschedulable is True
    assert CORDON_ANNOTATION in node.metadata.annotations
    assert engine.snapshot(exp).cordoned_nodes == ["worker-1"]

    result = engine.restore(exp, before)

    assert result.ok, result.detail
    assert node.spec.unschedulable is False
    assert CORDON_ANNOTATION not in node.metadata.annotations
    assert result.manual_actions == []


def test_snapshot_reports_target_nodes(valid_yaml: str) -> None:
    snap = _engine(_cluster()).snapshot(_experiment(valid_yaml, CORDON))
    assert snap.nodes == ["worker-1"]
    assert snap.ready_nodes == ["worker-1"]
    assert snap.cordoned_nodes == []
    assert snap.pods == ["demo-a", "demo-b", "demo-c"]


def test_restore_retries_a_transient_api_failure(valid_yaml: str) -> None:
    api = _cluster()
    engine = _engine(api)
    exp = _experiment(valid_yaml, CORDON)
    before = engine.snapshot(exp)
    engine.inject(exp)
    api.patch_failures = 2
    assert engine.restore(exp, before).ok
    assert api.nodes[1].spec.unschedulable is False


def test_restore_that_cannot_reach_the_api_says_what_to_do(valid_yaml: str) -> None:
    api = _cluster()
    engine = _engine(api)
    exp = _experiment(valid_yaml, CORDON)
    before = engine.snapshot(exp)
    engine.inject(exp)
    api.patch_failures = -1

    result = engine.restore(exp, before)

    assert not result.ok
    assert f"kubectl --context {CONTEXT} uncordon worker-1" in result.manual_actions
    assert "worker-1" in result.detail


def test_halt_is_a_note_and_repeatable(valid_yaml: str) -> None:
    engine = _engine(_cluster())
    injection = engine.inject(_experiment(valid_yaml, CORDON))
    assert isinstance(engine.halt(injection), str)
    assert isinstance(engine.halt(injection), str)


def test_cordon_failure_is_still_undone(valid_yaml: str) -> None:
    """The undo is recorded before the change, so a lost response is still restored."""
    api = _cluster()
    engine = _engine(api)
    exp = _experiment(valid_yaml, CORDON)
    before = engine.snapshot(exp)
    api.patch_failures = 1
    with pytest.raises(EngineError):
        engine.inject(exp)
    assert engine.restore(exp, before).ok


# --- drain --------------------------------------------------------------------


def test_drain_evicts_eligible_pods_and_skips_the_rest(valid_yaml: str) -> None:
    api = _cluster()
    api.pods += [
        make_node_pod("agent", "worker-1", owner_kind="DaemonSet"),
        make_node_pod("static", "worker-1", owner_kind="Node", mirror=True),
        make_node_pod("dns", "worker-1", namespace="kube-system"),
        make_node_pod("prom", "worker-1", namespace="monitoring"),
        make_node_pod("job-done", "worker-1", owner_kind="Job", phase="Succeeded"),
    ]
    config = ToolConfig(allowed_contexts=[CONTEXT], protected_namespaces=["monitoring"])
    engine = _engine(api, config=config)
    exp = _experiment(valid_yaml, DRAIN)

    injection = engine.inject(exp)

    assert api.evictions == [("tremor-demo", "demo-a")]
    assert api.nodes[1].spec.unschedulable is True
    skipped = injection.details["skipped"]
    assert "kube-system/dns" in skipped
    assert "monitoring/prom" in skipped
    assert "tremor-demo/agent" in skipped


def test_drain_refuses_a_bare_pod_before_changing_anything(valid_yaml: str) -> None:
    api = _cluster()
    api.pods.append(make_node_pod("bare", "worker-1", owner_kind=None))
    with pytest.raises(NodeGuardError, match="no controller"):
        _engine(api).inject(_experiment(valid_yaml, DRAIN))
    assert api.patches == []
    assert api.evictions == []


def test_drain_refuses_empty_dir_data_unless_allowed(valid_yaml: str) -> None:
    api = _cluster()
    api.pods.append(make_node_pod("cache", "worker-1", empty_dir=True))
    with pytest.raises(NodeGuardError, match="emptyDir"):
        _engine(api).inject(_experiment(valid_yaml, DRAIN))
    allowed = {**DRAIN, "deleteEmptyDirData": True}
    _engine(api).inject(_experiment(valid_yaml, allowed))
    assert ("tremor-demo", "cache") in api.evictions


def test_drain_refuses_more_evictions_than_the_cap(valid_yaml: str) -> None:
    api = _cluster()
    api.pods += [make_node_pod(f"extra-{i}", "worker-1") for i in range(3)]
    capped = {**DRAIN, "maxEvictions": 2}
    with pytest.raises(NodeGuardError, match="maxEvictions"):
        _engine(api).inject(_experiment(valid_yaml, capped))
    assert api.patches == []


def test_drain_refused_by_admission_changes_nothing(valid_yaml: str) -> None:
    """A policy limits evictions to labelled namespaces. Find out before the cordon."""
    api = _cluster()
    api.admission_denies = {"tremor-demo"}
    with pytest.raises(NodeGuardError, match=r"demo-a.*not labelled for chaos"):
        _engine(api).inject(_experiment(valid_yaml, DRAIN))
    assert api.patches == []
    assert api.evictions == []


def test_drain_asks_admission_about_every_pod_first(valid_yaml: str) -> None:
    api = _cluster()
    _engine(api).inject(_experiment(valid_yaml, DRAIN), dry_run=True)
    assert api.dry_run_evictions == [("tremor-demo", "demo-a")]
    assert api.evictions == []


def test_drain_can_be_stopped_while_a_budget_blocks_it(valid_yaml: str) -> None:
    class Stop(Exception):
        pass

    api = _cluster()
    api.pdb_blocks = {"demo-a": -1}
    engine = _engine(api)
    asked = {"n": 0}

    def check() -> None:
        asked["n"] += 1
        if asked["n"] > 3:
            raise Stop

    engine.set_stop_check(check)
    exp = _experiment(valid_yaml, DRAIN)
    with pytest.raises(Stop):
        engine.inject(exp)
    engine.set_stop_check(None)
    assert engine.restore(exp, None) is not None
    assert not api._node("worker-1").spec.unschedulable


def test_drain_retries_evictions_blocked_by_a_disruption_budget(valid_yaml: str) -> None:
    api = _cluster()
    api.pdb_blocks = {"demo-a": 2}
    _engine(api).inject(_experiment(valid_yaml, DRAIN))
    assert api.evictions == [("tremor-demo", "demo-a")]


def test_drain_blocked_for_good_fails_and_restore_uncordons(valid_yaml: str) -> None:
    api = _cluster()
    api.pdb_blocks = {"demo-a": -1}
    engine = _engine(api)
    exp = _experiment(valid_yaml, DRAIN)
    before = engine.snapshot(exp)
    with pytest.raises(EngineError, match="PodDisruptionBudget"):
        engine.inject(exp)
    assert api.nodes[1].spec.unschedulable is True

    result = engine.restore(exp, before)

    assert result.ok, result.detail
    assert api.nodes[1].spec.unschedulable is False


def test_drain_restore_waits_for_the_blast_radius_pods(valid_yaml: str) -> None:
    api = _cluster()
    api.reschedule_to = None  # evicted pods vanish and nothing replaces them
    engine = _engine(api)
    exp = _experiment(valid_yaml, DRAIN)
    before = engine.snapshot(exp)
    engine.inject(exp)

    result = engine.restore(exp, before)

    assert not result.ok
    assert "2/3 pods ready" in result.detail


# --- node stop through a VM adapter ------------------------------------------

STOP = {"type": "node-stop", "provider": "aws"}
PROVIDER_ID = "aws:///eu-west-1a/i-0123456789abcdef0"


def _aws_cluster() -> tuple[FakeNodeCoreApi, FakeVmAdapter]:
    api = _cluster()
    api.nodes[1].spec.provider_id = PROVIDER_ID
    vm = FakeVmAdapter(nodes={"i-0123456789abcdef0": api.nodes[1]})
    return api, vm


def test_node_stop_stops_the_instance_and_restore_starts_it(valid_yaml: str) -> None:
    api, vm = _aws_cluster()
    engine = _engine(api, vm=vm)
    exp = _experiment(valid_yaml, STOP)
    before = engine.snapshot(exp)

    injection = engine.inject(exp)

    assert "stop i-0123456789abcdef0" in vm.calls
    assert injection.details["instances"] == {"worker-1": "i-0123456789abcdef0"}
    result = engine.restore(exp, before)
    assert result.ok, result.detail
    assert vm.states["i-0123456789abcdef0"] == "running"


def test_node_stop_refuses_auto_scaled_instances(valid_yaml: str) -> None:
    api, vm = _aws_cluster()
    vm.auto_scaled.add("i-0123456789abcdef0")
    with pytest.raises(NodeGuardError, match="Auto Scaling"):
        _engine(api, vm=vm).inject(_experiment(valid_yaml, STOP))
    assert not any(c.startswith("stop") for c in vm.calls)


def test_node_stop_refuses_a_node_on_another_provider(valid_yaml: str) -> None:
    api, vm = _aws_cluster()
    api.nodes[1].spec.provider_id = "gce://project/zone/worker-1"
    with pytest.raises(NodeGuardError, match="providerID"):
        _engine(api, vm=vm).inject(_experiment(valid_yaml, STOP))


def test_node_stop_needs_an_adapter(valid_yaml: str) -> None:
    api, _ = _aws_cluster()
    with pytest.raises(NodeGuardError, match="adapter"):
        _engine(api).inject(_experiment(valid_yaml, STOP))


def test_node_stop_restore_failure_names_the_start_command(valid_yaml: str) -> None:
    api, vm = _aws_cluster()
    engine = _engine(api, vm=vm)
    exp = _experiment(valid_yaml, STOP)
    before = engine.snapshot(exp)
    engine.inject(exp)
    vm.start_failures = -1

    result = engine.restore(exp, before)

    assert not result.ok
    assert (
        "aws ec2 start-instances --region eu-west-1 --instance-ids i-0123456789abcdef0"
        in result.manual_actions
    )


# --- host stress through chaosd ----------------------------------------------

CPU = {"type": "host-stress", "stressor": "cpu", "workers": 1, "load": 50}
CHAOSD_CONFIG = ToolConfig(
    allowed_contexts=[CONTEXT], chaosd=ChaosdConfig(ca_file="/etc/tremor/ca.pem")
)


def test_host_stress_creates_an_attack_with_our_uid_and_recovers_it(valid_yaml: str) -> None:
    api = _cluster()
    chaosd = FakeChaosd()
    engine = _engine(api, config=CHAOSD_CONFIG, chaosd=chaosd)
    exp = _experiment(valid_yaml, CPU)
    before = engine.snapshot(exp)

    injection = engine.inject(exp)

    host, body = chaosd.created[0]
    assert host == "10.0.0.11"
    assert body["action"] == "cpu"
    assert body["load"] == 50
    assert body["workers"] == 1
    assert injection.details["attacks"] == {"worker-1": body["uid"]}
    assert engine.restore(exp, before).ok
    assert chaosd.recovered == [("10.0.0.11", body["uid"])]


def test_host_stress_memory_body(valid_yaml: str) -> None:
    chaosd = FakeChaosd()
    fault = {"type": "host-stress", "stressor": "memory", "workers": 2, "size": "256MiB"}
    _engine(_cluster(), config=CHAOSD_CONFIG, chaosd=chaosd).inject(_experiment(valid_yaml, fault))
    body = chaosd.created[0][1]
    assert body["action"] == "mem"
    assert body["size"] == "256MiB"
    assert body["workers"] == 2
    assert "load" not in body


def test_host_stress_needs_chaosd_config(valid_yaml: str) -> None:
    with pytest.raises(NodeGuardError, match="chaosd"):
        _engine(_cluster(), chaosd=FakeChaosd()).inject(_experiment(valid_yaml, CPU))


def test_host_stress_recover_not_found_counts_as_recovered(valid_yaml: str) -> None:
    chaosd = FakeChaosd(recover_not_found=True)
    engine = _engine(_cluster(), config=CHAOSD_CONFIG, chaosd=chaosd)
    exp = _experiment(valid_yaml, CPU)
    before = engine.snapshot(exp)
    engine.inject(exp)
    assert engine.restore(exp, before).ok


def test_host_stress_recover_failure_names_the_manual_step(valid_yaml: str) -> None:
    chaosd = FakeChaosd()
    engine = _engine(_cluster(), config=CHAOSD_CONFIG, chaosd=chaosd)
    exp = _experiment(valid_yaml, CPU)
    before = engine.snapshot(exp)
    engine.inject(exp)
    chaosd.recover_failures = -1
    uid = chaosd.created[0][1]["uid"]

    result = engine.restore(exp, before)

    assert not result.ok
    assert f"curl -X DELETE https://10.0.0.11:31768/api/attack/{uid}" in result.manual_actions


def test_host_stress_create_failure_is_still_recovered(valid_yaml: str) -> None:
    chaosd = FakeChaosd(fail_create=True)
    engine = _engine(_cluster(), config=CHAOSD_CONFIG, chaosd=chaosd)
    exp = _experiment(valid_yaml, CPU)
    before = engine.snapshot(exp)
    with pytest.raises(EngineError):
        engine.inject(exp)
    engine.restore(exp, before)
    assert len(chaosd.recovered) == 1


def test_restore_after_a_refusal_checks_only_what_changed(valid_yaml: str) -> None:
    api = _cluster()
    engine = _engine(api)
    exp = _experiment(valid_yaml, CORDON, ["worker-9"])
    before = engine.snapshot(exp)
    with pytest.raises(NodeGuardError):
        engine.inject(exp)

    result = engine.restore(exp, before)

    assert result.ok, result.detail
    assert result.manual_actions == []
