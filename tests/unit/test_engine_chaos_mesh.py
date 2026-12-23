from __future__ import annotations

import random
from typing import Any

import pytest

from tremor.engines.base import EngineError
from tremor.engines.chaos_mesh import ChaosMeshEngine, parse_equality_selector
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
from .test_schema_targeting import DEMO, _exp
from .workload_fakes import FakeAppsApi, make_workload


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml)


def _engine(
    api: FakeCoreV1Api, custom: FakeCustomObjectsApi, clock: FakeClock | None = None
) -> ChaosMeshEngine:
    clock = clock or FakeClock()
    return ChaosMeshEngine(
        core_v1=api,
        custom_objects=custom,
        policy_v1=FakePolicyApi(),
        rng=random.Random(3),
        sleep=clock.sleep,
        clock=clock,
        ready_timeout=10,
    )


def _pods(n: int = 3) -> FakeCoreV1Api:
    return FakeCoreV1Api(pods=[make_pod(f"demo-{c}") for c in "abcdefg"[:n]])


# --- selector parsing -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("app=demo", {"app": "demo"}),
        ("app==demo", {"app": "demo"}),
        ("app=demo, tier=web", {"app": "demo", "tier": "web"}),
    ],
)
def test_equality_selectors_parse(text: str, expected: dict[str, str]) -> None:
    assert parse_equality_selector(text) == expected


@pytest.mark.parametrize("text", ["app in (a,b)", "app!=demo", "app", "!app", "app notin (x)"])
def test_non_equality_selectors_rejected(text: str) -> None:
    with pytest.raises(EngineError, match="selector"):
        parse_equality_selector(text)


# --- injection ---------------------------------------------------------------------


def test_creates_pod_kill_object_scoped_to_blast_radius(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)

    injection = _engine(api, custom).inject(experiment)

    (body,) = custom.created
    assert body["apiVersion"] == "chaos-mesh.org/v1alpha1"
    assert body["kind"] == "PodChaos"
    spec = body["spec"]
    assert spec["action"] == "pod-kill"
    assert spec["mode"] == "fixed"
    assert spec["value"] == "1"
    assert spec["gracePeriod"] == 0
    assert spec["selector"] == {
        "namespaces": ["tremor-demo"],
        "labelSelectors": {"app": "demo"},
    }
    assert body["metadata"]["namespace"] == "tremor-demo"
    assert body["metadata"]["name"].startswith("tremor-demo-survives-pod-loss-")
    assert body["metadata"]["labels"]["tremor.dev/experiment"] == "demo-survives-pod-loss"
    assert injection.engine == "chaos-mesh"
    assert injection.fault_type == "pod-delete"
    assert len(injection.targets) == 1
    assert len(api.pods) == 2
    assert injection.details["chaosObject"] == body["metadata"]["name"]


def test_targets_come_from_controller_records(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)

    injection = _engine(api, custom).inject(experiment)

    killed = {"demo-a", "demo-b", "demo-c"} - {p.metadata.name for p in api.pods}
    assert set(injection.targets) == killed


def test_targets_fall_back_to_pod_diff_when_no_records(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api, report_records=False)

    injection = _engine(api, custom).inject(experiment)

    killed = {"demo-a", "demo-b", "demo-c"} - {p.metadata.name for p in api.pods}
    assert set(injection.targets) == killed
    assert len(injection.targets) == 1


def test_waits_for_injection_condition(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api, final_condition=None)
    clock = FakeClock()

    with pytest.raises(EngineError, match="not injected"):
        _engine(api, custom, clock).inject(experiment)

    assert clock.now >= 10
    # The half-created object is cleaned up rather than left behind.
    assert custom.objects == {}


def test_no_eligible_pods_is_an_error_and_creates_nothing(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("pending", phase="Pending")])
    custom = FakeCustomObjectsApi(core=api)

    with pytest.raises(EngineError, match="no running pods"):
        _engine(api, custom).inject(experiment)
    assert custom.created == []


def test_dry_run_selects_but_creates_nothing(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)

    injection = _engine(api, custom).inject(experiment, dry_run=True)

    assert custom.created == []
    assert len(api.pods) == 3
    assert injection.dry_run
    assert len(injection.targets) == 1


def test_create_failure_wrapped_as_engine_error(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api, fail_create=FakeApiException(404, "no CRD"))

    with pytest.raises(EngineError, match="Chaos Mesh"):
        _engine(api, custom).inject(experiment)


def test_unsupported_selector_fails_before_creating(experiment: Experiment) -> None:
    exp = experiment.model_copy(
        update={
            "blast_radius": experiment.blast_radius.model_copy(
                update={"label_selector": "app in (demo,other)"}
            )
        }
    )
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)

    with pytest.raises(EngineError, match="selector"):
        _engine(api, custom).inject(exp)
    assert custom.created == []


def test_api_calls_carry_request_timeout(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)
    engine = ChaosMeshEngine(
        core_v1=api,
        custom_objects=custom,
        policy_v1=FakePolicyApi(),
        request_timeout=4.5,
        sleep=FakeClock().sleep,
        clock=FakeClock(),
    )

    engine.inject(experiment)

    assert custom.kwargs_seen
    assert all(kw.get("_request_timeout") == 4.5 for kw in custom.kwargs_seen)


# --- halt and restore ----------------------------------------------------------------


def test_halt_deletes_the_chaos_object(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)
    engine = _engine(api, custom)
    injection = engine.inject(experiment)

    note = engine.halt(injection)

    assert custom.objects == {}
    assert "deleted" in note


def test_halt_is_idempotent(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)
    engine = _engine(api, custom)
    injection = engine.inject(experiment)

    engine.halt(injection)
    assert "already" in engine.halt(injection)


def test_restore_cleans_up_then_waits_for_ready_pods(experiment: Experiment) -> None:
    api = FakeCoreV1Api(
        pods=[],
        list_script=[
            [make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-c")],  # before snapshot
            [make_pod("demo-a"), make_pod("demo-b")],  # pre-inject listing
            [make_pod("demo-a"), make_pod("demo-b")],  # post-inject listing
            [make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-d", ready=False)],
            [make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-d")],
        ],
    )
    custom = FakeCustomObjectsApi(core=api)
    custom.core.pods = [make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-c")]
    engine = _engine(api, custom)
    before = engine.snapshot(experiment)
    engine.inject(experiment)

    result = engine.restore(experiment, before)

    assert custom.objects == {}
    assert result.ok
    assert "3/3" in result.detail


def test_restore_without_injection_is_safe(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)
    engine = _engine(api, custom)
    before = engine.snapshot(experiment)

    assert engine.restore(experiment, before).ok


def test_snapshot_matches_native_engine(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api)
    native = KubernetesEngine(core_v1=api).snapshot(experiment)
    other = _engine(api, custom).snapshot(experiment)
    assert (native.pods, native.ready) == (other.pods, other.ready)


# --- deletion is asynchronous (finalizers) ----------------------------------------------


def test_restore_waits_for_the_object_to_finish_deleting(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api, delete_delay_gets=3)
    clock = FakeClock()
    engine = _engine(api, custom, clock)
    before = engine.snapshot(experiment)
    engine.inject(experiment)
    api.pods.append(make_pod("demo-replacement"))
    started = clock.now

    result = engine.restore(experiment, before)

    assert result.ok
    assert custom.objects == {}
    assert clock.now > started


def test_restore_fails_if_the_object_never_goes_away(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api, delete_delay_gets=None)
    engine = _engine(api, custom)
    before = engine.snapshot(experiment)
    engine.inject(experiment)
    api.pods.append(make_pod("demo-replacement"))

    result = engine.restore(experiment, before)

    assert not result.ok
    assert "still" in result.detail
    assert "PodChaos" in result.detail


def test_restore_after_halt_still_confirms_deletion(experiment: Experiment) -> None:
    api = _pods()
    custom = FakeCustomObjectsApi(core=api, delete_delay_gets=2)
    engine = _engine(api, custom)
    before = engine.snapshot(experiment)
    injection = engine.inject(experiment)
    engine.halt(injection)
    api.pods.append(make_pod("demo-replacement"))

    result = engine.restore(experiment, before)

    assert result.ok
    assert custom.objects == {}


# --- richer targeting ----------------------------------------------------------------


def _spec(valid_yaml: str, radius: dict[str, Any], *pods: Any, **changes: Any) -> dict[str, Any]:
    api = FakeCoreV1Api(pods=list(pods), match_labels=True)
    apps = FakeAppsApi(core=api)
    apps.add("deployment", make_workload(replicas=4))
    custom = FakeCustomObjectsApi(core=api)
    engine = ChaosMeshEngine(api, custom, random.Random(3), apps_v1=apps, policy_v1=FakePolicyApi())
    engine.inject(_exp(valid_yaml, radius, **changes))
    (body,) = custom.created
    spec: dict[str, Any] = body["spec"]
    return spec


def test_a_share_is_sent_as_the_number_of_pods_it_came_to(valid_yaml: str) -> None:
    spec = _spec(valid_yaml, {"percent": 50, "maxPods": None})
    assert (spec["mode"], spec["value"]) == ("fixed", "2")


def test_exclusions_and_workloads_become_expressions(valid_yaml: str) -> None:
    kept = make_pod("kept", labels={"app": "demo", "tier": "canary"})
    spec = _spec(valid_yaml, {"excludeLabels": ["tier=canary", "keep"]}, kept)
    not_canary = {"key": "tier", "operator": "NotIn", "values": ["canary"]}
    not_kept = {"key": "keep", "operator": "DoesNotExist"}
    assert spec["selector"] == {
        "namespaces": ["tremor-demo"],
        "labelSelectors": {"app": "demo"},
        "expressionSelectors": [not_canary, not_kept],
    }
    radius = {"labelSelector": None, "workloadRef": DEMO, "excludeLabels": ["keep"]}
    assert _spec(valid_yaml, radius)["selector"] == {
        "namespaces": ["tremor-demo"],
        "expressionSelectors": [{"key": "app", "operator": "In", "values": ["demo"]}, not_kept],
    }


def test_an_excluded_pod_is_not_touched_as_a_peer_either(valid_yaml: str) -> None:
    db = [make_pod(f"db-{n}", labels={"app": "db"}) for n in range(2)]
    kept = make_pod("db-kept", labels={"app": "db", "keep": "yes"})
    fault = {"type": "network-latency", "latency": "1s", "peer": {"labelSelector": "app=db"}}
    spec = _spec(valid_yaml, {"excludeLabels": ["keep"]}, *db, kept, fault=fault)
    assert spec["target"]["value"] == "2"
    assert spec["target"]["selector"]["expressionSelectors"] == [
        {"key": "keep", "operator": "DoesNotExist"}
    ]
