"""HTTP faults through an Istio VirtualService, with no cluster."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, UndoAction
from tremor.engines.istio import (
    SETTLE_SECONDS,
    IstioEngine,
    created_undoer,
    host_covers,
    patched_undoer,
)
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, make_pod
from .istio_fakes import NS, ApiError, IstioCore, IstioObjects, service, virtual_service

DELAY = {"type": "http-delay", "delay": "1500ms", "percent": 50, "service": "checkout"}
ABORT = {"type": "http-abort", "status": 503, "percent": 12.5, "service": "checkout"}
DELAY_BLOCK = {"delay": {"percentage": {"value": 50.0}, "fixedDelay": "1.5s"}}
ABORT_BLOCK = {"abort": {"percentage": {"value": 12.5}, "httpStatus": 503}}


class Mesh:
    """An engine and the cluster it acts on."""

    def __init__(self, *, core: IstioCore | None = None, existing: Any = ()) -> None:
        self.core = core or IstioCore(pods=[make_pod(f"demo-{c}") for c in "ab"])
        self.objects = IstioObjects()
        for vs in existing:
            self.objects.add(vs)
        self.clock = FakeClock()
        self.engine = IstioEngine(self.core, self.objects, sleep=self.clock.sleep, clock=self.clock)
        self.recorded: list[UndoAction] = []
        self.engine.set_undo_recorder(self.recorded.append, "run1")

    def vs(self, name: str = "checkout", namespace: str = NS) -> dict[str, Any]:
        return self.objects.objects[namespace, name]

    @property
    def writes(self) -> list[str]:
        return [c for c in self.objects.calls if c not in ("list", "get")]


def _exp(valid_yaml: str, fault: dict[str, Any] | None = None, **changes: Any) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {**(fault or DELAY), **changes}
    return parse_experiment(yaml.safe_dump(data))


# --- creating our own -------------------------------------------------------------------


@pytest.mark.parametrize(("fault", "block"), [(DELAY, DELAY_BLOCK), (ABORT, ABORT_BLOCK)])
def test_it_creates_a_virtual_service_for_the_service(
    valid_yaml: str, fault: dict[str, Any], block: dict[str, Any]
) -> None:
    mesh = Mesh()
    injection = mesh.engine.inject(_exp(valid_yaml, fault))
    ((_, name),) = mesh.objects.objects
    vs = mesh.vs(name)
    assert name.startswith("tremor-demo-survives-pod-loss-")
    assert vs["spec"] == {
        "hosts": ["checkout"],
        "exportTo": ["*"],
        "http": [
            {"name": "tremor", "fault": block, "route": [{"destination": {"host": "checkout"}}]}
        ],
    }
    assert vs["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "tremor"
    assert "run1" in vs["metadata"]["labels"].values()
    assert injection.targets == ["service/checkout"]
    assert injection.engine == "istio"
    assert injection.details["virtualService"] == name
    assert injection.details["change"] == "created"


def test_the_undo_is_recorded_before_the_change(valid_yaml: str) -> None:
    mesh = Mesh()

    def record(action: UndoAction) -> None:
        assert mesh.writes == []
        mesh.recorded.append(action)

    mesh.engine.set_undo_recorder(record, "run1")
    mesh.engine.inject(_exp(valid_yaml))
    ((_, name),) = mesh.objects.objects
    (action,) = mesh.recorded
    assert action.kind == "delete-virtual-service"
    assert action.manual == (f"kubectl -n {NS} delete virtualservices.networking.istio.io {name}")


def test_nothing_changes_if_the_undo_cannot_be_recorded(valid_yaml: str) -> None:
    def refuse(_: UndoAction) -> None:
        raise RuntimeError("ledger is down")

    for existing in ([], [virtual_service()]):
        mesh = Mesh(existing=existing)
        mesh.engine.set_undo_recorder(refuse, "run1")
        with pytest.raises(EngineError, match="fault ledger"):
            mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
        assert mesh.writes == []


def test_a_dry_run_asks_the_api_server_and_changes_nothing(valid_yaml: str) -> None:
    for existing, call in (([], "create"), ([virtual_service()], "patch")):
        mesh = Mesh(existing=existing)
        before = copy.deepcopy(mesh.objects.objects)
        injection = mesh.engine.inject(_exp(valid_yaml, patchExisting=True), dry_run=True)
        assert injection.dry_run
        assert injection.targets == ["service/checkout"]
        assert mesh.writes == [f"{call} (dry run)"]
        assert mesh.objects.objects == before
        assert mesh.recorded == []


def test_istio_refusing_the_object_is_an_engine_error(valid_yaml: str) -> None:
    mesh = Mesh()
    mesh.objects.fail["create"] = ApiError(400, "admission webhook denied the request")
    with pytest.raises(EngineError, match="admission webhook denied"):
        mesh.engine.inject(_exp(valid_yaml))


def test_no_istio_is_said_plainly(valid_yaml: str) -> None:
    mesh = Mesh()
    mesh.objects.installed = False
    with pytest.raises(EngineError, match="is Istio installed"):
        mesh.engine.inject(_exp(valid_yaml))


# --- what may be hit ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("services", "message"),
    [
        ([], "service/checkout not found"),
        ([service(kind="ExternalName")], "ExternalName"),
        ([service(selector={})], "no selector"),
        ([service(selector={"app": "gone"})], "no running pods"),
        ([service(selector={"app": "demo", "tier": "x"})], "no running pods"),
        ([service(ports=[("tcp-db", None), ("web", "https")])], "none of its ports carries HTTP"),
    ],
)
def test_a_service_it_cannot_fault_is_refused(
    valid_yaml: str, services: list[Any], message: str
) -> None:
    core = IstioCore(pods=[make_pod("demo-a")], services=services)
    mesh = Mesh(core=core)
    with pytest.raises(EngineError, match=message):
        mesh.engine.inject(_exp(valid_yaml))
    assert mesh.writes == []


@pytest.mark.parametrize(
    "port",
    [
        ("http", None),
        ("http-web", None),
        ("grpc", None),
        (None, None),
        ("api", None),
        ("tcp-x", "http"),
        ("x", "kubernetes.io/h2c"),
    ],
)
def test_ports_istio_treats_as_http(valid_yaml: str, port: tuple[str | None, str | None]) -> None:
    core = IstioCore(pods=[make_pod("demo-a")], services=[service(ports=[port])])
    assert Mesh(core=core).engine.inject(_exp(valid_yaml)).targets


def test_a_service_with_pods_outside_the_blast_radius_is_refused(valid_yaml: str) -> None:
    pods = [
        make_pod("demo-a", labels={"app": "demo", "svc": "checkout"}),
        make_pod("other-a", labels={"app": "other", "svc": "checkout"}),
    ]
    mesh = Mesh(core=IstioCore(pods=pods, services=[service(selector={"svc": "checkout"})]))
    with pytest.raises(EngineError, match=r"outside the blast radius.*other-a"):
        mesh.engine.inject(_exp(valid_yaml))


def _ambient(core: IstioCore) -> IstioCore:
    for pod in core.pods:
        pod.metadata.annotations = {"ambient.istio.io/redirection": "enabled"}
    return core


def test_ambient_pods_need_a_waypoint(valid_yaml: str) -> None:
    """ztunnel works below HTTP, so without a waypoint the fault would silently do nothing."""
    core = _ambient(IstioCore(pods=[make_pod("demo-a")]))
    with pytest.raises(EngineError, match="waypoint"):
        Mesh(core=core).engine.inject(_exp(valid_yaml))
    core.namespace_labels = {"istio.io/use-waypoint": "none"}
    with pytest.raises(EngineError, match="waypoint"):
        Mesh(core=core).engine.inject(_exp(valid_yaml))
    core.namespace_labels = {"istio.io/use-waypoint": "waypoint"}
    assert Mesh(core=core).engine.inject(_exp(valid_yaml)).targets
    # A Service's own label wins over its namespace's.
    core.services = [service(labels={"istio.io/use-waypoint": "none"})]
    with pytest.raises(EngineError, match="waypoint"):
        Mesh(core=core).engine.inject(_exp(valid_yaml))


# --- routing that is already there ------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "namespace", "covers"),
    [
        ("checkout", NS, True),
        ("Checkout", NS, True),
        ("checkout", "other", False),
        (f"checkout.{NS}", "other", True),
        (f"checkout.{NS}.svc", "other", True),
        (f"checkout.{NS}.svc.cluster.local", "other", True),
        (f"checkout.{NS}.svc.corp.example", "other", True),
        ("checkout.other.svc.cluster.local", NS, False),
        ("checkout.example.com", NS, False),
        ("*", "other", True),
        (f"*.{NS}.svc.cluster.local", "other", True),
        (f"*.{NS}.svc.corp.example", "other", True),
        ("*.svc.cluster.local", "other", True),
        ("*.local", "other", True),
        ("*.other.svc.cluster.local", "other", False),
        ("*.example.com", "other", False),
    ],
)
def test_which_hosts_cover_a_service(host: str, namespace: str, covers: bool) -> None:
    assert host_covers(host, namespace, "checkout", NS) is covers


@pytest.mark.parametrize("namespace", [NS, "other"])
def test_it_will_not_compete_with_another_virtual_service(valid_yaml: str, namespace: str) -> None:
    """Sidecars use only one per host, and Istio does not say which."""
    vs = virtual_service(namespace=namespace, hosts=[f"checkout.{NS}.svc.cluster.local"])
    mesh = Mesh(existing=[vs])
    with pytest.raises(EngineError, match=f"VirtualService {namespace}/checkout") as caught:
        mesh.engine.inject(_exp(valid_yaml))
    assert "patchExisting" in str(caught.value)
    assert mesh.writes == []


@pytest.mark.parametrize("spec", [{"gateways": ["shop/public"]}, {"hosts": ["cart"]}])
def test_routing_for_something_else_is_no_obstacle(valid_yaml: str, spec: dict[str, Any]) -> None:
    mesh = Mesh(existing=[virtual_service(**spec)])
    assert mesh.engine.inject(_exp(valid_yaml)).details["change"] == "created"


def test_a_virtual_service_another_run_left_says_so(valid_yaml: str) -> None:
    left = virtual_service("tremor-x-1", hosts=["checkout"])
    left["metadata"]["labels"] = {"app.kubernetes.io/managed-by": "tremor"}
    for fault in (DELAY, {**DELAY, "patchExisting": True}):
        with pytest.raises(EngineError, match="tremor recover"):
            Mesh(existing=[left]).engine.inject(_exp(valid_yaml, fault))


@pytest.mark.parametrize("plural", ["httproutes", "grpcroutes"])
def test_a_gateway_api_route_on_the_service_is_refused(valid_yaml: str, plural: str) -> None:
    """Istio calls mixing the two undefined."""
    mesh = Mesh()
    parents = [{"kind": "Service", "group": "", "name": "checkout"}]
    mesh.objects.routes[plural] = [{"metadata": {"name": "r"}, "spec": {"parentRefs": parents}}]
    with pytest.raises(EngineError, match="Gateway API"):
        mesh.engine.inject(_exp(valid_yaml))
    parents[0]["name"] = "cart"
    assert mesh.engine.inject(_exp(valid_yaml)).targets
    parents[0].update(name="checkout", kind="Gateway")
    assert Mesh().engine.inject(_exp(valid_yaml)).targets


# --- patching somebody else's --------------------------------------------------------------------


def test_with_patch_existing_the_fault_goes_on_every_route(valid_yaml: str) -> None:
    original = virtual_service()
    mesh = Mesh(existing=[original])
    injection = mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
    http = mesh.vs()["spec"]["http"]
    assert [r["fault"] for r in http] == [DELAY_BLOCK, DELAY_BLOCK]
    bare = [{k: v for k, v in r.items() if k != "fault"} for r in http]
    assert bare == original["spec"]["http"]
    assert len(mesh.objects.objects) == 1
    assert injection.details["change"] == "patched"
    assert injection.details["routes"] == "2 of 2"


def test_patch_existing_still_creates_when_there_is_nothing_to_patch(valid_yaml: str) -> None:
    mesh = Mesh()
    assert mesh.engine.inject(_exp(valid_yaml, patchExisting=True)).details["change"] == "created"


def test_the_ledger_holds_the_routes_as_they_were(valid_yaml: str) -> None:
    mesh = Mesh(existing=[virtual_service()])
    mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
    (action,) = mesh.recorded
    assert action.kind == "restore-virtual-service"
    assert json.loads(action.params["httpBefore"]) == virtual_service()["spec"]["http"]
    removes = json.loads(action.manual.split("'")[1])
    assert removes == [
        {"op": "remove", "path": "/spec/http/0/fault"},
        {"op": "remove", "path": "/spec/http/1/fault"},
    ]


def test_routes_that_reach_no_pod_are_left_alone(valid_yaml: str) -> None:
    """Istio refuses a fault beside a redirect or a direct response."""
    vs = virtual_service()
    vs["spec"]["http"].insert(0, {"redirect": {"uri": "/new"}})
    mesh = Mesh(existing=[vs])
    injection = mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
    assert "fault" not in mesh.vs()["spec"]["http"][0]
    assert injection.details["routes"] == "2 of 3"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"namespace": "other", "hosts": [f"checkout.{NS}"]}, "another namespace"),
        ({"hosts": ["checkout", "cart"]}, "also routes cart"),
        ({"hosts": ["*"]}, r"also routes \*"),
        ({"http": [{"delegate": {"name": "x"}}]}, "delegate"),
        ({"http": [{"fault": {"abort": {}}, "route": [{}]}]}, "already has a fault"),
        ({"http": [{"redirect": {"uri": "/"}}]}, "no HTTP route"),
        ({"http": []}, "no HTTP route"),
    ],
)
def test_what_it_will_not_patch(valid_yaml: str, changes: dict[str, Any], message: str) -> None:
    mesh = Mesh(existing=[virtual_service(**changes)])
    with pytest.raises(EngineError, match=message):
        mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
    assert mesh.writes == []


def test_two_for_the_same_host_are_not_guessed_between(valid_yaml: str) -> None:
    mesh = Mesh(existing=[virtual_service("a"), virtual_service("b")])
    with pytest.raises(EngineError, match="more than one"):
        mesh.engine.inject(_exp(valid_yaml, patchExisting=True))


def test_a_change_made_while_checking_stops_the_patch(valid_yaml: str) -> None:
    mesh = Mesh(existing=[virtual_service()])
    mesh.objects.before_patch = lambda: mesh.objects.add(mesh.vs())
    with pytest.raises(EngineError, match="changed while"):
        mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
    assert "fault" not in json.dumps(mesh.vs())


# --- ending it --------------------------------------------------------------------------------------


def test_restore_deletes_what_was_created_and_waits_for_the_proxies(valid_yaml: str) -> None:
    mesh, exp = Mesh(), _exp(valid_yaml)
    before = mesh.engine.snapshot(exp)
    mesh.engine.inject(exp)
    start = mesh.clock()
    result = mesh.engine.restore(exp, before)
    assert result.ok
    assert "deleted VirtualService" in result.detail
    assert mesh.objects.objects == {}
    assert mesh.clock() - start >= SETTLE_SECONDS
    assert result.waited_seconds >= SETTLE_SECONDS


def test_restore_puts_a_patched_one_back_exactly(valid_yaml: str) -> None:
    mesh, exp = Mesh(existing=[virtual_service()]), _exp(valid_yaml, patchExisting=True)
    mesh.engine.inject(exp)
    result = mesh.engine.restore(exp, None)
    assert result.ok, result.detail
    assert mesh.vs()["spec"] == virtual_service()["spec"]


def test_halt_ends_the_fault_and_can_be_repeated(valid_yaml: str) -> None:
    for existing in ([], [virtual_service()]):
        mesh, exp = Mesh(existing=existing), _exp(valid_yaml, patchExisting=True)
        injection = mesh.engine.inject(exp)
        assert mesh.engine.halt(injection)
        assert "fault" not in json.dumps(mesh.objects.objects)
        assert mesh.engine.halt(injection)
        assert mesh.engine.restore(exp, None).ok


def test_a_create_that_timed_out_is_still_undone(valid_yaml: str) -> None:
    mesh, exp = Mesh(), _exp(valid_yaml)
    create = mesh.objects.create_namespaced_custom_object

    def slow(*args: Any, **kwargs: Any) -> Any:
        create(*args, **kwargs)
        raise TimeoutError

    mesh.objects.create_namespaced_custom_object = slow  # type: ignore[method-assign]
    with pytest.raises(EngineError, match="timed out"):
        mesh.engine.inject(exp)
    assert mesh.engine.restore(exp, None).ok
    assert mesh.objects.objects == {}


def test_restore_keeps_trying_and_then_says_what_to_do(valid_yaml: str) -> None:
    mesh, exp = Mesh(), _exp(valid_yaml)
    mesh.engine.inject(exp)
    mesh.objects.fail["delete"] = ApiError(500, "etcd is away")
    assert mesh.engine.restore(exp, None).ok

    mesh = Mesh()
    mesh.engine.inject(exp)

    def broken(*_: Any, **__: Any) -> Any:
        raise ApiError(403, "forbidden")

    mesh.objects.delete_namespaced_custom_object = broken  # type: ignore[method-assign]
    result = mesh.engine.restore(exp, None)
    assert not result.ok
    assert "forbidden" in result.detail
    assert result.manual_actions == [mesh.recorded[0].manual]


def test_restore_without_an_injection_only_checks_the_pods(valid_yaml: str) -> None:
    mesh = Mesh()
    assert mesh.engine.restore(_exp(valid_yaml), None).ok
    assert mesh.writes == []
    assert mesh.clock() == 0


# --- was the fault there to the end? -----------------------------------------------------------------


def test_a_fault_that_is_still_there_raises_no_doubt(valid_yaml: str) -> None:
    for existing in ([], [virtual_service()]):
        mesh = Mesh(existing=existing)
        injection = mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
        assert mesh.engine.fault_doubt(injection) is None


def test_a_gitops_controller_putting_the_routes_back_is_noticed(valid_yaml: str) -> None:
    mesh = Mesh(existing=[virtual_service()])
    injection = mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
    mesh.objects.add({**virtual_service(), "metadata": mesh.vs()["metadata"]})
    doubt = mesh.engine.fault_doubt(injection)
    assert doubt is not None and "GitOps" in doubt


def test_losing_the_created_object_or_the_api_is_doubt_too(valid_yaml: str) -> None:
    mesh = Mesh()
    injection = mesh.engine.inject(_exp(valid_yaml))
    mesh.objects.fail["get"] = ApiError(500, "etcd is away")
    assert "etcd is away" in (mesh.engine.fault_doubt(injection) or "")
    mesh.objects.objects.clear()
    assert "gone" in (mesh.engine.fault_doubt(injection) or "")


# --- undo from the ledger, after the run died -----------------------------------------------------------


def _patched(valid_yaml: str) -> tuple[Mesh, UndoAction]:
    mesh = Mesh(existing=[virtual_service()])
    mesh.engine.inject(_exp(valid_yaml, patchExisting=True))
    return mesh, mesh.recorded[0]


def test_recover_deletes_a_created_one_once(valid_yaml: str) -> None:
    mesh = Mesh()
    mesh.engine.inject(_exp(valid_yaml))
    undo = created_undoer(mesh.objects)
    assert undo(mesh.recorded[0])[0] == "undone"
    assert undo(mesh.recorded[0])[0] == "already-undone"
    assert mesh.objects.objects == {}


def test_recover_restores_a_patched_one_once(valid_yaml: str) -> None:
    mesh, action = _patched(valid_yaml)
    undo = patched_undoer(mesh.objects)
    assert undo(action)[0] == "undone"
    assert mesh.vs()["spec"] == virtual_service()["spec"]
    assert undo(action)[0] == "already-undone"


def test_undo_keeps_what_others_changed_since(valid_yaml: str) -> None:
    mesh, action = _patched(valid_yaml)
    changed = copy.deepcopy(mesh.vs())
    changed["spec"]["http"][1]["timeout"] = "9s"
    changed["spec"]["http"].append({"name": "new", "route": [{}], "fault": ABORT_BLOCK})
    mesh.objects.add(changed)
    result, detail = patched_undoer(mesh.objects)(action)
    assert result == "undone"
    assert "changed since" in detail
    http = mesh.vs()["spec"]["http"]
    assert "fault" not in http[0]
    assert (http[1].get("fault"), http[1]["timeout"]) == (None, "9s")
    assert http[2]["fault"] == ABORT_BLOCK


def test_undo_leaves_alone_what_is_no_longer_ours(valid_yaml: str) -> None:
    mesh, action = _patched(valid_yaml)
    patched = mesh.vs()
    other = virtual_service()
    other["spec"]["http"].pop()
    mesh.objects.add({**other, "metadata": patched["metadata"]})
    assert patched_undoer(mesh.objects)(action)[0] == "left-alone"
    mesh.objects.add({**patched, "metadata": {**patched["metadata"], "uid": "new"}})
    assert patched_undoer(mesh.objects)(action)[0] == "left-alone"
    mesh.objects.objects.clear()
    assert patched_undoer(mesh.objects)(action)[0] == "left-alone"


def test_undo_reads_again_when_the_object_moves_under_it(valid_yaml: str) -> None:
    mesh, action = _patched(valid_yaml)
    mesh.objects.before_patch = lambda: mesh.objects.add(mesh.vs())
    assert patched_undoer(mesh.objects)(action)[0] == "undone"
    assert "fault" not in json.dumps(mesh.vs())
