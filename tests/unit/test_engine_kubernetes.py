from __future__ import annotations

import random
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from tremor.engines.base import Engine, EngineError
from tremor.engines.kubernetes import KubernetesEngine
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeCoreV1Api, FakePolicyApi, make_pod


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml)


def _engine(api: FakeCoreV1Api, seed: int = 7) -> KubernetesEngine:
    return KubernetesEngine(core_v1=api, rng=random.Random(seed), policy_v1=FakePolicyApi())


def test_satisfies_engine_protocol() -> None:
    engine: Engine = _engine(FakeCoreV1Api(pods=[]))
    assert engine.name == "kubernetes"


def test_deletes_at_most_max_pods_in_namespace_and_selector(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-c")])

    injection = _engine(api).inject(experiment)

    assert api.list_calls == [("tremor-demo", "app=demo")]
    assert len(api.deleted) == 1
    namespace, name, grace = api.deleted[0]
    assert namespace == "tremor-demo"
    assert grace == 0
    assert injection.targets == [name]
    assert injection.engine == "kubernetes"
    assert injection.fault_type == "pod-delete"
    assert not injection.dry_run


def test_skips_pods_not_running_or_already_terminating(experiment: Experiment) -> None:
    api = FakeCoreV1Api(
        pods=[
            make_pod("pending", phase="Pending"),
            make_pod("dying", terminating=True),
            make_pod("healthy"),
        ]
    )

    injection = _engine(api).inject(experiment)

    assert injection.targets == ["healthy"]


def test_no_eligible_pods_is_an_error(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("pending", phase="Pending")])

    with pytest.raises(EngineError, match="no running pods"):
        _engine(api).inject(experiment)
    assert api.deleted == []


def test_dry_run_selects_but_does_not_delete(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("demo-a"), make_pod("demo-b")])

    injection = _engine(api).inject(experiment, dry_run=True)

    assert api.deleted == []
    assert len(injection.targets) == 1
    assert injection.dry_run


def test_selection_is_reproducible_with_seed(experiment: Experiment) -> None:
    pods = [make_pod(f"demo-{i}") for i in range(10)]
    first = _engine(FakeCoreV1Api(pods=list(pods)), seed=42).inject(experiment, dry_run=True)
    second = _engine(FakeCoreV1Api(pods=list(pods)), seed=42).inject(experiment, dry_run=True)
    assert first.targets == second.targets


def test_api_failure_wrapped_as_engine_error(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("demo-a")], fail_delete=True)

    with pytest.raises(EngineError, match="apiserver said no"):
        _engine(api).inject(experiment)


def test_snapshot_reports_ready_pods(experiment: Experiment) -> None:
    api = FakeCoreV1Api(
        pods=[
            make_pod("demo-a"),
            make_pod("demo-b", ready=False),
            make_pod("dying", terminating=True),
        ]
    )

    snap = _engine(api).snapshot(experiment)

    assert snap.pods == ["demo-a", "demo-b", "dying"]
    assert snap.ready == ["demo-a"]


def test_halt_is_a_recorded_no_op_for_pod_deletion(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("demo-a")])
    engine = _engine(api)
    injection = engine.inject(experiment)

    note = engine.halt(injection)

    assert "controller" in note


# --- restore and API timeouts --------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _timed_engine(api: FakeCoreV1Api, clock: _Clock) -> KubernetesEngine:
    return KubernetesEngine(
        core_v1=api,
        rng=random.Random(1),
        policy_v1=FakePolicyApi(),
        request_timeout=7.5,
        sleep=clock.sleep,
        clock=clock,
    )


def test_request_timeout_passed_to_every_api_call(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("demo-a")])
    engine = _timed_engine(api, _Clock())

    engine.inject(experiment)

    assert api.kwargs_seen
    assert all(kw.get("_request_timeout") == 7.5 for kw in api.kwargs_seen)


def test_api_timeout_on_list_is_engine_error(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[], list_error=TimeoutError("read timed out"))

    with pytest.raises(EngineError, match="timed out"):
        _timed_engine(api, _Clock()).snapshot(experiment)


def test_restore_waits_until_ready_count_recovers(experiment: Experiment) -> None:
    full = [make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-c")]
    api = FakeCoreV1Api(
        pods=[],
        list_script=[
            full,  # before snapshot
            [make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-d", ready=False)],
            [make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-d", ready=False)],
            [make_pod("demo-a"), make_pod("demo-b"), make_pod("demo-d")],
        ],
    )
    clock = _Clock()
    engine = _timed_engine(api, clock)
    before = engine.snapshot(experiment)

    result = engine.restore(experiment, before)

    assert result.ok
    assert "3/3" in result.detail
    assert result.waited_seconds == pytest.approx(clock.now)
    assert clock.now > 0


def test_restore_times_out(experiment: Experiment) -> None:
    api = FakeCoreV1Api(
        pods=[],
        list_script=[
            [make_pod("demo-a"), make_pod("demo-b")],
            [make_pod("demo-a"), make_pod("demo-c", ready=False)],
        ],
    )
    clock = _Clock()
    engine = _timed_engine(api, clock)
    before = engine.snapshot(experiment)

    result = engine.restore(experiment, before)

    assert not result.ok
    assert "1/2" in result.detail
    assert clock.now >= experiment.restore.timeout_seconds


def test_restore_survives_transient_api_timeouts(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("demo-a")])
    clock = _Clock()
    engine = _timed_engine(api, clock)
    before = engine.snapshot(experiment)
    api.list_error = TimeoutError("read timed out")

    calls = {"n": 0}
    original_sleep = clock.sleep

    def heal_after_two(seconds: float) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            api.list_error = None
        original_sleep(seconds)

    engine._sleep = heal_after_two

    result = engine.restore(experiment, before)

    assert result.ok


def test_restore_without_baseline_requires_one_ready_pod(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[make_pod("demo-a")])
    result = _timed_engine(api, _Clock()).restore(experiment, None)
    assert result.ok


def _named_pod(name: str) -> SimpleNamespace:
    pod = make_pod(name, owner=("ReplicaSet", "demo-7d9f"))
    pod.metadata.uid = f"uid-{name}"
    pod.spec.node_name = "worker-1"
    return pod


def test_every_kill_is_recorded(valid_yaml: str) -> None:
    exp = parse_experiment(valid_yaml.replace("maxPods: 1", "maxPods: 2"))
    api = FakeCoreV1Api(pods=[_named_pod("demo-a"), _named_pod("demo-b")])

    kills = _engine(api).inject(exp).details["kills"]

    assert [(k["pod"], k["uid"], k["node"], k["owner"]) for k in kills] == [
        ("demo-a", "uid-demo-a", "worker-1", "replicaset/demo-7d9f"),
        ("demo-b", "uid-demo-b", "worker-1", "replicaset/demo-7d9f"),
    ]
    assert all(datetime.fromisoformat(k["at"]).tzinfo is not None for k in kills)


def test_a_dry_run_records_no_kill(experiment: Experiment) -> None:
    api = FakeCoreV1Api(pods=[_named_pod("demo-a")])
    engine = _engine(api)
    assert "kills" not in engine.inject(experiment, dry_run=True).details
    assert engine.injected_so_far() is None


@pytest.mark.parametrize("error", [RuntimeError("apiserver said no"), KeyboardInterrupt()])
def test_kills_before_a_failure_are_kept(valid_yaml: str, error: BaseException) -> None:
    class SecondFails(FakeCoreV1Api):
        def delete_namespaced_pod(self, *args: Any, **kw: Any) -> Any:
            if self.deleted:
                raise error
            return super().delete_namespaced_pod(*args, **kw)

    exp = parse_experiment(valid_yaml.replace("maxPods: 1", "maxPods: 2"))
    engine = _engine(SecondFails(pods=[_named_pod("demo-a"), _named_pod("demo-b")]))

    with pytest.raises((EngineError, KeyboardInterrupt)):
        engine.inject(exp)

    so_far = engine.injected_so_far()
    assert so_far is not None
    assert so_far.targets == ["demo-a"]
    assert [k["pod"] for k in so_far.details["kills"]] == ["demo-a"]
