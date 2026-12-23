"""Network faults through Chaos Mesh NetworkChaos, against a fake controller."""

from __future__ import annotations

import random
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, UndoAction
from tremor.engines.chaos_mesh import ChaosMeshEngine, check_supported
from tremor.engines.kubernetes import KubernetesEngine
from tremor.schema import Experiment, parse_experiment

from .fakes import (
    FakeApiException,
    FakeClock,
    FakeCoreV1Api,
    FakeCustomObjectsApi,
    FakePolicyApi,
    make_pod,
)

LATENCY = {"type": "network-latency", "latency": "200ms"}
FAULTS = [
    LATENCY,
    {"type": "network-loss", "percent": 30},
    {"type": "network-partition"},
    {"type": "network-bandwidth", "rate": "1mbit"},
]
DB = {"labelSelector": "app=db"}


def _exp(valid_yaml: str, fault: dict[str, Any], **blast: Any) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"].update(blast)
    return parse_experiment(yaml.safe_dump(data))


def _api(**kw: Any) -> FakeCoreV1Api:
    demo = [make_pod(f"demo-{c}") for c in "abc"]
    db = [make_pod(f"db-{n}", labels={"app": "db"}) for n in range(2)]
    return FakeCoreV1Api(pods=[*demo, *db], match_labels=True, **kw)


def _engine(custom: FakeCustomObjectsApi) -> ChaosMeshEngine:
    clock = FakeClock()
    return ChaosMeshEngine(
        core_v1=custom.core,
        custom_objects=custom,
        policy_v1=FakePolicyApi(),
        rng=random.Random(3),
        sleep=clock.sleep,
        clock=clock,
        ready_timeout=10,
    )


def _spec(valid_yaml: str, fault: dict[str, Any]) -> dict[str, Any]:
    custom = FakeCustomObjectsApi(core=_api())
    _engine(custom).inject(_exp(valid_yaml, fault))
    (body,) = custom.created
    assert body["kind"] == "NetworkChaos"
    assert body["metadata"]["namespace"] == "tremor-demo"
    spec: dict[str, Any] = body["spec"]
    return spec


# --- what is asked of Chaos Mesh ----------------------------------------------------


def test_latency(valid_yaml: str) -> None:
    spec = _spec(valid_yaml, {**LATENCY, "jitter": "50ms"})
    assert spec["action"] == "delay"
    assert spec["delay"] == {"latency": "200ms", "jitter": "50ms"}
    assert spec["mode"] == "fixed"
    assert spec["value"] == "1"
    assert spec["selector"] == {
        "namespaces": ["tremor-demo"],
        "labelSelectors": {"app": "demo"},
    }


def test_loss(valid_yaml: str) -> None:
    spec = _spec(valid_yaml, {"type": "network-loss", "percent": 12.5})
    assert spec["action"] == "loss"
    assert spec["loss"] == {"loss": "12.5"}


def test_bandwidth_sizes_its_buffers_from_the_rate(valid_yaml: str) -> None:
    slow = _spec(valid_yaml, {"type": "network-bandwidth", "rate": "1mbit"})
    assert slow["action"] == "bandwidth"
    assert slow["bandwidth"]["rate"] == "1mbit"
    # Room for a few packets, and at most about half a second of queue.
    assert slow["bandwidth"]["buffer"] == 10_000
    assert slow["bandwidth"]["limit"] == 60_000

    fast = _spec(valid_yaml, {"type": "network-bandwidth", "rate": "10gbit"})
    # A burst smaller than one timer tick of traffic would cap the rate below what was asked.
    assert fast["bandwidth"]["buffer"] >= 1_250_000_000 // 100
    assert fast["bandwidth"]["limit"] < 2**32


def test_partition_without_a_peer_cuts_both_directions(valid_yaml: str) -> None:
    spec = _spec(valid_yaml, {"type": "network-partition"})
    assert spec["action"] == "partition"
    assert spec["direction"] == "both"
    assert "target" not in spec
    assert "externalTargets" not in spec


@pytest.mark.parametrize("fault", FAULTS[:2] + FAULTS[3:], ids=lambda f: f["type"])
def test_shaping_without_a_peer_applies_to_what_the_pods_send(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    assert _spec(valid_yaml, fault)["direction"] == "to"


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f["type"])
def test_peer_pods_are_shaped_at_both_ends(valid_yaml: str, fault: dict[str, Any]) -> None:
    """Traffic through a Service leaves with the Service's address, so only the peer's
    replies can be matched. Shaping one end would silently do nothing."""
    spec = _spec(valid_yaml, {**fault, "peer": DB})
    assert spec["direction"] == "both"
    assert spec["target"] == {
        "mode": "fixed",
        "value": "2",
        "selector": {"namespaces": ["tremor-demo"], "labelSelectors": {"app": "db"}},
    }


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f["type"])
def test_address_ranges(valid_yaml: str, fault: dict[str, Any]) -> None:
    spec = _spec(valid_yaml, {**fault, "peer": {"cidrs": ["203.0.113.0/24"]}})
    assert spec["externalTargets"] == ["203.0.113.0/24"]
    assert "target" not in spec
    # Chaos Mesh cannot shape traffic arriving from an outside address.
    assert spec["direction"] == ("both" if fault["type"] == "network-partition" else "to")


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f["type"])
def test_chaos_mesh_ends_the_fault_itself_if_tremor_dies(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    exp = _exp(valid_yaml, fault)
    seconds = int(_spec(valid_yaml, fault)["duration"].removesuffix("s"))
    # Later than the run needs, so it never cuts a healthy run short.
    assert exp.duration_seconds + 60 <= seconds <= exp.duration_seconds + 300


# --- the evidence -------------------------------------------------------------------


def test_targets_and_peers_are_reported_apart(valid_yaml: str) -> None:
    custom = FakeCustomObjectsApi(core=_api())
    injection = _engine(custom).inject(_exp(valid_yaml, {**LATENCY, "peer": DB}, maxPods=2))
    assert injection.fault_type == "network-latency"
    assert injection.targets == ["demo-a", "demo-b"]
    assert injection.details["peers"] == ["db-0", "db-1"]
    assert injection.details["chaosObject"] == custom.created[0]["metadata"]["name"]
    assert injection.details["chaosKind"] == "NetworkChaos"
    assert len(custom.core.pods) == 5


def test_missing_records_are_an_error_not_a_guess(valid_yaml: str) -> None:
    """A network fault leaves no trace in the pod list, so there is nothing to compare."""
    custom = FakeCustomObjectsApi(core=_api(), report_records=False)
    with pytest.raises(EngineError, match="which pods"):
        _engine(custom).inject(_exp(valid_yaml, LATENCY))
    assert custom.objects == {}


def test_dry_run_creates_nothing(valid_yaml: str) -> None:
    custom = FakeCustomObjectsApi(core=_api())
    injection = _engine(custom).inject(_exp(valid_yaml, {**LATENCY, "peer": DB}), dry_run=True)
    assert custom.created == []
    assert injection.dry_run
    assert len(injection.targets) == 1
    assert injection.details["peers"] == ["db-0", "db-1"]


def test_the_controllers_reason_reaches_the_error(valid_yaml: str) -> None:
    events = [
        {"type": "Succeeded", "message": ""},
        {"type": "Failed", "message": "Specified qdisc kind is unknown"},
    ]
    custom = FakeCustomObjectsApi(core=_api(), final_condition=None, record_events=events)
    with pytest.raises(EngineError, match="qdisc kind is unknown"):
        _engine(custom).inject(_exp(valid_yaml, LATENCY))
    assert custom.objects == {}


# --- refusals ------------------------------------------------------------------------


def _refused(valid_yaml: str, api: FakeCoreV1Api, fault: dict[str, Any], match: str) -> None:
    for dry_run in (True, False):
        custom = FakeCustomObjectsApi(core=api)
        with pytest.raises(EngineError, match=match):
            _engine(custom).inject(_exp(valid_yaml, fault), dry_run=dry_run)
        assert custom.created == []


def test_no_running_target_is_refused(valid_yaml: str) -> None:
    _refused(valid_yaml, FakeCoreV1Api(pods=[]), LATENCY, "no running pods")


def test_no_running_peer_is_refused(valid_yaml: str) -> None:
    api = FakeCoreV1Api(pods=[make_pod("demo-a")], match_labels=True)
    _refused(valid_yaml, api, {**LATENCY, "peer": DB}, "no running pods match peer")


def test_more_peers_than_allowed_is_refused(valid_yaml: str) -> None:
    _refused(valid_yaml, _api(), {**LATENCY, "peer": {**DB, "maxPods": 1}}, "2 pods match peer")


def test_a_pod_on_both_sides_is_refused(valid_yaml: str) -> None:
    api = _api()
    api.pods.append(make_pod("both", labels={"app": "demo", "tier": "db"}))
    _refused(valid_yaml, api, {**LATENCY, "peer": {"labelSelector": "tier=db"}}, "both")


def test_host_network_pods_are_refused(valid_yaml: str) -> None:
    """Their network is the node's, so the fault would hit everything on it."""
    api = _api()
    api.pods.append(make_pod("demo-host", host_network=True))
    _refused(valid_yaml, api, LATENCY, "demo-host.*host network")

    api = _api()
    api.pods.append(make_pod("db-host", labels={"app": "db"}, host_network=True))
    _refused(valid_yaml, api, {**LATENCY, "peer": DB}, "db-host.*host network")


def test_unsupported_selectors_are_found_without_a_cluster(valid_yaml: str) -> None:
    check_supported(_exp(valid_yaml, {**LATENCY, "peer": DB}))
    with pytest.raises(EngineError, match="selector"):
        check_supported(_exp(valid_yaml, LATENCY, labelSelector="app in (a,b)"))
    with pytest.raises(EngineError, match="selector"):
        check_supported(_exp(valid_yaml, {**LATENCY, "peer": {"labelSelector": "app!=db"}}))


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f["type"])
def test_the_native_engine_refuses_and_points_at_chaos_mesh(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    api = _api()
    for dry_run in (True, False):
        with pytest.raises(EngineError, match=f"{fault['type']}.*--engine chaos-mesh"):
            KubernetesEngine(core_v1=api).inject(_exp(valid_yaml, fault), dry_run=dry_run)
    assert api.deleted == []


# --- undo ------------------------------------------------------------------------------


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f["type"])
def test_halt_then_restore_removes_the_fault(valid_yaml: str, fault: dict[str, Any]) -> None:
    custom = FakeCustomObjectsApi(core=_api(), delete_delay_gets=2)
    engine = _engine(custom)
    exp = _exp(valid_yaml, fault)
    before = engine.snapshot(exp)
    note = engine.halt(engine.inject(exp))
    assert "NetworkChaos" in note
    assert "killed" not in note
    assert engine.restore(exp, before).ok
    assert custom.objects == {}


def test_restore_fails_while_chaos_mesh_still_holds_the_fault(valid_yaml: str) -> None:
    custom = FakeCustomObjectsApi(core=_api(), delete_delay_gets=None)
    engine = _engine(custom)
    exp = _exp(valid_yaml, LATENCY)
    before = engine.snapshot(exp)
    engine.inject(exp)
    result = engine.restore(exp, before)
    assert not result.ok
    assert "NetworkChaos" in result.detail


def test_the_undo_step_is_recorded_first(valid_yaml: str) -> None:
    custom = FakeCustomObjectsApi(core=_api())
    engine = _engine(custom)
    seen: list[UndoAction] = []

    def record(action: UndoAction) -> None:
        assert custom.created == []
        seen.append(action)

    engine.set_undo_recorder(record, "run-1")
    engine.inject(_exp(valid_yaml, LATENCY))
    (action,) = seen
    assert action.kind == "delete-chaos-object"
    assert action.params["plural"] == "networkchaos"
    assert action.params["kind"] == "NetworkChaos"
    assert "delete networkchaos.chaos-mesh.org" in action.manual


def test_restore_deletes_an_object_whose_create_timed_out(valid_yaml: str) -> None:
    """The API server may have stored it even though the answer never came."""
    custom = FakeCustomObjectsApi(
        core=_api(), fail_create=TimeoutError("read timed out"), create_then_fail=True
    )
    engine = _engine(custom)
    exp = _exp(valid_yaml, LATENCY)
    before = engine.snapshot(exp)
    with pytest.raises(EngineError, match="timed out"):
        engine.inject(exp)
    assert custom.objects
    assert engine.restore(exp, before).ok
    assert custom.objects == {}


def test_a_refused_create_leaves_nothing_to_clean_up(valid_yaml: str) -> None:
    custom = FakeCustomObjectsApi(core=_api(), fail_create=FakeApiException(403, "forbidden"))
    engine = _engine(custom)
    exp = _exp(valid_yaml, LATENCY)
    before = engine.snapshot(exp)
    with pytest.raises(EngineError, match="forbidden"):
        engine.inject(exp)
    custom.kwargs_seen.clear()
    assert engine.restore(exp, before).ok
    assert custom.kwargs_seen == []
