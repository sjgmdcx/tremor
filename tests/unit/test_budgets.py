"""Refusing a run that would take down more pods than a PodDisruptionBudget allows."""

from __future__ import annotations

import random
from typing import Any

import pytest
import yaml

from tremor.engines.base import Engine, EngineError
from tremor.engines.chaos_mesh import ChaosMeshEngine
from tremor.engines.kubernetes import KubernetesEngine
from tremor.schema import Experiment, parse_experiment

from .fakes import (
    FakeApiException,
    FakeClock,
    FakeCoreV1Api,
    FakeCustomObjectsApi,
    FakePolicyApi,
    make_budget,
    make_pod,
)

DELETE = {"type": "pod-delete"}


class World:
    def __init__(self, name: str, policy: Any, pods: int = 4) -> None:
        self.core = FakeCoreV1Api(
            pods=[
                make_pod(f"demo-{i}", labels={"app": "demo", "half": str(i % 2)})
                for i in range(pods)
            ],
            match_labels=True,
        )
        self.custom = FakeCustomObjectsApi(core=self.core)
        self.clock = FakeClock()
        kw: dict[str, Any] = {
            "policy_v1": policy,
            "sleep": self.clock.sleep,
            "clock": self.clock,
        }
        self.engine: Engine = (
            KubernetesEngine(self.core, random.Random(1), **kw)
            if name == "kubernetes"
            else ChaosMeshEngine(self.core, self.custom, random.Random(1), **kw)
        )

    @property
    def untouched(self) -> bool:
        return not self.core.deleted and not self.custom.created


def _exp(valid_yaml: str, fault: dict[str, Any], **radius: Any) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"].update(radius)
    return parse_experiment(yaml.safe_dump(data))


BOTH = pytest.mark.parametrize("engine", ["kubernetes", "chaos-mesh"])


@BOTH
@pytest.mark.parametrize("dry_run", [True, False])
def test_more_pods_than_the_budget_allows_is_refused(
    valid_yaml: str, engine: str, dry_run: bool
) -> None:
    w = World(engine, FakePolicyApi([make_budget(allowed=1)]))
    with pytest.raises(EngineError, match=r"could take down 2 pods.*'demo'.*allows 1") as refused:
        w.engine.inject(_exp(valid_yaml, DELETE, maxPods=2), dry_run=dry_run)
    assert "podDisruptionBudgets: ignore" in str(refused.value)
    assert w.untouched


@BOTH
def test_a_run_within_the_budget_goes_ahead_and_records_it(valid_yaml: str, engine: str) -> None:
    w = World(engine, FakePolicyApi([make_budget(allowed=2)]))
    injection = w.engine.inject(_exp(valid_yaml, DELETE, maxPods=2))
    assert len(injection.targets) == 2
    assert injection.details["disruptionsAllowed"] == {"demo": 2}


@BOTH
def test_ignore_does_not_even_read_the_budgets(valid_yaml: str, engine: str) -> None:
    policy = FakePolicyApi([make_budget(allowed=0)])
    w = World(engine, policy)
    w.engine.inject(_exp(valid_yaml, DELETE, maxPods=2, podDisruptionBudgets="ignore"))
    assert not w.untouched
    assert policy.calls == []


def test_a_share_is_held_to_the_budget_too(valid_yaml: str) -> None:
    w = World("kubernetes", FakePolicyApi([make_budget(allowed=1)]))
    with pytest.raises(EngineError, match="could take down 2 pods"):
        w.engine.inject(_exp(valid_yaml, DELETE, percent=50, maxPods=10))


@pytest.mark.parametrize(
    "budget",
    [
        make_budget(allowed=0, labels={"app": "other"}),
        make_budget(allowed=0, labels={}, expressions=[("app", "NotIn", ["demo"])]),
    ],
)
def test_budgets_on_other_pods_do_not_matter(valid_yaml: str, budget: Any) -> None:
    w = World("kubernetes", FakePolicyApi([budget]))
    assert "disruptionsAllowed" not in w.engine.inject(_exp(valid_yaml, DELETE)).details


def test_an_empty_selector_covers_every_pod_and_none_covers_no_pod(valid_yaml: str) -> None:
    everything = make_budget(allowed=0, labels={})
    with pytest.raises(EngineError, match="allows 0"):
        World("kubernetes", FakePolicyApi([everything])).engine.inject(_exp(valid_yaml, DELETE))
    nothing = make_budget(allowed=0)
    nothing.spec.selector = None
    World("kubernetes", FakePolicyApi([nothing])).engine.inject(_exp(valid_yaml, DELETE))


@BOTH
def test_a_budget_on_some_of_the_pods_is_judged_by_the_worst_pick(
    valid_yaml: str, engine: str
) -> None:
    """Targets are picked at random, so an answer that depended on the pick could change
    between the dry run and the run."""
    half = {"app": "demo", "half": "0"}
    w = World(engine, FakePolicyApi([make_budget(allowed=1, labels=half)]))
    with pytest.raises(EngineError, match="could take down 2 pods"):
        w.engine.inject(_exp(valid_yaml, DELETE, maxPods=3))
    w = World(engine, FakePolicyApi([make_budget(allowed=2, labels=half)]))
    w.engine.inject(_exp(valid_yaml, DELETE, maxPods=4))


@pytest.mark.parametrize(
    "stale", [make_budget(current=False), make_budget(allowed=0)], ids=["old status", "used up"]
)
def test_a_budgets_controller_gets_a_moment_to_catch_up(valid_yaml: str, stale: Any) -> None:
    policy = FakePolicyApi(script=[[stale], [stale], [make_budget(allowed=1)]])
    w = World("kubernetes", policy)
    w.engine.inject(_exp(valid_yaml, DELETE))
    assert len(policy.calls) == 3


def test_a_status_that_stays_out_of_date_is_refused(valid_yaml: str) -> None:
    w = World("kubernetes", FakePolicyApi([make_budget(allowed=5, current=False)]))
    with pytest.raises(EngineError, match=r"'demo'.*out of date"):
        w.engine.inject(_exp(valid_yaml, DELETE))
    assert w.untouched


@BOTH
def test_budgets_that_cannot_be_read_stop_the_run(valid_yaml: str, engine: str) -> None:
    w = World(engine, FakePolicyApi(error=FakeApiException(403, "Forbidden")))
    with pytest.raises(EngineError, match="listing PodDisruptionBudgets in 'tremor-demo' failed"):
        w.engine.inject(_exp(valid_yaml, DELETE))
    assert w.untouched


def test_an_engine_built_without_the_policy_api_refuses(valid_yaml: str) -> None:
    w = World("kubernetes", None)
    with pytest.raises(EngineError, match="cannot check PodDisruptionBudgets"):
        w.engine.inject(_exp(valid_yaml, DELETE))


@pytest.mark.parametrize(
    ("fault", "checked"),
    [
        ({"type": "container-kill", "container": "web"}, True),
        ({"type": "network-partition"}, True),
        ({"type": "network-loss", "percent": 100}, True),
        ({"type": "network-loss", "percent": 20}, False),
        ({"type": "network-partition", "peer": {"cidrs": ["203.0.113.0/24"]}}, False),
        ({"type": "network-latency", "latency": "200ms"}, False),
        ({"type": "pod-stress", "stressor": "cpu", "workers": 1, "load": 50}, False),
    ],
)
def test_only_faults_that_take_pods_down_are_held_to_budgets(
    valid_yaml: str, fault: dict[str, Any], checked: bool
) -> None:
    """A slow pod still counts as healthy. One that is cut off fails its readiness probe."""
    w = World("chaos-mesh", FakePolicyApi([make_budget(allowed=0)]))
    exp = _exp(valid_yaml, fault)
    if checked:
        with pytest.raises(EngineError, match="allows 0"):
            w.engine.inject(exp)
        assert w.untouched
    else:
        w.engine.inject(exp)
        assert not w.untouched
