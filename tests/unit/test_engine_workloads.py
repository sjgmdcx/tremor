"""Scale-down and rollout restart: the checks before the change, the change and its undo."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, RecordsUndo, UndoAction
from tremor.engines.workloads import (
    RESTART_ANNOTATION,
    WorkloadEngine,
    replicas_undoer,
    restart_undoer,
)
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeApiException, FakeClock, FakePolicyApi, make_budget, make_pod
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
    budgets: FakePolicyApi
    clock: FakeClock
    recorded: list[UndoAction]

    def replicas(self, kind: str = "deployment") -> int:
        return int(self.apps.workloads[(kind, "demo")]["spec"]["replicas"])


def _world(kind: str = "deployment", **spec: Any) -> World:
    core = SelectingCoreApi(pods=[])
    apps = FakeAppsApi(core=core)
    apps.add(kind, make_workload(**spec))
    hpas, budgets, clock = FakeAutoscalingApi(), FakePolicyApi(), FakeClock()
    engine = WorkloadEngine(core, apps, hpas, budgets, sleep=clock.sleep, clock=clock)
    recorded: list[UndoAction] = []
    engine.set_undo_recorder(recorded.append, "run0001")
    return World(engine, core, apps, hpas, budgets, clock, recorded)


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


# --- rollout restart ----------------------------------------------------------------------


def _restart(valid_yaml: str, kind: str = "Deployment", **kw: Any) -> Experiment:
    fault = {"type": "rollout-restart", "workload": {"kind": kind, "name": "demo"}}
    return _exp(valid_yaml, fault, **kw)


def _stamp(w: World, kind: str = "deployment") -> str | None:
    template = w.apps.workloads[(kind, "demo")]["spec"]["template"]
    found = (template["metadata"].get("annotations") or {}).get(RESTART_ANNOTATION)
    return None if found is None else str(found)


@pytest.mark.parametrize(("kind", "key"), KINDS)
def test_restart_changes_only_the_restart_annotation(valid_yaml: str, kind: str, key: str) -> None:
    w = _world(key)
    exp = _restart(valid_yaml, kind)
    before = w.engine.snapshot(exp)
    injection = w.engine.inject(exp)

    stamp = _stamp(w, key)
    assert stamp is not None
    ((what, body),) = w.apps.patches
    assert what == f"{key}/demo"
    assert body["spec"] == {"template": {"metadata": {"annotations": {RESTART_ANNOTATION: stamp}}}}
    assert injection.targets == [f"{kind.lower()}/demo"]
    assert injection.details == {"replicas": 3, "restartedAt": stamp}

    result = w.engine.restore(exp, before)
    assert result.ok, result.detail
    # A finished restart is not undone: that would only restart every pod again.
    assert _stamp(w, key) == stamp


def test_restart_dry_run_changes_nothing(valid_yaml: str) -> None:
    w = _world()
    assert w.engine.inject(_restart(valid_yaml), dry_run=True).dry_run
    assert w.apps.patches == []
    assert w.recorded == []


def test_the_undo_is_recorded_before_the_restart(valid_yaml: str) -> None:
    w = _world()
    seen: list[str | None] = []

    def record(action: UndoAction) -> None:
        seen.append(_stamp(w))
        w.recorded.append(action)

    w.engine.set_undo_recorder(record, "run0001")
    w.engine.inject(_restart(valid_yaml))
    (action,) = w.recorded
    assert seen == [None]
    assert action.kind == "undo-restart"
    assert action.params == {
        "namespace": "tremor-demo",
        "kind": "Deployment",
        "name": "demo",
        "uid": "uid-demo",
        "restartedAt": _stamp(w),
    }
    assert action.manual == "kubectl -n tremor-demo rollout undo deployment/demo"


@pytest.mark.parametrize(
    ("kind", "spec", "max_pods", "message"),
    [
        ("Deployment", {}, 2, "maxPods"),
        ("Deployment", {"paused": True}, 3, "paused"),
        ("Deployment", {"replicas": 0}, 3, "no replicas"),
        ("StatefulSet", {"updateStrategy": {"type": "OnDelete"}}, 3, "OnDelete"),
        (
            "StatefulSet",
            {"updateStrategy": {"type": "RollingUpdate", "rollingUpdate": {"partition": 1}}},
            3,
            "partition",
        ),
    ],
)
def test_restart_refusals_change_nothing(
    valid_yaml: str, kind: str, spec: dict[str, Any], max_pods: int, message: str
) -> None:
    w = _world({"Deployment": "deployment", "StatefulSet": "stateful_set"}[kind], **spec)
    for dry_run in (True, False):
        with pytest.raises(EngineError, match=message):
            w.engine.inject(_restart(valid_yaml, kind, max_pods=max_pods), dry_run=dry_run)
    assert w.apps.patches == []
    assert w.recorded == []


def test_restart_does_not_mind_an_autoscaler(valid_yaml: str) -> None:
    w = _world()
    w.hpas.targets.append(("Deployment", "demo"))
    w.engine.inject(_restart(valid_yaml))
    assert _stamp(w) is not None


def test_a_restart_that_never_finishes_is_rolled_back_and_not_called_restored(
    valid_yaml: str,
) -> None:
    """The service may have held, but a rollout that hangs must not pass as success."""
    w = _world()
    w.apps.stuck = True
    exp = _restart(valid_yaml)
    before = w.engine.snapshot(exp)
    w.engine.inject(exp)
    result = w.engine.restore(exp, before)
    assert not result.ok
    assert "did not finish" in result.detail
    assert _stamp(w) is None
    assert result.manual_actions == []


def test_a_stuck_statefulset_needs_a_person_to_delete_the_broken_pod(valid_yaml: str) -> None:
    w = _world("stateful_set")
    w.apps.stuck = True
    exp = _restart(valid_yaml, "StatefulSet")
    before = w.engine.snapshot(exp)
    w.engine.inject(exp)
    result = w.engine.restore(exp, before)
    assert not result.ok
    (step,) = result.manual_actions
    assert "delete" in step
    assert "statefulset/demo" in step


def test_halt_rolls_back_an_unfinished_restart_then_restore_succeeds(valid_yaml: str) -> None:
    w = _world()
    w.apps.stuck = True
    exp = _restart(valid_yaml)
    before = w.engine.snapshot(exp)
    injection = w.engine.inject(exp)
    assert "previous pod template" in w.engine.halt(injection)
    assert _stamp(w) is None
    assert w.engine.restore(exp, before).ok


def test_halt_leaves_a_finished_restart(valid_yaml: str) -> None:
    w = _world()
    injection = w.engine.inject(_restart(valid_yaml))
    assert "finished" in w.engine.halt(injection)
    assert _stamp(w) is not None


def test_restore_rolls_back_a_restart_whose_response_was_lost(valid_yaml: str) -> None:
    w = _world()
    w.apps.stuck = True
    exp = _restart(valid_yaml)
    before = w.engine.snapshot(exp)
    w.apps.lose_response = True
    with pytest.raises(EngineError, match="timed out"):
        w.engine.inject(exp)
    w.apps.lose_response = False
    assert w.engine.restore(exp, before).ok
    assert _stamp(w) is None


def test_undoing_a_restart_puts_back_the_earlier_restart_annotation(valid_yaml: str) -> None:
    """Otherwise the template would match no earlier revision and every pod would restart."""
    earlier = "2026-01-02T03:04:05Z"
    template = {"metadata": {"labels": {}, "annotations": {RESTART_ANNOTATION: earlier}}}
    w = _world(template=template)
    w.apps.stuck = True
    w.engine.inject(_restart(valid_yaml))
    assert _stamp(w) != earlier
    assert w.recorded[0].params["previous"] == earlier
    assert restart_undoer(w.apps)(w.recorded[0])[0] == "undone"
    assert _stamp(w) == earlier


def test_restart_undoer_outcomes(valid_yaml: str) -> None:
    w = _world()
    w.apps.stuck = True
    w.engine.inject(_restart(valid_yaml))
    undo, action = restart_undoer(w.apps), w.recorded[0]
    assert undo(action)[0] == "undone"
    assert undo(action)[0] == "already-undone"

    # Someone restarted it again since: theirs to finish.
    w.apps._patch(
        "deployment",
        "demo",
        {
            "spec": {
                "template": {
                    "metadata": {"annotations": {RESTART_ANNOTATION: "2027-01-01T00:00:00Z"}}
                }
            }
        },
        "someone-else",
    )
    assert undo(action)[0] == "left-alone"

    finished = _world()
    finished.engine.inject(_restart(valid_yaml))
    assert restart_undoer(finished.apps)(finished.recorded[0])[0] == "already-undone"
    assert _stamp(finished) is not None


# --- blast radius and budgets ------------------------------------------------------------


def _with_radius(exp: Experiment, **radius: Any) -> Experiment:
    data = exp.model_dump(by_alias=True, mode="json")
    data["blastRadius"].update(radius)
    return Experiment.model_validate(data)


def _restart(valid_yaml: str, kind: str = "Deployment", **kw: Any) -> Experiment:
    fault = {"type": "rollout-restart", "workload": {"kind": kind, "name": "demo"}}
    return _exp(valid_yaml, fault, **kw)


def test_a_workload_ref_covers_the_faults_own_workload(valid_yaml: str) -> None:
    w = _world()
    own = {"labelSelector": None, "workloadRef": {"kind": "Deployment", "name": "demo"}}
    w.engine.inject(_with_radius(_scale(valid_yaml), **own))
    assert w.replicas() == 0


def test_a_workload_with_an_excluded_pod_is_left_alone(valid_yaml: str) -> None:
    w = _world()
    with pytest.raises(EngineError, match="outside the blast radius"):
        w.engine.inject(_with_radius(_scale(valid_yaml), excludeLabels=["app=demo"]))
    assert w.replicas() == 3


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_scale_down_past_the_budget_is_refused(valid_yaml: str, dry_run: bool) -> None:
    w = _world()
    w.budgets.budgets = [make_budget(allowed=1)]
    with pytest.raises(EngineError, match=r"could take down 2 pods.*allows 1"):
        w.engine.inject(_scale(valid_yaml, 1), dry_run=dry_run)
    assert (w.replicas(), w.recorded) == (3, [])
    w.engine.inject(_with_radius(_scale(valid_yaml, 1), podDisruptionBudgets="ignore"))
    assert w.replicas() == 1


def test_a_scale_down_within_the_budget_records_it(valid_yaml: str) -> None:
    w = _world()
    w.budgets.budgets = [make_budget(allowed=1)]
    assert w.engine.inject(_scale(valid_yaml, 2)).details["disruptionsAllowed"] == {"demo": 1}


@pytest.mark.parametrize(
    ("kind", "spec", "down"),
    [
        # Kubernetes' default for a Deployment is 25%, rounded down: 0 of 3, 2 of 8.
        ("deployment", {}, 0),
        ("deployment", {"replicas": 8}, 2),
        ("deployment", {"strategy": {"type": "Recreate"}}, 3),
        ("deployment", {"strategy": {"rollingUpdate": {"maxUnavailable": 2}}}, 2),
        ("deployment", {"strategy": {"rollingUpdate": {"maxUnavailable": "67%"}}}, 2),
        # With neither room to add nor to remove, the controller removes one.
        ("deployment", {"strategy": {"rollingUpdate": {"maxUnavailable": 0, "maxSurge": 0}}}, 1),
        ("stateful_set", {}, 1),
        ("stateful_set", {"updateStrategy": {"rollingUpdate": {"maxUnavailable": "34%"}}}, 2),
    ],
)
def test_a_restart_is_judged_by_how_many_pods_its_strategy_takes_down(
    valid_yaml: str, kind: str, spec: dict[str, Any], down: int
) -> None:
    exp = _restart(valid_yaml, dict((k, v) for v, k in [p.values for p in KINDS])[kind], max_pods=8)
    w = _world(kind, **spec)
    w.budgets.budgets = [make_budget(allowed=down)]
    w.engine.inject(exp, dry_run=True)
    if down:
        w.budgets.budgets = [make_budget(allowed=down - 1)]
        with pytest.raises(EngineError, match=f"could take down {down} pod"):
            w.engine.inject(exp, dry_run=True)
