"""Scale-down and rollout restart: the checks before the change, the change and its undo."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, RecordsUndo, UndoAction
from tremor.engines.workloads import WorkloadEngine, replicas_undoer
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeApiException, FakeClock, make_pod
from .workload_fakes import FakeAppsApi, FakeAutoscalingApi, SelectingCoreApi, make_workload

KINDS = [
    pytest.param("Deployment", "deployment", id="deployment"),
    pytest.param("StatefulSet", "stateful_set", id="statefulset"),
]


@dataclass
class World:
    engine: WorkloadEngine
    core: SelectingCoreApi
    apps: FakeAppsApi
    hpas: FakeAutoscalingApi
    clock: FakeClock
    recorded: list[UndoAction]

    def replicas(self, kind: str = "deployment") -> int:
        return int(self.apps.workloads[(kind, "demo")]["spec"]["replicas"])


def _world(kind: str = "deployment", **spec: Any) -> World:
    core = SelectingCoreApi(pods=[])
    apps = FakeAppsApi(core=core)
    apps.add(kind, make_workload(**spec))
    hpas, clock = FakeAutoscalingApi(), FakeClock()
    engine = WorkloadEngine(core, apps, hpas, sleep=clock.sleep, clock=clock)
    recorded: list[UndoAction] = []
    engine.set_undo_recorder(recorded.append, "run0001")
    return World(engine, core, apps, hpas, clock, recorded)


def _exp(
    valid_yaml: str, fault: dict[str, Any], *, max_pods: int = 3, selector: str = "app=demo"
) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"].update(maxPods=max_pods, labelSelector=selector)
    data["restore"] = {"timeoutSeconds": 30}
    return parse_experiment(yaml.safe_dump(data))


def _scale(valid_yaml: str, replicas: int = 0, kind: str = "Deployment", **kw: Any) -> Experiment:
    workload = {"kind": kind, "name": "demo"}
    fault = {"type": "scale-down", "workload": workload, "replicas": replicas}
    return _exp(valid_yaml, fault, **kw)


# --- scale-down -----------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "key"), KINDS)
def test_scale_down_then_restore(valid_yaml: str, kind: str, key: str) -> None:
    w = _world(key)
    exp = _scale(valid_yaml, 1, kind)
    before = w.engine.snapshot(exp)
    injection = w.engine.inject(exp)

    assert w.replicas(key) == 1
    assert injection.targets == [f"{kind.lower()}/demo"]
    assert injection.details == {"replicasBefore": 3, "replicasDuring": 1}

    result = w.engine.restore(exp, before)
    assert result.ok, result.detail
    assert w.replicas(key) == 3
    # Only the scale subresource is written, so the fault needs no right to change pods.
    assert {what for what, _ in w.apps.patches} == {f"{key}-scale/demo"}


def test_scale_down_dry_run_checks_but_changes_nothing(valid_yaml: str) -> None:
    w = _world()
    injection = w.engine.inject(_scale(valid_yaml), dry_run=True)
    assert injection.dry_run
    assert injection.targets == ["deployment/demo"]
    assert w.apps.patches == []
    assert w.recorded == []


def test_the_undo_is_recorded_before_the_scale_down(valid_yaml: str) -> None:
    w = _world()
    assert isinstance(w.engine, RecordsUndo)
    seen: list[int] = []

    def record(action: UndoAction) -> None:
        seen.append(w.replicas())
        w.recorded.append(action)

    w.engine.set_undo_recorder(record, "run0001")
    w.engine.inject(_scale(valid_yaml))
    (action,) = w.recorded
    assert seen == [3]
    assert action.kind == "restore-replicas"
    assert action.params == {
        "namespace": "tremor-demo",
        "kind": "Deployment",
        "name": "demo",
        "uid": "uid-demo",
        "replicas": "3",
        "replicasDuring": "0",
    }
    assert action.manual == "kubectl -n tremor-demo scale deployment/demo --replicas=3"


def test_nothing_is_scaled_if_the_ledger_refuses(valid_yaml: str) -> None:
    w = _world()

    def refuse(action: UndoAction) -> None:
        raise RuntimeError("ledger unavailable")

    w.engine.set_undo_recorder(refuse, "run0001")
    with pytest.raises(EngineError, match="ledger"):
        w.engine.inject(_scale(valid_yaml))
    assert w.apps.patches == []


def _with_hpa(w: World) -> None:
    w.hpas.targets.append(("Deployment", "demo"))


def _unready(w: World) -> None:
    w.apps.workloads[("deployment", "demo")]["status"] = {
        "observedGeneration": 1,
        "replicas": 3,
        "readyReplicas": 2,
    }


def _stale_status(w: World) -> None:
    w.apps.workloads[("deployment", "demo")]["status"] = {
        "observedGeneration": 0,
        "replicas": 3,
        "readyReplicas": 3,
    }


@pytest.mark.parametrize(
    ("setup", "replicas", "max_pods", "selector", "message"),
    [
        pytest.param(None, 0, 2, "app=demo", "maxPods", id="more pods than the blast radius"),
        pytest.param(None, 3, 3, "app=demo", "would not lose", id="no change"),
        pytest.param(None, 5, 3, "app=demo", "would not lose", id="scale up"),
        pytest.param(None, 0, 3, "app=other", "outside the blast radius", id="other pods"),
        pytest.param(_with_hpa, 0, 3, "app=demo", "HorizontalPodAutoscaler", id="autoscaled"),
        pytest.param(_unready, 0, 3, "app=demo", "not settled", id="unhealthy"),
        pytest.param(_stale_status, 0, 3, "app=demo", "not settled", id="mid-change"),
    ],
)
def test_scale_down_refusals_change_nothing(
    valid_yaml: str,
    setup: Callable[[World], None] | None,
    replicas: int,
    max_pods: int,
    selector: str,
    message: str,
) -> None:
    w = _world()
    w.core.pods.append(make_pod("other-0", labels={"app": "other"}))
    if setup is not None:
        setup(w)
    exp = _scale(valid_yaml, replicas, max_pods=max_pods, selector=selector)
    for dry_run in (True, False):
        with pytest.raises(EngineError, match=message):
            w.engine.inject(exp, dry_run=dry_run)
    assert w.apps.patches == []
    assert w.recorded == []


def test_an_autoscaler_on_another_workload_is_no_obstacle(valid_yaml: str) -> None:
    w = _world()
    w.hpas.targets += [("StatefulSet", "demo"), ("Deployment", "other")]
    w.engine.inject(_scale(valid_yaml))
    assert w.replicas() == 0


def test_a_missing_workload_is_an_engine_error(valid_yaml: str) -> None:
    w = _world("stateful_set")
    with pytest.raises(EngineError, match=r"deployment/demo.*not found"):
        w.engine.inject(_scale(valid_yaml))


def test_scale_down_refuses_a_statefulset_that_deletes_its_volumes(valid_yaml: str) -> None:
    w = _world("stateful_set", persistentVolumeClaimRetentionPolicy={"whenScaled": "Delete"})
    with pytest.raises(EngineError, match="volume claims"):
        w.engine.inject(_scale(valid_yaml, kind="StatefulSet"))
    assert w.apps.patches == []


def test_restore_undoes_a_scale_down_whose_response_was_lost(valid_yaml: str) -> None:
    w = _world()
    exp = _scale(valid_yaml)
    before = w.engine.snapshot(exp)
    w.apps.lose_response = True
    with pytest.raises(EngineError, match="timed out"):
        w.engine.inject(exp)
    w.apps.lose_response = False
    assert w.replicas() == 0
    assert w.engine.restore(exp, before).ok
    assert w.replicas() == 3


def test_restore_retries_through_api_errors(valid_yaml: str) -> None:
    w = _world()
    exp = _scale(valid_yaml)
    before = w.engine.snapshot(exp)
    w.engine.inject(exp)
    w.apps.patch_errors = [FakeApiException(409, "conflict"), RuntimeError("apiserver restarting")]
    assert w.engine.restore(exp, before).ok
    assert w.replicas() == 3


def test_restore_that_cannot_scale_back_says_what_to_run(valid_yaml: str) -> None:
    w = _world()
    exp = _scale(valid_yaml)
    before = w.engine.snapshot(exp)
    w.engine.inject(exp)
    w.apps.patch_errors = [FakeApiException(403, "forbidden") for _ in range(100)]
    result = w.engine.restore(exp, before)
    assert not result.ok
    assert "forbidden" in result.detail
    assert result.manual_actions == ["kubectl -n tremor-demo scale deployment/demo --replicas=3"]
    assert w.clock.now >= 30


def test_restore_reports_pods_that_do_not_come_back(valid_yaml: str) -> None:
    w = _world()
    exp = _scale(valid_yaml)
    before = w.engine.snapshot(exp)
    w.engine.inject(exp)
    w.core.list_script = [[make_pod("demo-0")]]
    result = w.engine.restore(exp, before)
    assert not result.ok
    assert "1/3 pods ready" in result.detail
    assert w.replicas() == 3


def test_restore_leaves_someone_elses_replica_count_alone(valid_yaml: str) -> None:
    w = _world()
    exp = _scale(valid_yaml)
    before = w.engine.snapshot(exp)
    w.engine.inject(exp)
    w.apps._patch("deployment", "demo", {"spec": {"replicas": 5}}, "someone-else")
    result = w.engine.restore(exp, before)
    assert result.ok
    assert "5 replicas" in result.detail
    assert w.replicas() == 5


def test_halt_scales_back_at_once_and_is_repeatable(valid_yaml: str) -> None:
    w = _world()
    injection = w.engine.inject(_scale(valid_yaml))
    assert "3 replicas" in w.engine.halt(injection)
    assert w.replicas() == 3
    assert isinstance(w.engine.halt(injection), str)


# --- scale-down recovery, from another process -------------------------------------------


def _scaled(valid_yaml: str) -> tuple[World, UndoAction]:
    w = _world()
    w.engine.inject(_scale(valid_yaml))
    return w, w.recorded[0]


def test_replicas_undoer_scales_back_once(valid_yaml: str) -> None:
    w, action = _scaled(valid_yaml)
    undo = replicas_undoer(w.apps)
    assert undo(action)[0] == "undone"
    assert w.replicas() == 3
    assert undo(action)[0] == "already-undone"


def test_replicas_undoer_retries_a_conflict(valid_yaml: str) -> None:
    w, action = _scaled(valid_yaml)
    w.apps.patch_errors = [FakeApiException(409, "conflict")]
    assert replicas_undoer(w.apps)(action)[0] == "undone"


def test_replicas_undoer_leaves_other_changes_alone(valid_yaml: str) -> None:
    w, action = _scaled(valid_yaml)
    undo = replicas_undoer(w.apps)
    w.apps._patch("deployment", "demo", {"spec": {"replicas": 2}}, "someone-else")
    assert undo(action)[0] == "left-alone"
    assert w.replicas() == 2

    recreated = make_workload(replicas=0)
    recreated["metadata"]["uid"] = "another"
    w.apps.workloads[("deployment", "demo")] = recreated
    assert undo(action)[0] == "left-alone"
    assert w.replicas() == 0

    del w.apps.workloads[("deployment", "demo")]
    assert undo(action)[0] == "left-alone"


def test_replicas_undoer_raises_when_refused(valid_yaml: str) -> None:
    w, action = _scaled(valid_yaml)
    w.apps.patch_errors = [FakeApiException(403, "forbidden")]
    with pytest.raises(EngineError, match="forbidden"):
        replicas_undoer(w.apps)(action)
