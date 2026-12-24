"""Kubernetes Events on the objects a run targets."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tremor.engines.base import Injection
from tremor.events import TargetEvents
from tremor.resources import label_prefix
from tremor.runner import RunResult, run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber


class ForbiddenError(Exception):
    status = 403
    reason = "Forbidden"


class FakeEventApi:
    def __init__(self, *, forbid: bool = False, forbid_reads: bool = False) -> None:
        self.forbid = forbid
        self.forbid_reads = forbid_reads
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.selectors: list[str] = []

    def list_namespaced_pod(self, namespace: str, label_selector: str = "", **_: Any) -> Any:
        if self.forbid_reads:
            raise ForbiddenError
        self.selectors.append(label_selector)
        pods = [
            SimpleNamespace(metadata=SimpleNamespace(name=n, uid=f"uid-{n}"))
            for n in ("demo-a", "demo-b")
        ]
        return SimpleNamespace(items=pods)

    def read_node(self, name: str, **_: Any) -> Any:
        return SimpleNamespace(metadata=SimpleNamespace(name=name, uid=f"uid-{name}"))

    def read_namespaced_deployment(self, name: str, namespace: str, **_: Any) -> Any:
        if self.forbid_reads:
            raise ForbiddenError
        selector = SimpleNamespace(match_labels={"app": name}, match_expressions=None)
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, uid=f"uid-{name}"),
            spec=SimpleNamespace(selector=selector),
        )

    def read_namespaced_service(self, name: str, namespace: str, **_: Any) -> Any:
        return SimpleNamespace(metadata=SimpleNamespace(name=name, uid=f"uid-{name}"))

    read_namespaced_stateful_set = read_namespaced_deployment

    def create_namespaced_event(self, namespace: str, body: dict[str, Any], **_: Any) -> Any:
        if self.forbid:
            raise ForbiddenError
        self.events.append((namespace, body))
        return body


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml)


def _run(
    experiment: Experiment, api: FakeEventApi, engine: FakeEngine | None = None, **kw: Any
) -> tuple[RunResult, str | None]:
    events = TargetEvents(api, api, experiment, "run1")
    clock = FakeClock()
    result = run_experiment(
        experiment,
        engine or FakeEngine(),
        prober=FakeProber(),
        sleep=clock.sleep,
        clock=clock,
        run_id="run1",
        observers=[events],
        **kw,
    )
    events.finish(result)
    return result, events.close(5)


def test_each_targeted_pod_says_what_happened_to_it(experiment: Experiment) -> None:
    api = FakeEventApi()
    _, problem = _run(experiment, api)
    assert problem is None
    (ns, injected), (_, restored) = api.events
    assert ns == "tremor-demo"
    assert injected["involvedObject"] == {
        "apiVersion": "v1",
        "kind": "Pod",
        "name": "demo-a",
        "namespace": "tremor-demo",
        "uid": "uid-demo-a",
    }
    assert injected["reason"] == "ChaosInjected"
    assert injected["type"] == "Normal"
    assert injected["source"] == {"component": "tremor"}
    assert injected["reportingComponent"] == "tremor"
    assert injected["count"] == 1
    assert injected["firstTimestamp"] == injected["lastTimestamp"]
    assert injected["message"] == (
        "Tremor run run1 of experiment demo-survives-pod-loss injected pod-delete (engine fake)"
    )
    assert injected["metadata"]["labels"][f"{label_prefix()}/run-id"] == "run1"
    assert restored["reason"] == "ChaosRestored"
    assert restored["type"] == "Normal"
    assert injected["metadata"]["name"] != restored["metadata"]["name"]


def test_a_failed_restore_is_a_warning(experiment: Experiment) -> None:
    api = FakeEventApi()
    _run(experiment, api, FakeEngine(restore_ok=False))
    last = api.events[-1][1]
    assert (last["reason"], last["type"]) == ("ChaosNotRestored", "Warning")
    # The restore detail is internal to the report.
    assert "1/2 ready" not in last["message"]


def test_nothing_is_written_when_nothing_was_injected(experiment: Experiment) -> None:
    api = FakeEventApi()
    _run(experiment, api, dry_run=True)
    _run(experiment, api, FakeEngine(fail_inject=True))
    assert api.events == []


def test_events_that_are_refused_are_reported_and_change_nothing(experiment: Experiment) -> None:
    result, problem = _run(experiment, FakeEventApi(forbid=True))
    assert result.verdict.value == "held"
    assert problem == "2 of 2 not written: 403 Forbidden"


def test_a_pod_whose_uid_cannot_be_read_still_gets_its_event(experiment: Experiment) -> None:
    api = FakeEventApi(forbid_reads=True)
    _, problem = _run(experiment, api)
    assert problem is None
    assert "uid" not in api.events[0][1]["involvedObject"]


NODE_DRAIN = """
apiVersion: tremor/v1alpha1
kind: Experiment
metadata: {name: drain}
hypothesis: Draining one worker leaves the app ready.
steadyState: {probes: []}
fault: {type: node-drain}
nodes: {names: [worker-1]}
blastRadius: {namespace: shop, labelSelector: app=web, maxPods: 1}
duration: 30s
"""


def test_node_events_go_to_the_default_namespace(experiment: Experiment) -> None:
    """The API server accepts Events on cluster-scoped objects only there."""
    from datetime import datetime, timezone

    from tremor.engines.base import Injection

    exp = parse_experiment(yaml.safe_dump(yaml.safe_load(NODE_DRAIN)))
    api = FakeEventApi()
    events = TargetEvents(api, api, exp, "run1")
    events.phase("steady-state")
    events.injected(
        Injection(
            engine="kubernetes",
            fault_type="node-drain",
            targets=["worker-1"],
            started_at=datetime.now(timezone.utc),
        )
    )
    assert events.close(5) is None
    ((ns, body),) = api.events
    assert ns == "default"
    assert body["involvedObject"] == {
        "apiVersion": "v1",
        "kind": "Node",
        "name": "worker-1",
        "uid": "uid-worker-1",
    }


def test_a_hanging_api_server_does_not_hold_up_the_run(experiment: Experiment) -> None:
    release = threading.Event()

    class Hanging(FakeEventApi):
        def create_namespaced_event(self, *a: Any, **kw: Any) -> Any:
            release.wait(10)

    before = time.monotonic()
    events = TargetEvents(Hanging(), Hanging(), experiment, "run1")
    clock = FakeClock()
    run_experiment(
        experiment,
        FakeEngine(),
        prober=FakeProber(),
        sleep=clock.sleep,
        clock=clock,
        observers=[events],
    )
    problem = events.close(0.2)
    release.set()
    assert time.monotonic() - before < 2
    assert problem is not None


@pytest.mark.parametrize("kind", ["Deployment", "StatefulSet"])
@pytest.mark.parametrize(
    "fault", [{"type": "scale-down", "replicas": 1}, {"type": "rollout-restart"}]
)
def test_a_workload_fault_is_reported_on_the_workload(
    valid_yaml: str, kind: str, fault: dict[str, Any]
) -> None:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {**fault, "workload": {"kind": kind, "name": "demo"}}
    experiment = parse_experiment(yaml.safe_dump(data))
    api = FakeEventApi()
    events = TargetEvents(api, api, experiment, "run1")
    events.phase("steady-state")
    events.injected(
        Injection(
            engine="kubernetes",
            fault_type=fault["type"],
            targets=[f"{kind.lower()}/demo"],
            started_at=datetime.now(timezone.utc),
            dry_run=False,
        )
    )
    assert events.close(5) is None
    ((ns, event),) = api.events
    assert ns == "tremor-demo"
    assert event["involvedObject"] == {
        "apiVersion": "apps/v1",
        "kind": kind,
        "name": "demo",
        "namespace": "tremor-demo",
        "uid": "uid-demo",
    }


def test_the_pods_of_a_workload_are_found_for_their_uids(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    del data["blastRadius"]["labelSelector"]
    data["blastRadius"]["workloadRef"] = {"kind": "Deployment", "name": "demo"}
    data["blastRadius"]["excludeLabels"] = ["keep"]
    api = FakeEventApi()
    result, problem = _run(parse_experiment(yaml.safe_dump(data)), api)
    assert (result.verdict.value, problem) == ("held", None)
    assert api.selectors == ["app=demo,!keep"]
    assert api.events[0][1]["involvedObject"]["uid"] == "uid-demo-a"


@pytest.mark.parametrize(
    ("target", "ref", "involved"),
    [
        (
            {"service": "web"},
            "service/web",
            {"apiVersion": "v1", "kind": "Service", "name": "web", "uid": "uid-web"},
        ),
        (
            {"route": {"kind": "HTTPRoute", "name": "web"}},
            "httproute/web",
            {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute", "name": "web"},
        ),
    ],
)
def test_an_http_fault_is_reported_on_what_the_requests_go_to(
    valid_yaml: str, target: dict[str, Any], ref: str, involved: dict[str, Any]
) -> None:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": "http-delay", "delay": "1s", "percent": 10, **target}
    api = FakeEventApi()
    events = TargetEvents(api, api, parse_experiment(yaml.safe_dump(data)), "run1")
    events.phase("steady-state")
    events.injected(
        Injection(
            engine="mesh",
            fault_type="http-delay",
            targets=[ref],
            started_at=datetime.now(timezone.utc),
        )
    )
    assert events.close(5) is None
    ((_, event),) = api.events
    assert event["involvedObject"] == {**involved, "namespace": "tremor-demo"}
