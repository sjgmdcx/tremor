"""HTTP faults through an Envoy Gateway BackendTrafficPolicy, against a fake controller."""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, UndoAction
from tremor.engines.chaos_mesh import chaos_object_undoer
from tremor.engines.envoy_gateway import EnvoyGatewayEngine
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeApiException, FakeClock
from .gateway_fakes import FakeGatewayApi, GatewayCoreApi, core, make_policy, make_route

ROUTE = {"kind": "HTTPRoute", "name": "shop"}
DELAY = {"type": "http-delay", "delay": "500ms", "percent": 25, "route": ROUTE}
ABORT = {"type": "http-abort", "status": 503, "percent": 12.5, "route": ROUTE}
TO_SHOP = {"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": "shop"}


def _exp(valid_yaml: str, fault: dict[str, Any] | None = None, selector: str = "app=demo") -> Any:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault or DELAY
    data["blastRadius"] = {"namespace": "tremor-demo", "labelSelector": selector}
    data["restore"] = {"timeoutSeconds": 20}
    return parse_experiment(yaml.safe_dump(data))


def _engine(custom: FakeGatewayApi, api: GatewayCoreApi | None = None) -> EnvoyGatewayEngine:
    clock = FakeClock()
    return EnvoyGatewayEngine(
        core_v1=api or core(),
        custom_objects=custom,
        sleep=clock.sleep,
        clock=clock,
        ready_timeout=10,
    )


@pytest.fixture
def exp(valid_yaml: str) -> Experiment:
    found: Experiment = _exp(valid_yaml)
    return found


@pytest.mark.parametrize(
    ("fault", "want"),
    [
        (DELAY, {"delay": {"fixedDelay": "500ms", "percentage": 25}}),
        ({**DELAY, "delay": "2s"}, {"delay": {"fixedDelay": "2000ms", "percentage": 25}}),
        (ABORT, {"abort": {"httpStatus": 503, "percentage": 12.5}}),
    ],
)
def test_the_policy_carries_the_fault_and_nothing_else(
    valid_yaml: str, fault: dict[str, Any], want: dict[str, Any]
) -> None:
    custom = FakeGatewayApi()
    engine = _engine(custom)
    engine.set_undo_recorder(None, "run0001")
    injection = engine.inject(_exp(valid_yaml, fault))
    (policy,) = custom.created
    assert policy["apiVersion"] == "gateway.envoyproxy.io/v1alpha1"
    assert policy["kind"] == "BackendTrafficPolicy"
    assert policy["spec"] == {
        "targetRefs": [TO_SHOP],
        # Without this the Gateway's own timeouts, retries and limits would go away as well.
        "mergeType": "StrategicMerge",
        "faultInjection": want,
    }
    labels = policy["metadata"]["labels"]
    assert labels["app.kubernetes.io/managed-by"] == "tremor"
    assert labels["tremor.dev/run-id"] == "run0001"
    assert injection.engine == "envoy-gateway"
    assert injection.targets == ["httproute/shop"]
    assert injection.details["policy"] == policy["metadata"]["name"]
    assert injection.details["gateways"] == ["infra/eg-0"]
    assert injection.details["podsBehind"] == ["demo-a", "demo-b", "demo-c"]


def test_a_grpc_route(valid_yaml: str) -> None:
    custom = FakeGatewayApi()
    fault = {**DELAY, "route": {"kind": "GRPCRoute", "name": "shop"}}
    injection = _engine(custom).inject(_exp(valid_yaml, fault))
    assert custom.created[0]["spec"]["targetRefs"] == [{**TO_SHOP, "kind": "GRPCRoute"}]
    assert injection.targets == ["grpcroute/shop"]


def test_a_dry_run_checks_everything_and_creates_nothing(exp: Experiment) -> None:
    custom = FakeGatewayApi()
    engine = _engine(custom)
    injection = engine.inject(exp, dry_run=True)
    assert injection.dry_run
    assert injection.targets == ["httproute/shop"]
    assert custom.created == []

    custom.routes.clear()
    with pytest.raises(EngineError, match=r"no HTTPRoute 'shop' in namespace 'tremor-demo'"):
        engine.inject(exp, dry_run=True)


def test_every_call_has_a_timeout(exp: Experiment) -> None:
    custom, api = FakeGatewayApi(), core()
    engine = _engine(custom, api)
    before = engine.snapshot(exp)
    engine.halt(engine.inject(exp))
    engine.restore(exp, before)
    assert all(kw.get("_request_timeout") for kw in [*custom.kwargs_seen, *api.kwargs_seen])


# --- the blast radius has to be the truth ---------------------------------------------


def test_pods_behind_the_route_must_all_be_in_the_blast_radius(exp: Experiment) -> None:
    custom = FakeGatewayApi()
    custom.routes[("httproutes", "shop")] = make_route({"name": "demo"}, {"name": "db"})
    with pytest.raises(EngineError, match=r"db-0.*outside the blast radius"):
        _engine(custom).inject(exp)
    assert custom.created == []


def test_the_blast_radius_may_watch_more_than_the_route(valid_yaml: str) -> None:
    custom = FakeGatewayApi()
    exp = _exp(valid_yaml, selector="app in (demo,db)")
    assert _engine(custom).inject(exp).details["podsBehind"] == ["demo-a", "demo-b", "demo-c"]


def test_a_backend_without_weight_gets_no_requests(exp: Experiment) -> None:
    custom = FakeGatewayApi()
    route = make_route({"name": "demo", "weight": 1}, {"name": "db", "weight": 0})
    custom.routes[("httproutes", "shop")] = route
    assert _engine(custom).inject(exp).details["podsBehind"] == ["demo-a", "demo-b", "demo-c"]


@pytest.mark.parametrize(
    ("backend", "why"),
    [
        ({"name": "demo", "namespace": "other"}, "another namespace"),
        ({"name": "ext", "kind": "Backend", "group": "gateway.envoyproxy.io"}, "Backend"),
        ({"name": "gone"}, "no Service 'gone'"),
        ({"name": "headless"}, "no selector"),
        ({"name": "empty"}, "no running pods behind"),
    ],
)
def test_backends_it_cannot_follow_to_pods_are_refused(
    exp: Experiment, backend: dict[str, Any], why: str
) -> None:
    custom, api = FakeGatewayApi(), core()
    api.services.update({"headless": None, "empty": {"app": "nothing"}})
    custom.routes[("httproutes", "shop")] = make_route(backend)
    with pytest.raises(EngineError, match=why):
        _engine(custom, api).inject(exp)
    assert custom.created == []


def test_a_route_with_no_backends_is_refused(exp: Experiment) -> None:
    custom = FakeGatewayApi()
    route = make_route()
    route["spec"]["rules"] = [{"filters": [{"type": "RequestRedirect"}]}]
    custom.routes[("httproutes", "shop")] = route
    with pytest.raises(EngineError, match="sends requests to no Service"):
        _engine(custom).inject(exp)


# --- somebody else's policy -------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        {"targetRef": TO_SHOP},
        {"targetRefs": [{**TO_SHOP, "name": "other"}, TO_SHOP]},
        # One rule of the route: that rule would escape the fault.
        {"targetRefs": [{**TO_SHOP, "sectionName": "checkout"}]},
        {"targetSelectors": [{"kind": "HTTPRoute"}]},
        {"targetSelectors": [{"kind": "HTTPRoute", "matchLabels": {"team": "web"}}]},
        {
            "targetSelectors": [
                {
                    "group": "gateway.networking.k8s.io",
                    "kind": "HTTPRoute",
                    "matchExpressions": [
                        {"key": "team", "operator": "In", "values": ["web", "api"]},
                        {"key": "tier", "operator": "NotIn", "values": ["gold"]},
                        {"key": "team", "operator": "Exists"},
                        {"key": "tier", "operator": "DoesNotExist"},
                    ],
                }
            ]
        },
    ],
)
def test_a_route_that_already_has_a_policy_is_refused(
    exp: Experiment, spec: dict[str, Any]
) -> None:
    custom = FakeGatewayApi(policies={"team-policy": make_policy(**spec)})
    custom.routes[("httproutes", "shop")] = make_route(labels={"team": "web"})
    with pytest.raises(EngineError, match=r"team-policy.*only one"):
        _engine(custom).inject(exp)
    assert custom.created == []


@pytest.mark.parametrize(
    "spec",
    [
        {"targetRefs": [{**TO_SHOP, "name": "other"}]},
        {"targetRefs": [{**TO_SHOP, "kind": "Gateway"}]},
        {"targetRefs": [{**TO_SHOP, "kind": "GRPCRoute"}]},
        {"targetSelectors": [{"kind": "HTTPRoute", "matchLabels": {"team": "api"}}]},
        {
            "targetSelectors": [
                {
                    "kind": "HTTPRoute",
                    "matchExpressions": [{"key": "team", "operator": "DoesNotExist"}],
                }
            ]
        },
        {"targetSelectors": [{"kind": "GRPCRoute"}]},
    ],
)
def test_policies_on_other_things_are_no_obstacle(exp: Experiment, spec: dict[str, Any]) -> None:
    custom = FakeGatewayApi(policies={"team-policy": make_policy(**spec)})
    custom.routes[("httproutes", "shop")] = make_route(labels={"team": "web"})
    _engine(custom).inject(exp)
    assert len(custom.created) == 1


def test_without_envoy_gateway_it_says_so(exp: Experiment) -> None:
    with pytest.raises(EngineError, match="is Envoy Gateway installed"):
        _engine(FakeGatewayApi(installed=False)).inject(exp)


# --- did it take ------------------------------------------------------------------------


def test_it_waits_for_the_controller(exp: Experiment) -> None:
    custom = FakeGatewayApi(slow_reads=3)
    _engine(custom).inject(exp)
    assert custom.deleted == []


@pytest.mark.parametrize(
    ("verdicts", "why"),
    [
        (None, "attached to a Gateway that Envoy Gateway manages"),
        (
            [
                [{"type": "Accepted", "status": "True"}],
                [
                    {
                        "type": "Accepted",
                        "status": "False",
                        "reason": "Conflicted",
                        "message": "another BackendTrafficPolicy has already attached to it",
                    }
                ],
            ],
            "infra/eg-1: Conflicted: another BackendTrafficPolicy",
        ),
        (
            [
                [
                    {"type": "Accepted", "status": "True"},
                    {"type": "Overridden", "status": "True", "message": "overridden for rule a"},
                ]
            ],
            "overridden for rule a",
        ),
        # The answer is about an earlier version of the object.
        ([[{"type": "Accepted", "status": "True", "observedGeneration": 0}]], "within 10s"),
    ],
)
def test_a_policy_that_does_not_take_is_removed(
    exp: Experiment, verdicts: list[list[dict[str, Any]]] | None, why: str
) -> None:
    custom = FakeGatewayApi(verdicts=verdicts)
    with pytest.raises(EngineError, match=why):
        _engine(custom).inject(exp)
    assert len(custom.created) == 1
    assert custom.policies == {}


def test_an_abort_while_waiting_is_let_through_and_restore_cleans_up(exp: Experiment) -> None:
    class Stop(Exception):
        pass

    def stop() -> None:
        raise Stop

    custom = FakeGatewayApi(verdicts=None)
    engine = _engine(custom)
    engine.set_stop_check(stop)
    with pytest.raises(Stop):
        engine.inject(exp)
    assert engine.restore(exp, None).ok
    assert custom.policies == {}


# --- undo -------------------------------------------------------------------------------


def test_the_undo_step_is_recorded_before_the_policy_exists(exp: Experiment) -> None:
    custom = FakeGatewayApi()
    engine = _engine(custom)
    seen: list[tuple[UndoAction, int]] = []
    engine.set_undo_recorder(lambda a: seen.append((a, len(custom.created))), "run0001")
    injection = engine.inject(exp)
    ((action, created),) = seen
    name = injection.details["policy"]
    assert created == 0
    assert action.kind == "delete-chaos-object"
    assert action.manual == (
        f"kubectl -n tremor-demo delete backendtrafficpolicies.gateway.envoyproxy.io {name}"
    )

    result, detail = chaos_object_undoer(custom)(action)
    assert result == "undone"
    assert name in detail
    assert "Chaos Mesh" not in detail
    assert custom.policies == {}
    assert chaos_object_undoer(custom)(action)[0] == "already-undone"


def test_nothing_is_created_if_the_ledger_refuses(exp: Experiment) -> None:
    def refuse(action: UndoAction) -> None:
        raise EngineError("ledger unavailable")

    custom = FakeGatewayApi()
    engine = _engine(custom)
    engine.set_undo_recorder(refuse, "run0001")
    with pytest.raises(EngineError, match="ledger"):
        engine.inject(exp)
    assert custom.created == []


def test_halt_deletes_the_policy_once(exp: Experiment) -> None:
    custom = FakeGatewayApi()
    engine = _engine(custom)
    injection = engine.inject(exp)
    assert "deleted BackendTrafficPolicy" in engine.halt(injection)
    assert "already deleted" in engine.halt(injection)
    assert custom.deleted == [injection.details["policy"]]


def test_restore_deletes_the_policy_and_waits_for_the_pods(exp: Experiment) -> None:
    custom = FakeGatewayApi()
    engine = _engine(custom)
    before = engine.snapshot(exp)
    engine.inject(exp)
    result = engine.restore(exp, before)
    assert result.ok
    assert "3/3 pods ready" in result.detail
    assert custom.policies == {}


def test_restore_fails_if_the_policy_stays(exp: Experiment) -> None:
    custom = FakeGatewayApi(stuck=True)
    engine = _engine(custom)
    engine.inject(exp)
    result = engine.restore(exp, None)
    assert not result.ok
    assert "still there" in result.detail


def test_restore_reports_a_delete_that_fails(exp: Experiment) -> None:
    custom = FakeGatewayApi()
    engine = _engine(custom)
    engine.inject(exp)
    custom.fail_delete = FakeApiException(403, "Forbidden")
    result = engine.restore(exp, None)
    assert not result.ok
    assert "Forbidden" in result.detail


def test_a_create_that_timed_out_is_cleaned_up_by_restore(exp: Experiment) -> None:
    custom = FakeGatewayApi(fail_create=TimeoutError("timed out"), create_then_fail=True)
    engine = _engine(custom)
    with pytest.raises(EngineError, match="timed out"):
        engine.inject(exp)
    assert engine.restore(exp, None).ok
    assert custom.policies == {}


def test_a_refused_create_leaves_nothing_to_clean_up(exp: Experiment) -> None:
    custom = FakeGatewayApi(fail_create=FakeApiException(403, "namespace is not labelled"))
    engine = _engine(custom)
    with pytest.raises(EngineError, match="not labelled"):
        engine.inject(exp)
    assert engine.restore(exp, None).ok
    assert custom.deleted == []
