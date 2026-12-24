"""Finding the pods of a blast radius: selectors, workloads, exclusions and shares."""

from __future__ import annotations

import random
from types import SimpleNamespace as NS
from typing import Any

import pytest

from tremor.engines.base import EngineError, NothingOptedIn
from tremor.engines.kubernetes import KubernetesEngine
from tremor.schema import Experiment
from tremor.targeting import selector_terms

from .fakes import FakeApiException, FakeCoreV1Api, FakePolicyApi, make_pod
from .test_schema_targeting import DEMO, _exp
from .workload_fakes import FakeAppsApi, make_workload

BY_WORKLOAD = {"labelSelector": None, "workloadRef": DEMO}


class World:
    def __init__(self, *pods: Any) -> None:
        self.core = FakeCoreV1Api(pods=list(pods), match_labels=True)
        self.apps = FakeAppsApi(core=self.core)
        self.engine = KubernetesEngine(
            self.core, random.Random(7), apps_v1=self.apps, policy_v1=FakePolicyApi()
        )

    def targets(self, experiment: Experiment) -> list[str]:
        return self.engine.inject(experiment, dry_run=True).targets


def _demo(count: int, **kw: Any) -> list[Any]:
    return [make_pod(f"demo-{i}", **kw) for i in range(count)]


# --- percent ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("running", "percent", "hit"), [(4, 50, 2), (5, 50, 2), (3, 34, 1), (10, 100, 10), (9, 99, 8)]
)
def test_a_share_is_rounded_down(valid_yaml: str, running: int, percent: int, hit: int) -> None:
    w = World(*_demo(running))
    injection = w.engine.inject(_exp(valid_yaml, {"percent": percent, "maxPods": None}))
    assert len(injection.targets) == len(w.core.deleted) == hit
    assert injection.details["percent"] == percent
    assert injection.details["eligible"] == running


def test_only_running_pods_count_towards_the_share(valid_yaml: str) -> None:
    pods = [*_demo(4), make_pod("pending", phase="Pending"), make_pod("dying", terminating=True)]
    assert len(World(*pods).targets(_exp(valid_yaml, {"percent": 50, "maxPods": None}))) == 2


def test_a_share_smaller_than_one_pod_is_refused(valid_yaml: str) -> None:
    """Rounding up would hit more than was approved."""
    w = World(*_demo(3))
    with pytest.raises(EngineError, match=r"10% of 3 .* less than one pod.*at least 34"):
        w.engine.inject(_exp(valid_yaml, {"percent": 10, "maxPods": None}))
    assert w.core.deleted == []


def test_a_share_larger_than_max_pods_is_refused(valid_yaml: str) -> None:
    """Hitting fewer would let a run hold without testing the share its file names."""
    w = World(*_demo(8))
    with pytest.raises(EngineError, match=r"50% of 8 .* is 4.*maxPods is 3"):
        w.engine.inject(_exp(valid_yaml, {"percent": 50, "maxPods": 3}))
    assert w.core.deleted == []


# --- exclusions -------------------------------------------------------------------


def test_excluded_pods_are_never_picked_counted_or_watched(valid_yaml: str) -> None:
    w = World(
        *_demo(4),
        make_pod("canary", labels={"app": "demo", "tier": "canary"}),
        make_pod("pinned", labels={"app": "demo", "example.com/keep": ""}),
    )
    radius = {
        "excludeLabels": ["tier=canary", "example.com/keep"],
        "percent": 100,
        "maxPods": None,
    }
    exp = _exp(valid_yaml, radius)
    assert w.engine.snapshot(exp).pods == [f"demo-{i}" for i in range(4)]
    assert w.targets(exp) == [f"demo-{i}" for i in range(4)]
    assert w.engine.snapshot(exp).label_selector == "app=demo,tier!=canary,!example.com/keep"


def test_no_pods_left_says_what_was_excluded(valid_yaml: str) -> None:
    w = World(*_demo(2))
    with pytest.raises(EngineError, match="not labelled app=demo"):
        w.targets(_exp(valid_yaml, {"excludeLabels": ["app=demo"]}))


# --- workloadRef --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "key"), [("Deployment", "deployment"), ("StatefulSet", "stateful_set")]
)
def test_a_workloads_own_selector_finds_its_pods(valid_yaml: str, kind: str, key: str) -> None:
    w = World(make_pod("other", labels={"app": "other"}))
    w.apps.add(key, make_workload())
    radius = {"labelSelector": None, "workloadRef": {"kind": kind, "name": "demo"}, "maxPods": 10}
    exp = _exp(valid_yaml, radius)
    assert w.targets(exp) == ["demo-0", "demo-1", "demo-2"]
    assert w.engine.snapshot(exp).label_selector == "app=demo"


def test_a_missing_workload(valid_yaml: str) -> None:
    with pytest.raises(EngineError, match="deployment/demo not found in namespace 'tremor-demo'"):
        World().engine.snapshot(_exp(valid_yaml, BY_WORKLOAD))


def test_a_workload_the_account_may_not_read(
    valid_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*_: Any, **__: Any) -> Any:
        raise FakeApiException(403, "Forbidden")

    w = World()
    monkeypatch.setattr(w.apps, "read_namespaced_deployment", forbidden)
    with pytest.raises(EngineError, match="reading deployment/demo in 'tremor-demo' failed"):
        w.engine.snapshot(_exp(valid_yaml, BY_WORKLOAD))


def test_the_workload_is_read_once_so_restore_works_if_it_is_deleted(valid_yaml: str) -> None:
    w = World()
    w.apps.add("deployment", make_workload())
    exp = _exp(valid_yaml, BY_WORKLOAD)
    before = w.engine.snapshot(exp)
    w.apps.workloads.clear()
    assert w.engine.restore(exp, before).ok


@pytest.mark.parametrize(
    "owner", [None, ("ReplicaSet", "demo-canary-5d8f9c"), ("StatefulSet", "demo")]
)
def test_a_pod_that_matches_but_is_not_the_workloads_stops_the_run(
    valid_yaml: str, owner: tuple[str, str] | None
) -> None:
    """Two Deployments can select the same labels. The file names only one of them."""
    labels = {"app": "demo", "track": "canary"}
    w = World(make_pod("stray", labels=labels, owner=owner))
    w.apps.add("deployment", make_workload())
    with pytest.raises(EngineError, match=r"stray .*not belong to deployment/demo"):
        w.targets(_exp(valid_yaml, BY_WORKLOAD))
    spared = _exp(valid_yaml, {**BY_WORKLOAD, "excludeLabels": ["track=canary"], "maxPods": 10})
    assert w.targets(spared) == ["demo-0", "demo-1", "demo-2"]


# --- selectors ------------------------------------------------------------------------


def test_every_operator_reads_writes_and_matches() -> None:
    selector = NS(
        match_labels={"b": "2", "a": "1"},
        match_expressions=[
            NS(key="c", operator="In", values=["x", "y"]),
            NS(key="d", operator="NotIn", values=["z"]),
            NS(key="e", operator="Exists", values=None),
            NS(key="f", operator="DoesNotExist", values=None),
        ],
    )
    terms = selector_terms(selector)
    assert [str(t) for t in terms] == ["a=1", "b=2", "c in (x,y)", "d!=z", "e", "!f"]
    good = {"a": "1", "b": "2", "c": "x", "e": ""}
    assert all(t.matches(good) for t in terms)
    for bad in ({"a": "2"}, {"c": "z"}, {"d": "z"}, {"f": ""}):
        assert not all(t.matches({**good, **bad}) for t in terms)
    assert not all(t.matches({k: v for k, v in good.items() if k != "e"}) for t in terms)


# --- opting in ------------------------------------------------------------------------

OPT_IN = "example.com/chaos=allowed"


def test_only_pods_that_opted_in_are_picked_counted_and_watched(valid_yaml: str) -> None:
    yes = {"app": "demo", "example.com/chaos": "allowed"}
    no = {"app": "demo", "example.com/chaos": "no"}
    w = World(
        make_pod("in-0", labels=yes),
        make_pod("in-1", labels=yes),
        make_pod("no-0", labels=no),
        *_demo(2),
    )
    exp = _exp(valid_yaml, {"optInLabel": OPT_IN, "maxPods": 10})
    assert w.targets(exp) == ["in-0", "in-1"]
    assert w.engine.snapshot(exp).pods == ["in-0", "in-1"]
    anything = _exp(valid_yaml, {"optInLabel": "example.com/chaos", "maxPods": 10})
    assert w.targets(anything) == ["in-0", "in-1", "no-0"]


def test_nobody_opted_in_is_told_apart_from_pods_that_are_down(valid_yaml: str) -> None:
    exp = _exp(valid_yaml, {"optInLabel": OPT_IN})
    with pytest.raises(NothingOptedIn, match=r"no pods .* labelled example.com/chaos=allowed"):
        World(*_demo(2)).targets(exp)
    down = make_pod("in-0", phase="Pending", labels={"app": "demo", "example.com/chaos": "allowed"})
    with pytest.raises(EngineError, match="no running pods") as caught:
        World(down).targets(exp)
    assert not isinstance(caught.value, NothingOptedIn)
