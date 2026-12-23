"""Pod stress and container kill through Chaos Mesh, against a fake controller."""

from __future__ import annotations

import random
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, UndoAction
from tremor.engines.chaos_mesh import ChaosMeshEngine
from tremor.engines.kubernetes import KubernetesEngine
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeCoreV1Api, FakeCustomObjectsApi, FakePolicyApi, make_pod

CPU = {"type": "pod-stress", "stressor": "cpu", "workers": 2, "load": 80}
MEMORY = {"type": "pod-stress", "stressor": "memory", "workers": 2, "size": "64MiB"}
KILL = {"type": "container-kill", "container": "web"}
FAULTS = [CPU, MEMORY, KILL]
IDS = ["cpu", "memory", "kill"]
SIDECAR = {"web": "64Mi", "proxy": "32Mi"}


def _exp(valid_yaml: str, fault: dict[str, Any], **blast: Any) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"].update(blast)
    return parse_experiment(yaml.safe_dump(data))


def _api(**pod: Any) -> FakeCoreV1Api:
    return FakeCoreV1Api(pods=[make_pod(f"demo-{c}", **pod) for c in "abc"])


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


def _body(valid_yaml: str, fault: dict[str, Any], **pod: Any) -> dict[str, Any]:
    custom = FakeCustomObjectsApi(core=_api(**pod))
    _engine(custom).inject(_exp(valid_yaml, fault))
    (body,) = custom.created
    return body


# --- what is asked of Chaos Mesh ----------------------------------------------------


def test_cpu_stress(valid_yaml: str) -> None:
    body = _body(valid_yaml, CPU)
    assert body["kind"] == "StressChaos"
    assert body["metadata"]["namespace"] == "tremor-demo"
    spec = body["spec"]
    assert spec["stressors"] == {"cpu": {"workers": 2, "load": 80}}
    assert spec["containerNames"] == ["web"]
    assert (spec["mode"], spec["value"]) == ("fixed", "1")
    assert spec["selector"] == {
        "namespaces": ["tremor-demo"],
        "labelSelectors": {"app": "demo"},
    }


def test_memory_stress(valid_yaml: str) -> None:
    spec = _body(valid_yaml, MEMORY)["spec"]
    # Chaos Mesh divides the size between the workers, so it is already the total.
    assert spec["stressors"] == {"memory": {"workers": 2, "size": "64MiB"}}


def test_container_kill(valid_yaml: str) -> None:
    body = _body(valid_yaml, KILL, containers=SIDECAR)
    assert body["kind"] == "PodChaos"
    assert body["spec"]["action"] == "container-kill"
    assert body["spec"]["containerNames"] == ["web"]
    assert "gracePeriod" not in body["spec"]
    # A one-off action: Chaos Mesh has nothing to end later.
    assert "duration" not in body["spec"]


@pytest.mark.parametrize("fault", [CPU, MEMORY], ids=IDS[:2])
def test_chaos_mesh_ends_the_stress_itself_if_tremor_dies(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    exp = _exp(valid_yaml, fault)
    seconds = int(_body(valid_yaml, fault)["spec"]["duration"].removesuffix("s"))
    assert exp.duration_seconds + 60 <= seconds <= exp.duration_seconds + 300


# --- the evidence -------------------------------------------------------------------


@pytest.mark.parametrize("fault", FAULTS, ids=IDS)
def test_targets_are_pods_and_the_container_is_named(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    custom = FakeCustomObjectsApi(core=_api())
    injection = _engine(custom).inject(_exp(valid_yaml, fault, maxPods=2))
    assert injection.fault_type == fault["type"]
    assert injection.targets == ["demo-a", "demo-b"]
    assert injection.details["container"] == "web"
    assert injection.details["targetsSource"] == "controller"
    assert len(custom.core.pods) == 3


@pytest.mark.parametrize("fault", FAULTS, ids=IDS)
def test_missing_records_are_an_error_not_a_guess(valid_yaml: str, fault: dict[str, Any]) -> None:
    custom = FakeCustomObjectsApi(core=_api(), report_records=False)
    with pytest.raises(EngineError, match="which pods"):
        _engine(custom).inject(_exp(valid_yaml, fault))
    assert custom.objects == {}


@pytest.mark.parametrize("fault", FAULTS, ids=IDS)
def test_dry_run_creates_nothing(valid_yaml: str, fault: dict[str, Any]) -> None:
    custom = FakeCustomObjectsApi(core=_api())
    injection = _engine(custom).inject(_exp(valid_yaml, fault), dry_run=True)
    assert custom.created == []
    assert len(injection.targets) == 1
    assert injection.details["container"] == "web"


# --- refusals ------------------------------------------------------------------------


def _refused(valid_yaml: str, api: FakeCoreV1Api, fault: dict[str, Any], match: str) -> None:
    for dry_run in (True, False):
        custom = FakeCustomObjectsApi(core=api)
        with pytest.raises(EngineError, match=match):
            _engine(custom).inject(_exp(valid_yaml, fault), dry_run=dry_run)
        assert custom.created == []


@pytest.mark.parametrize("fault", FAULTS, ids=IDS)
def test_no_running_target_is_refused(valid_yaml: str, fault: dict[str, Any]) -> None:
    _refused(valid_yaml, FakeCoreV1Api(pods=[]), fault, "no running pods")


@pytest.mark.parametrize("fault", [CPU, MEMORY], ids=IDS[:2])
def test_stress_needs_a_container_name_when_there_is_a_choice(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    """Chaos Mesh would take the first, which an injected sidecar may have become."""
    _refused(valid_yaml, _api(containers=SIDECAR), fault, "fault.container.*web, proxy")
    spec = _body(valid_yaml, {**fault, "container": "proxy"}, containers=SIDECAR)["spec"]
    assert spec["containerNames"] == ["proxy"]


def test_pods_whose_only_containers_differ_need_a_name(valid_yaml: str) -> None:
    api = _api()
    api.pods.append(make_pod("demo-z", containers={"other": "64Mi"}))
    _refused(valid_yaml, api, CPU, "fault.container")


@pytest.mark.parametrize("fault", FAULTS, ids=IDS)
def test_every_pod_chaos_mesh_could_pick_must_have_the_container(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    api = _api()
    api.pods.append(make_pod("demo-z", containers={"other": "64Mi"}))
    _refused(valid_yaml, api, {**fault, "container": "web"}, "demo-z has no container 'web'")


def test_memory_stress_without_a_memory_limit_is_refused(valid_yaml: str) -> None:
    """Nothing would hold it to the pod, so it could starve the whole node."""
    api = _api()
    api.pods.append(make_pod("demo-z", containers={"web": None}))
    _refused(valid_yaml, api, MEMORY, "demo-z.*memory limit")
    # CPU is shared out by the kernel, so a missing limit only costs the neighbours speed.
    custom = FakeCustomObjectsApi(core=api)
    _engine(custom).inject(_exp(valid_yaml, CPU))


def test_a_limit_on_the_whole_pod_is_enough_for_memory_stress(valid_yaml: str) -> None:
    api = _api(containers={"web": None})
    for pod in api.pods:
        pod.spec.resources = SimpleNamespace(limits={"memory": "128Mi"})
    _engine(FakeCustomObjectsApi(core=api)).inject(_exp(valid_yaml, MEMORY))


def test_killing_a_container_that_would_not_come_back_is_refused(valid_yaml: str) -> None:
    _refused(valid_yaml, _api(restart_policy="Never"), KILL, "demo-a.*restartPolicy")
    api = _api()
    api.pods[0].spec.containers[0].restart_policy = "Never"
    _refused(valid_yaml, api, KILL, "demo-a.*restartPolicy")


@pytest.mark.parametrize("fault", FAULTS, ids=IDS)
def test_the_native_engine_refuses_and_points_at_chaos_mesh(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    api = _api()
    for dry_run in (True, False):
        with pytest.raises(EngineError, match=f"{fault['type']}.*--engine chaos-mesh"):
            KubernetesEngine(core_v1=api).inject(_exp(valid_yaml, fault), dry_run=dry_run)
    assert api.deleted == []


# --- undo ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fault", "kind", "effect"),
    [
        (CPU, "StressChaos", "removes the fault"),
        (MEMORY, "StressChaos", "removes the fault"),
        (KILL, "PodChaos", "kubelet restarts"),
    ],
    ids=IDS,
)
def test_halt_then_restore_removes_the_object(
    valid_yaml: str, fault: dict[str, Any], kind: str, effect: str
) -> None:
    custom = FakeCustomObjectsApi(core=_api(), delete_delay_gets=2)
    engine = _engine(custom)
    exp = _exp(valid_yaml, fault)
    before = engine.snapshot(exp)
    note = engine.halt(engine.inject(exp))
    assert kind in note
    assert effect in note
    assert engine.restore(exp, before).ok
    assert custom.objects == {}


@pytest.mark.parametrize(
    ("fault", "kind"), [(CPU, "StressChaos"), (KILL, "PodChaos")], ids=["stress", "kill"]
)
def test_the_undo_step_is_recorded_first(valid_yaml: str, fault: dict[str, Any], kind: str) -> None:
    custom = FakeCustomObjectsApi(core=_api())
    engine = _engine(custom)
    seen: list[UndoAction] = []

    def record(action: UndoAction) -> None:
        assert custom.created == []
        seen.append(action)

    engine.set_undo_recorder(record, "run-1")
    engine.inject(_exp(valid_yaml, fault))
    (action,) = seen
    assert action.kind == "delete-chaos-object"
    assert action.params["kind"] == kind
    assert f"delete {kind.lower()}.chaos-mesh.org" in action.manual


def test_restore_waits_for_the_killed_container_to_restart(valid_yaml: str) -> None:
    """A pod can still read as ready just after the kill, so ready is not proof enough."""
    custom = FakeCustomObjectsApi(core=_api(), restart_containers=False)
    engine = _engine(custom)
    exp = _exp(valid_yaml, KILL)
    before = engine.snapshot(exp)
    engine.inject(exp)
    result = engine.restore(exp, before)
    assert not result.ok
    assert "container 'web' has not restarted in demo-" in result.detail
    assert result.waited_seconds >= exp.restore.timeout_seconds


def test_restore_accepts_a_restarted_container_or_a_replaced_pod(valid_yaml: str) -> None:
    custom = FakeCustomObjectsApi(core=_api())
    engine = _engine(custom)
    exp = _exp(valid_yaml, KILL)
    before = engine.snapshot(exp)
    engine.inject(exp)
    assert engine.restore(exp, before).ok

    custom = FakeCustomObjectsApi(core=_api(), restart_containers=False)
    engine = _engine(custom)
    before = engine.snapshot(exp)
    (hit,) = engine.inject(exp).targets
    custom.core.pods = [p for p in custom.core.pods if p.metadata.name != hit]
    custom.core.pods.append(make_pod("demo-new"))
    assert engine.restore(exp, before).ok
