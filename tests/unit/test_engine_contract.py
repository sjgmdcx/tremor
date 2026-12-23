"""Behaviour every engine must have, whatever tool injects the fault.

Add a new engine to ``ENGINES`` and it must pass all of these.
"""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest

from tremor.engines.base import Engine, EngineError, RestoreResult, TargetSnapshot
from tremor.engines.chaos_mesh import ChaosMeshEngine
from tremor.engines.kubernetes import KubernetesEngine
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeCoreV1Api, FakeCustomObjectsApi, FakePolicyApi, make_pod

Factory = Callable[[FakeCoreV1Api], Engine]


def _native(api: FakeCoreV1Api) -> Engine:
    clock = FakeClock()
    return KubernetesEngine(
        core_v1=api, rng=random.Random(1), policy_v1=FakePolicyApi(), sleep=clock.sleep, clock=clock
    )


def _chaos_mesh(api: FakeCoreV1Api) -> Engine:
    clock = FakeClock()
    return ChaosMeshEngine(
        core_v1=api,
        custom_objects=FakeCustomObjectsApi(core=api),
        policy_v1=FakePolicyApi(),
        rng=random.Random(1),
        sleep=clock.sleep,
        clock=clock,
        ready_timeout=5,
    )


ENGINES = [
    pytest.param(_native, id="kubernetes"),
    pytest.param(_chaos_mesh, id="chaos-mesh"),
]


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml)


def _api() -> FakeCoreV1Api:
    return FakeCoreV1Api(pods=[make_pod(f"demo-{c}") for c in "abc"])


@pytest.mark.parametrize("factory", ENGINES)
def test_has_a_name(factory: Factory) -> None:
    assert factory(_api()).name


@pytest.mark.parametrize("factory", ENGINES)
def test_snapshot_lists_pods_and_ready(factory: Factory, experiment: Experiment) -> None:
    snap = factory(_api()).snapshot(experiment)
    assert isinstance(snap, TargetSnapshot)
    assert snap.pods == ["demo-a", "demo-b", "demo-c"]
    assert snap.ready == snap.pods


@pytest.mark.parametrize("factory", ENGINES)
def test_inject_respects_blast_radius(factory: Factory, experiment: Experiment) -> None:
    api = _api()
    injection = factory(api).inject(experiment)
    assert 1 <= len(injection.targets) <= experiment.blast_radius.max_pods
    assert set(injection.targets) <= {"demo-a", "demo-b", "demo-c"}
    assert injection.engine
    assert injection.fault_type == experiment.fault.type
    assert not injection.dry_run
    assert len(api.pods) == 3 - len(injection.targets)


@pytest.mark.parametrize("factory", ENGINES)
def test_dry_run_changes_nothing(factory: Factory, experiment: Experiment) -> None:
    api = _api()
    injection = factory(api).inject(experiment, dry_run=True)
    assert injection.dry_run
    assert len(injection.targets) == 1
    assert len(api.pods) == 3


@pytest.mark.parametrize("factory", ENGINES)
def test_inject_with_no_targets_raises_engine_error(
    factory: Factory, experiment: Experiment
) -> None:
    with pytest.raises(EngineError):
        factory(FakeCoreV1Api(pods=[])).inject(experiment)


@pytest.mark.parametrize("factory", ENGINES)
def test_halt_returns_a_note_and_is_repeatable(factory: Factory, experiment: Experiment) -> None:
    engine = factory(_api())
    injection = engine.inject(experiment)
    assert isinstance(engine.halt(injection), str)
    assert isinstance(engine.halt(injection), str)


@pytest.mark.parametrize("factory", ENGINES)
def test_restore_returns_a_result_without_raising(factory: Factory, experiment: Experiment) -> None:
    api = _api()
    engine = factory(api)
    before = engine.snapshot(experiment)
    engine.inject(experiment)
    api.pods.append(make_pod("demo-replacement"))

    result = engine.restore(experiment, before)

    assert isinstance(result, RestoreResult)
    assert result.ok


@pytest.mark.parametrize("factory", ENGINES)
def test_pod_engines_refuse_node_faults(factory: Factory, valid_yaml: str) -> None:
    import yaml

    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": "node-cordon"}
    data["nodes"] = {"names": ["worker-1"]}
    node_experiment = parse_experiment(yaml.safe_dump(data))
    api = _api()
    with pytest.raises(EngineError, match="node-cordon"):
        factory(api).inject(node_experiment)
    assert len(api.pods) == 3
