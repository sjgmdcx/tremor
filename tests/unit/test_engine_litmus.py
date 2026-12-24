"""Faults through LitmusChaos, against a fake of its operator."""

from __future__ import annotations

import random
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, UndoAction
from tremor.engines.litmus import LitmusEngine, chaos_engine_undoer
from tremor.engines.litmus_faults import check_supported
from tremor.schema import Experiment, parse_experiment
from tremor.toolconfig import LitmusConfig

from .api_server_fakes import FakeAdmissionApi, FakeDiscoveryApi, ServicesCoreApi, make_slice
from .fakes import FakeApiException, FakeClock, FakePolicyApi
from .litmus_fakes import LITMUS_NS, FakeLitmus, LitmusCore, pod

LATENCY = {"type": "network-latency", "latency": "200ms"}
LOSS = {"type": "network-loss", "percent": 30}
RATE = {"type": "network-bandwidth", "rate": "1mbit"}
CPU = {"type": "pod-stress", "stressor": "cpu", "workers": 2, "load": 80}
MEMORY = {"type": "pod-stress", "stressor": "memory", "workers": 1, "size": "32MiB"}
KILL = {"type": "container-kill", "container": "web"}
LASTING = [LATENCY, LOSS, RATE, CPU, MEMORY]
FAULTS = [*LASTING, KILL]
DB = {"labelSelector": "app=db"}


def _id(fault: dict[str, Any]) -> str:
    return "-".join(str(fault[k]) for k in ("type", "stressor") if k in fault)


def _exp(valid_yaml: str, fault: dict[str, Any], **blast: Any) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"].update(blast)
    return parse_experiment(yaml.safe_dump(data))


def _pods() -> list[Any]:
    demo = [pod(f"demo-{c}", f"10.0.0.{n}") for n, c in enumerate("abc", 1)]
    db = [pod(f"db-{n}", f"10.0.1.{n}", labels={"app": "db"}) for n in range(1, 3)]
    return [*demo, *db]


class Rig:
    """An engine, the cluster it acts on, and the undo steps it recorded."""

    def __init__(self, pods: list[Any] | None = None, **litmus: Any) -> None:
        self.core = LitmusCore(pods=_pods() if pods is None else pods, match_labels=True)
        self.litmus = FakeLitmus(self.core, **litmus)
        self.policy = FakePolicyApi()
        self.clock = FakeClock()
        self.recorded: list[UndoAction] = []
        self.engine = self.build()

    def build(self, core: Any = None, **kwargs: Any) -> LitmusEngine:
        engine = LitmusEngine(
            core_v1=core or self.core,
            custom_objects=self.litmus,
            settings=LitmusConfig(),
            policy_v1=self.policy,
            rng=random.Random(3),
            sleep=self.clock.sleep,
            clock=self.clock,
            **kwargs,
        )
        engine.set_undo_recorder(self.recorded.append, "run-1")
        return engine

    def body(self) -> dict[str, Any]:
        (body,) = self.litmus.created
        return body

    def env(self) -> dict[str, str]:
        return self.litmus.env_of(self.body())


def _env(valid_yaml: str, fault: dict[str, Any], **blast: Any) -> dict[str, str]:
    rig = Rig()
    rig.engine.inject(_exp(valid_yaml, fault, **blast))
    return rig.env()


# --- what is asked of Litmus ----------------------------------------------------------


@pytest.mark.parametrize("fault", FAULTS, ids=_id)
def test_the_engine_names_the_pods_tremor_chose(valid_yaml: str, fault: dict[str, Any]) -> None:
    rig = Rig()
    injection = rig.engine.inject(_exp(valid_yaml, fault, maxPods=2))
    body = rig.body()
    assert body["kind"] == "ChaosEngine"
    assert body["metadata"]["namespace"] == LITMUS_NS
    assert body["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "tremor"
    assert body["metadata"]["labels"]["tremor.dev/run-id"] == "run-1"
    spec = body["spec"]
    (selected,) = spec["selectors"]["pods"]
    assert selected == {"namespace": "tremor-demo", "names": ",".join(injection.targets)}
    assert len(injection.targets) == 2
    assert spec["engineState"] == "active"
    assert spec["chaosServiceAccount"] == "tremor-litmus"
    assert spec["defaultHealthCheck"] is False


@pytest.mark.parametrize("fault", FAULTS, ids=_id)
def test_litmus_gets_time_to_revert_when_its_pods_are_stopped(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    """Litmus's default is none: its helper is killed at once and leaves the fault behind."""
    rig = Rig()
    rig.engine.inject(_exp(valid_yaml, fault))
    assert rig.body()["spec"]["terminationGracePeriodSeconds"] >= 10


def test_latency(valid_yaml: str) -> None:
    env = _env(valid_yaml, {**LATENCY, "latency": "1s", "jitter": "50ms"})
    assert (env["NETWORK_LATENCY"], env["JITTER"]) == ("1000", "50")
    assert _env(valid_yaml, LATENCY)["JITTER"] == "0"


def test_loss(valid_yaml: str) -> None:
    env = _env(valid_yaml, {"type": "network-loss", "percent": 12.5})
    assert env["NETWORK_PACKET_LOSS_PERCENTAGE"] == "12.5"


def test_bandwidth_is_given_in_bits(valid_yaml: str) -> None:
    env = _env(valid_yaml, RATE)
    assert env["NETWORK_BANDWIDTH"] == "1mbit"
    assert (env["BURST"], env["LIMIT"]) == ("10000", "60000")
    assert (env["PEAK_RATE"], env["MIN_BURST"]) == ("", "")


def test_cpu_stress(valid_yaml: str) -> None:
    env = _env(valid_yaml, CPU)
    assert (env["CPU_CORES"], env["CPU_LOAD"], env["TARGET_CONTAINER"]) == ("2", "80", "web")


def test_memory_stress(valid_yaml: str) -> None:
    env = _env(valid_yaml, MEMORY)
    assert (env["MEMORY_CONSUMPTION"], env["NUMBER_OF_WORKERS"]) == ("32", "1")
    assert env["TARGET_CONTAINER"] == "web"


def test_a_container_is_killed_once(valid_yaml: str) -> None:
    env = _env(valid_yaml, KILL)
    assert (env["TOTAL_CHAOS_DURATION"], env["CHAOS_INTERVAL"]) == ("1", "1")
    assert (env["SIGNAL"], env["TARGET_CONTAINER"]) == ("SIGKILL", "web")


@pytest.mark.parametrize("fault", FAULTS, ids=_id)
def test_defaults_somebody_set_in_litmus_do_not_widen_the_fault(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    """An installed ChaosExperiment carries defaults, and each would apply if left out."""
    env = _env(valid_yaml, fault)
    for name in ("TARGET_PODS", "NODE_LABEL", "RAMP_TIME"):
        assert env[name] == ""
    assert env["SEQUENCE"] == "parallel"
    if str(fault["type"]).startswith("network"):
        for name in ("DESTINATION_IPS", "DESTINATION_HOSTS", "SOURCE_PORTS", "DESTINATION_PORTS"):
            assert env[name] == ""


@pytest.mark.parametrize("fault", FAULTS, ids=_id)
def test_how_litmus_reaches_the_node_is_left_to_its_operator(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    env = _env(valid_yaml, fault)
    assert not {"CONTAINER_RUNTIME", "SOCKET_PATH", "LIB_IMAGE", "NETWORK_INTERFACE"} & set(env)


@pytest.mark.parametrize("fault", LASTING, ids=_id)
def test_litmus_ends_the_fault_itself_if_tremor_dies(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    exp = _exp(valid_yaml, fault)
    seconds = int(_env(valid_yaml, fault)["TOTAL_CHAOS_DURATION"])
    assert exp.duration_seconds + 180 < seconds <= exp.duration_seconds + 600


# --- the other end --------------------------------------------------------------------


@pytest.mark.parametrize("fault", [LATENCY, LOSS, RATE], ids=_id)
def test_peer_pods_are_shaped_at_both_ends(valid_yaml: str, fault: dict[str, Any]) -> None:
    """Traffic through a Service leaves with the Service's address, so only the peer's
    replies can be matched. Shaping one end would silently do nothing."""
    rig = Rig()
    injection = rig.engine.inject(_exp(valid_yaml, {**fault, "peer": DB}))
    here, there = rig.litmus.created
    (target,) = injection.targets
    ips = {p.metadata.name: p.status.pod_ip for p in rig.core.pods}
    assert rig.litmus.pods_of(here) == [target]
    assert rig.litmus.env_of(here)["DESTINATION_IPS"] == "10.0.1.1,10.0.1.2"
    assert rig.litmus.pods_of(there) == ["db-1", "db-2"]
    assert rig.litmus.env_of(there)["DESTINATION_IPS"] == ips[target]
    assert injection.details["peers"] == ["db-1", "db-2"]


def test_address_ranges(valid_yaml: str) -> None:
    env = _env(valid_yaml, {**LOSS, "peer": {"cidrs": ["203.0.113.0/24", "198.51.100.7"]}})
    assert env["DESTINATION_IPS"] == "203.0.113.0/24,198.51.100.7/32"


def test_ipv6_ranges_are_refused_without_a_cluster(valid_yaml: str) -> None:
    exp = _exp(valid_yaml, {**LOSS, "peer": {"cidrs": ["2001:db8::/32"]}})
    with pytest.raises(EngineError, match="IPv4"):
        check_supported(exp)


@pytest.mark.parametrize("ip", ["fd00::7", None])
def test_a_pod_without_an_ipv4_address_cannot_be_a_peer(valid_yaml: str, ip: str | None) -> None:
    pods = [*_pods()[:3], pod("db-1", labels={"app": "db"})]
    pods[-1].status.pod_ip = ip
    rig = Rig(pods)
    with pytest.raises(EngineError, match="db-1 has no IPv4 address"):
        rig.engine.inject(_exp(valid_yaml, {**LOSS, "peer": DB}))
    assert rig.litmus.created == []


def _at_api_server(valid_yaml: str, target: Any, **discovery: Any) -> FakeLitmus:
    rig = Rig()
    core = ServicesCoreApi(pods=[target])
    engine = rig.build(
        core, discovery_v1=FakeDiscoveryApi(**discovery), admission_v1=FakeAdmissionApi()
    )
    engine.inject(_exp(valid_yaml, {**LOSS, "percent": 100, "peer": {"apiServer": True}}))
    return rig.litmus


def test_the_api_server_can_be_the_other_end(valid_yaml: str) -> None:
    """Its Service whole, and the addresses behind it with their port."""
    litmus = _at_api_server(valid_yaml, pod("demo-a"))
    (body,) = litmus.created
    assert litmus.env_of(body)["DESTINATION_IPS"] == "10.96.0.1/32,192.0.2.10|6443"


def test_an_api_server_litmus_could_not_match_is_refused(valid_yaml: str) -> None:
    """Litmus only warns about a name it cannot look up, and its IPv6 filters match nothing."""
    named = pod("demo-a")
    named.spec.containers[0].env = [
        SimpleNamespace(name="KUBERNETES_SERVICE_HOST", value="api.example.com")
    ]
    with pytest.raises(EngineError, match=r"IPv4.*api\.example\.com"):
        _at_api_server(valid_yaml, named)
    with pytest.raises(EngineError, match="IPv4"):
        _at_api_server(valid_yaml, pod("demo-a"), slices=[make_slice(["fd00::1"])])


# --- refusals before anything happens -------------------------------------------------


def _refused(rig: Rig, exp: Experiment, match: str) -> None:
    for dry_run in (True, False):
        with pytest.raises(EngineError, match=match):
            rig.engine.inject(exp, dry_run=dry_run)
    assert rig.litmus.created == []
    assert rig.recorded == []


def test_a_missing_experiment_is_named(valid_yaml: str) -> None:
    rig = Rig(installed=("pod-delete",))
    _refused(rig, _exp(valid_yaml, LATENCY), "pod-network-latency.*namespace 'litmus'")


def test_pods_in_litmus_own_namespace_are_refused(valid_yaml: str) -> None:
    _refused(Rig(), _exp(valid_yaml, CPU, namespace="litmus"), "undo")


def test_a_pod_name_litmus_could_not_report_on_is_refused(valid_yaml: str) -> None:
    """Litmus notes each pod in an annotation, whose name holds 63 characters."""
    long = "demo-" + "x" * 60
    _refused(Rig([pod(long)]), _exp(valid_yaml, LATENCY), "63 characters")


def test_host_network_pods_are_refused(valid_yaml: str) -> None:
    rig = Rig([pod("demo-a", host_network=True)])
    _refused(rig, _exp(valid_yaml, LATENCY), "host network")


def test_a_pod_on_both_sides_is_refused(valid_yaml: str) -> None:
    exp = _exp(valid_yaml, {**LATENCY, "peer": {"labelSelector": "app=demo"}})
    _refused(Rig(), exp, "match both")


def test_stress_needs_a_container_name_when_there_is_a_choice(valid_yaml: str) -> None:
    rig = Rig([pod("demo-a", containers={"web": "64Mi", "proxy": "64Mi"})])
    _refused(rig, _exp(valid_yaml, CPU), "fault.container")


def test_memory_stress_without_a_memory_limit_is_refused(valid_yaml: str) -> None:
    _refused(Rig([pod("demo-a", containers={"web": None})]), _exp(valid_yaml, MEMORY), "limit")


@pytest.mark.parametrize("size", ["10MB", "1500KiB", "512B"])
def test_memory_litmus_cannot_express_is_refused(valid_yaml: str, size: str) -> None:
    with pytest.raises(EngineError, match="whole MiB"):
        check_supported(_exp(valid_yaml, {**MEMORY, "size": size}))


@pytest.mark.parametrize("fault", FAULTS, ids=_id)
def test_dry_run_creates_nothing(valid_yaml: str, fault: dict[str, Any]) -> None:
    rig = Rig()
    injection = rig.engine.inject(_exp(valid_yaml, fault), dry_run=True)
    assert injection.dry_run
    assert len(injection.targets) == 1
    assert rig.litmus.created == []
    assert rig.recorded == []


# --- waiting for the fault ------------------------------------------------------------


def test_it_waits_until_litmus_says_every_pod_is_hit(valid_yaml: str) -> None:
    rig = Rig(slow=20)
    injection = rig.engine.inject(_exp(valid_yaml, LATENCY))
    assert rig.clock.now >= 20
    assert injection.details["chaosKind"] == "ChaosEngine"
    assert injection.details["chaosObject"] == rig.body()["metadata"]["name"]
    assert injection.details["namespace"] == LITMUS_NS


def test_a_pod_litmus_did_not_hit_is_an_error_not_a_guess(valid_yaml: str) -> None:
    rig = Rig(never_injected=("demo-a", "demo-b", "demo-c"))
    with pytest.raises(EngineError, match=r"not injected after 180s.*demo-"):
        rig.engine.inject(_exp(valid_yaml, LATENCY))


def test_stress_that_ended_between_two_looks_was_still_injected(valid_yaml: str) -> None:
    """Too much memory gets the container killed at once, and Litmus notes both in a row."""
    rig = Rig()
    create = rig.litmus.create_namespaced_custom_object

    def quick(*args: Any, **kwargs: Any) -> Any:
        body = create(*args, **kwargs)
        name = body["metadata"]["name"]
        rig.litmus.get_namespaced_custom_object(
            "litmuschaos.io", "v1alpha1", LITMUS_NS, "chaosengines", name
        )
        rig.litmus.end(name)
        rig.litmus.engines[name] = body
        return body

    rig.litmus.create_namespaced_custom_object = quick  # type: ignore[method-assign]
    assert rig.engine.inject(_exp(valid_yaml, MEMORY)).targets


def test_the_reason_litmus_gives_reaches_the_error(valid_yaml: str) -> None:
    rig = Rig(error="Specified qdisc kind is unknown")
    with pytest.raises(EngineError, match="Specified qdisc kind is unknown"):
        rig.engine.inject(_exp(valid_yaml, LATENCY))
    assert rig.clock.now < 10
    assert rig.engine.restore(_exp(valid_yaml, LATENCY), None).ok
    assert rig.litmus.engines == {}


def test_a_run_can_be_stopped_while_it_waits(valid_yaml: str) -> None:
    class Stop(Exception):
        pass

    def check() -> None:
        if rig.clock.now > 3:
            raise Stop

    rig = Rig(operator=False)
    rig.engine.set_stop_check(check)
    with pytest.raises(Stop):
        rig.engine.inject(_exp(valid_yaml, LATENCY))
    assert rig.clock.now < 10


# --- taking it back -------------------------------------------------------------------


@pytest.mark.parametrize("fault", [*FAULTS, {**LOSS, "peer": DB}], ids=_id)
def test_halt_then_restore_leaves_nothing_behind(valid_yaml: str, fault: dict[str, Any]) -> None:
    rig = Rig()
    exp = _exp(valid_yaml, fault)
    before = rig.engine.snapshot(exp)
    injection = rig.engine.inject(exp)
    assert "deleted" in rig.engine.halt(injection)
    assert "already" in rig.engine.halt(injection)
    result = rig.engine.restore(exp, before)
    assert result.ok, result.detail
    assert rig.litmus.engines == {}
    assert rig.litmus.results == {}


def test_a_fault_litmus_left_in_a_pod_fails_the_restore(valid_yaml: str) -> None:
    """The engine being gone is not proof: Litmus lets go of it either way."""
    rig = Rig(never_reverted=("demo-a", "demo-b", "demo-c"))
    exp = _exp(valid_yaml, LATENCY)
    (target,) = rig.engine.inject(exp).targets
    result = rig.engine.restore(exp, None)
    assert not result.ok
    assert f"did not confirm that {target} is clean" in result.detail
    assert "deleting" in result.detail
    # Kept: it is the only record of which pod it is.
    assert len(rig.litmus.results) == 1


@pytest.mark.parametrize("replaced", [True, False])
def test_a_fault_goes_with_its_pod(valid_yaml: str, replaced: bool) -> None:
    rig = Rig(never_reverted=("demo-a", "demo-b", "demo-c"))
    exp = _exp(valid_yaml, LATENCY)
    (target,) = rig.engine.inject(exp).targets
    rig.core.pods = [p for p in rig.core.pods if p.metadata.name != target]
    if replaced:  # as a StatefulSet does: the same name, another pod
        rig.core.pods.append(pod(target))
        rig.core.pods[-1].metadata.uid = "another"
    assert rig.engine.restore(exp, None).ok


@pytest.mark.parametrize("fault", [CPU, MEMORY], ids=_id)
def test_stress_goes_with_its_container(valid_yaml: str, fault: dict[str, Any]) -> None:
    """Litmus cannot always tell that the kernel killed the stress, and then says nothing."""
    rig = Rig(never_reverted=("demo-a", "demo-b", "demo-c"))
    exp = _exp(valid_yaml, fault)
    (target,) = rig.engine.inject(exp).targets
    (action,) = rig.recorded
    assert not rig.engine.restore(exp, None).ok
    with pytest.raises(EngineError, match="did not confirm"):
        _undoer(rig)(action)
    for found in rig.core.pods:
        if found.metadata.name == target:
            found.status.container_statuses[0].restart_count += 1
    assert rig.engine.restore(exp, None).ok
    assert rig.litmus.results == {}


@pytest.mark.parametrize("fault", [LATENCY, MEMORY], ids=_id)
def test_recover_knows_what_a_container_restart_ends(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    rig = Rig(never_reverted=("demo-a", "demo-b", "demo-c"))
    rig.engine.inject(_exp(valid_yaml, fault))
    (action,) = rig.recorded
    for found in rig.core.pods:
        found.status.container_statuses[0].restart_count += 1
    if fault is MEMORY:
        assert _undoer(rig)(action)[0] == "undone"
        return
    # A network fault belongs to the pod, and outlives its containers.
    with pytest.raises(EngineError, match="did not confirm"):
        _undoer(rig)(action)


def test_restore_fails_while_litmus_still_holds_the_engine(valid_yaml: str) -> None:
    rig = Rig()
    exp = _exp(valid_yaml, LATENCY)
    rig.engine.inject(exp)
    rig.litmus.operator = False
    result = rig.engine.restore(exp, None)
    assert not result.ok
    assert "still there after" in result.detail
    assert "operator" in result.detail


def test_restore_waits_for_the_killed_container_to_restart(valid_yaml: str) -> None:
    rig = Rig()
    exp = _exp(valid_yaml, KILL)
    (target,) = rig.engine.inject(exp).targets
    for found in rig.core.pods:
        if found.metadata.name == target:
            found.status.container_statuses[0].restart_count = 0
    result = rig.engine.restore(exp, None)
    assert not result.ok
    assert f"has not restarted in {target}" in result.detail


def test_the_undo_steps_are_recorded_before_anything_is_created(valid_yaml: str) -> None:
    rig = Rig()

    def recorder(action: UndoAction) -> None:
        assert rig.litmus.created == []
        rig.recorded.append(action)

    rig.engine.set_undo_recorder(recorder, "run-1")
    rig.engine.inject(_exp(valid_yaml, {**LATENCY, "peer": DB}))
    assert [a.kind for a in rig.recorded] == ["delete-chaos-engine"] * 2
    names = [b["metadata"]["name"] for b in rig.litmus.created]
    assert [a.params["name"] for a in rig.recorded] == names
    for action, name in zip(rig.recorded, names, strict=True):
        assert action.manual == f"kubectl -n litmus delete chaosengines.litmuschaos.io {name}"


def test_nothing_is_created_if_the_ledger_refuses(valid_yaml: str) -> None:
    def recorder(action: UndoAction) -> None:
        raise RuntimeError("no ledger")

    rig = Rig()
    rig.engine.set_undo_recorder(recorder, "run-1")
    with pytest.raises(EngineError, match="ledger"):
        rig.engine.inject(_exp(valid_yaml, LATENCY))
    assert rig.litmus.created == []


def test_restore_deletes_an_engine_whose_create_timed_out(valid_yaml: str) -> None:
    rig = Rig()
    exp = _exp(valid_yaml, LATENCY)
    create = rig.litmus.create_namespaced_custom_object

    def times_out(*args: Any, **kwargs: Any) -> Any:
        create(*args, **kwargs)
        raise TimeoutError("read timed out")

    rig.litmus.create_namespaced_custom_object = times_out  # type: ignore[method-assign]
    with pytest.raises(EngineError, match="timed out"):
        rig.engine.inject(exp)
    assert rig.engine.restore(exp, None).ok
    assert rig.litmus.engines == {}


def test_a_refused_create_leaves_nothing_to_clean_up(valid_yaml: str) -> None:
    rig = Rig()
    exp = _exp(valid_yaml, LATENCY)
    rig.litmus.fail["create-chaosengines"] = FakeApiException(403, "forbidden")
    with pytest.raises(EngineError, match="forbidden"):
        rig.engine.inject(exp)
    rig.litmus.calls.clear()
    assert rig.engine.restore(exp, None).ok
    assert rig.litmus.calls == []


# --- tremor recover -------------------------------------------------------------------


def _undoer(rig: Rig) -> Callable[[UndoAction], tuple[str, str]]:
    return chaos_engine_undoer(rig.core, rig.litmus, sleep=rig.clock.sleep, clock=rig.clock)


def test_recover_ends_the_fault_once(valid_yaml: str) -> None:
    rig = Rig()
    rig.engine.inject(_exp(valid_yaml, LATENCY))
    (action,) = rig.recorded
    assert _undoer(rig)(action)[0] == "undone"
    assert rig.litmus.engines == rig.litmus.results == {}
    assert _undoer(rig)(action)[0] == "already-undone"


def test_recover_fails_if_the_fault_is_still_in_a_pod(valid_yaml: str) -> None:
    rig = Rig(never_reverted=("demo-a", "demo-b", "demo-c"))
    rig.engine.inject(_exp(valid_yaml, LATENCY))
    (action,) = rig.recorded
    for _ in range(2):  # and again, once the engine is gone
        with pytest.raises(EngineError, match="did not confirm"):
            _undoer(rig)(action)


# --- whether the fault lasted ---------------------------------------------------------


@pytest.mark.parametrize("fault", FAULTS, ids=_id)
def test_a_fault_that_lasted_leaves_no_doubt(valid_yaml: str, fault: dict[str, Any]) -> None:
    rig = Rig()
    assert rig.engine.fault_doubt(rig.engine.inject(_exp(valid_yaml, fault))) is None


@pytest.mark.parametrize("fault", LASTING, ids=_id)
def test_a_fault_that_ended_early_is_in_doubt(valid_yaml: str, fault: dict[str, Any]) -> None:
    rig = Rig()
    injection = rig.engine.inject(_exp(valid_yaml, fault))
    (name,) = rig.litmus.engines
    rig.litmus.end(name)
    doubt = rig.engine.fault_doubt(injection)
    assert doubt is not None
    assert injection.targets[0] in doubt


def test_stress_that_got_the_container_killed_did_its_work(valid_yaml: str) -> None:
    """The kernel kills the stress together with the container, so it cannot last."""
    rig = Rig()
    injection = rig.engine.inject(_exp(valid_yaml, MEMORY))
    (name,) = rig.litmus.engines
    rig.litmus.end(name)
    for found in rig.core.pods:
        found.status.container_statuses[0].restart_count += 1
    assert rig.engine.fault_doubt(injection) is None


def test_not_being_able_to_tell_is_a_doubt(valid_yaml: str) -> None:
    rig = Rig()
    injection = rig.engine.inject(_exp(valid_yaml, LATENCY))
    rig.litmus.fail["get-chaosresults"] = RuntimeError("no answer")
    assert "no answer" in (rig.engine.fault_doubt(injection) or "")
