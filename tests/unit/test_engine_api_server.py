"""Network faults between chosen pods and the Kubernetes API server."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, Injection
from tremor.engines.chaos_mesh import ChaosMeshEngine
from tremor.schema import Experiment, parse_experiment

from .api_server_fakes import (
    FakeAdmissionApi,
    FakeDiscoveryApi,
    ServicesCoreApi,
    make_slice,
    make_webhook,
)
from .fakes import FakeApiException, FakeClock, FakeCustomObjectsApi, FakePolicyApi, make_pod

PARTITION = {"type": "network-partition", "peer": {"apiServer": True}}
FAULTS = [
    PARTITION,
    {"type": "network-latency", "latency": "2s", "peer": {"apiServer": True}},
    {"type": "network-loss", "percent": 30, "peer": {"apiServer": True}},
    {"type": "network-bandwidth", "rate": "1mbit", "peer": {"apiServer": True}},
]
HOOK = {("tremor-demo", "hook"): {"app": "demo"}}


def _exp(valid_yaml: str, fault: dict[str, Any] = PARTITION) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    return parse_experiment(yaml.safe_dump(data))


def _core(**kw: Any) -> ServicesCoreApi:
    pods = kw.pop("pods", None) or [make_pod(f"demo-{c}") for c in "abc"]
    return ServicesCoreApi(pods=pods, match_labels=True, **kw)


def _inject(
    exp: Experiment,
    core: ServicesCoreApi,
    *,
    discovery: FakeDiscoveryApi | None = None,
    admission: FakeAdmissionApi | None = None,
    dry_run: bool = False,
    custom: FakeCustomObjectsApi | None = None,
) -> tuple[Injection, FakeCustomObjectsApi]:
    custom = custom or FakeCustomObjectsApi(core=core)
    clock = FakeClock()
    engine = ChaosMeshEngine(
        core,
        custom,
        policy_v1=FakePolicyApi(),
        discovery_v1=discovery or FakeDiscoveryApi(),
        admission_v1=admission or FakeAdmissionApi(),
        sleep=clock.sleep,
        clock=clock,
    )
    return engine.inject(exp, dry_run=dry_run), custom


def _refused(exp: Experiment, core: ServicesCoreApi, match: str, **kw: Any) -> None:
    for dry_run in (True, False):
        custom = FakeCustomObjectsApi(core=core)
        with pytest.raises(EngineError, match=match):
            _inject(exp, core, dry_run=dry_run, custom=custom, **kw)
        assert custom.created == []


def _with_env(name: str, *env: tuple[str, str | None]) -> SimpleNamespace:
    pod = make_pod(name)
    pod.spec.containers[0].env = [SimpleNamespace(name=n, value=v) for n, v in env]
    return pod


# --- where the API server is ----------------------------------------------------------


@pytest.mark.parametrize("fault", FAULTS, ids=lambda f: f["type"])
def test_both_the_service_and_the_real_addresses_are_hit(
    valid_yaml: str, fault: dict[str, Any]
) -> None:
    """kube-proxy rewrites the Service address after the packet leaves the pod. Cilium's
    socket load balancer rewrites it before. Naming one alone would do nothing on the other."""
    found = FakeDiscoveryApi([make_slice(["192.0.2.10", "192.0.2.11"], 443)])
    injection, custom = _inject(_exp(valid_yaml, fault), _core(), discovery=found)
    (body,) = custom.created
    # The real addresses carry the port: on a self-managed cluster they are nodes, and the
    # kubelet's probes come from there.
    want = ["10.96.0.1/32", "192.0.2.10:443", "192.0.2.11:443"]
    assert body["spec"]["externalTargets"] == want
    assert "target" not in body["spec"]
    assert body["spec"]["direction"] == ("both" if fault is PARTITION else "to")
    assert injection.details["apiServer"] == want


def test_ipv6_addresses_are_written_so_the_port_is_clear(valid_yaml: str) -> None:
    found = FakeDiscoveryApi([make_slice(["2001:db8::10"], 443)])
    _, custom = _inject(_exp(valid_yaml), _core(cluster_ip="fd00::1"), discovery=found)
    assert custom.created[0]["spec"]["externalTargets"] == ["fd00::1/128", "[2001:db8::10]:443"]


def test_a_pod_given_the_api_servers_name_is_cut_off_from_that_too(valid_yaml: str) -> None:
    """AKS sets this on system pods, and on any pod with an annotation."""
    name = "demo-abc.hcp.westeurope.azmk8s.io"
    core = _core(
        pods=[
            _with_env("demo-a", ("KUBERNETES_SERVICE_HOST", name)),
            _with_env("demo-b", ("KUBERNETES_SERVICE_HOST", name), ("OTHER", None)),
            _with_env(
                "demo-c", ("KUBERNETES_SERVICE_HOST", name), ("KUBERNETES_SERVICE_PORT", "6443")
            ),
        ]
    )
    injection, _ = _inject(_exp(valid_yaml), core)
    assert injection.details["apiServer"] == [
        "10.96.0.1/32",
        "192.0.2.10:6443",
        f"{name}:443",
        f"{name}:6443",
    ]


@pytest.mark.parametrize("value", [None, "", "$(NODE_IP)"])
def test_an_address_that_cannot_be_read_from_the_pod_is_refused(
    valid_yaml: str, value: str | None
) -> None:
    core = _core(pods=[_with_env("demo-a", ("KUBERNETES_SERVICE_HOST", value))])
    _refused(_exp(valid_yaml), core, "demo-a.*KUBERNETES_SERVICE_HOST")


def test_unknown_addresses_are_refused(valid_yaml: str) -> None:
    exp = _exp(valid_yaml)
    denied = FakeApiException(403, "forbidden")
    _refused(exp, _core(), "address.*forbidden", discovery=FakeDiscoveryApi(error=denied))
    _refused(exp, _core(service_error=denied), "address.*forbidden")
    for slices in ([], [make_slice([])], [make_slice(["192.0.2.10"], None)]):
        _refused(exp, _core(), "address", discovery=FakeDiscoveryApi(slices))
    _refused(exp, _core(cluster_ip=None), "address")


def test_without_the_clients_it_is_refused(valid_yaml: str) -> None:
    core = _core()
    engine = ChaosMeshEngine(core, FakeCustomObjectsApi(core=core), policy_v1=FakePolicyApi())
    with pytest.raises(EngineError, match="no client"):
        engine.inject(_exp(valid_yaml))


def test_a_dry_run_shows_the_addresses_and_creates_nothing(valid_yaml: str) -> None:
    injection, custom = _inject(_exp(valid_yaml), _core(), dry_run=True)
    assert injection.details["apiServer"] == ["10.96.0.1/32", "192.0.2.10:6443"]
    assert custom.created == []


def test_other_peers_read_none_of_this(valid_yaml: str) -> None:
    denied = FakeApiException(403, "forbidden")
    fault = {"type": "network-partition", "peer": {"cidrs": ["203.0.113.0/24"]}}
    injection, _ = _inject(
        _exp(valid_yaml, fault),
        _core(service_error=denied),
        discovery=FakeDiscoveryApi(error=denied),
        admission=FakeAdmissionApi(error=denied),
    )
    assert "apiServer" not in injection.details


# --- the way back stays open ------------------------------------------------------------


@pytest.mark.parametrize(
    "labels",
    [
        {"app.kubernetes.io/name": "litmus"},
        {"app.kubernetes.io/part-of": "litmus"},
        {"app.kubernetes.io/name": "chaos-mesh"},
        {"app.kubernetes.io/part-of": "chaos-mesh"},
        {"app.kubernetes.io/name": "tremor"},
        {"k8s-app": "konnectivity-agent"},
    ],
)
@pytest.mark.parametrize(
    "fault", [PARTITION, {"type": "network-partition"}], ids=["api-server", "everything"]
)
def test_pods_that_undo_the_fault_are_refused(
    valid_yaml: str, labels: dict[str, str], fault: dict[str, Any]
) -> None:
    pods = [make_pod("demo-a"), make_pod("demo-x", labels={"app": "demo", **labels})]
    _refused(_exp(valid_yaml, fault), _core(pods=pods), "demo-x.*undo")


@pytest.mark.parametrize(
    ("groups", "resources"),
    [
        (["*"], ["*"]),
        (["chaos-mesh.org"], ["podnetworkchaos"]),
        (["litmuschaos.io"], ["chaosresults"]),
        (["*"], ["*/*"]),
        (["coordination.k8s.io"], ["leases"]),
        ([""], ["pods", "configmaps"]),
    ],
)
@pytest.mark.parametrize("kind", ["validating", "mutating"])
@pytest.mark.parametrize("policy", ["Fail", None])
def test_a_webhook_that_could_block_the_clean_up_is_refused(
    valid_yaml: str, groups: list[str], resources: list[str], kind: str, policy: str | None
) -> None:
    """A controller that loses the API server often exits, and its webhook goes with it. With
    failurePolicy Fail the API server would then refuse the writes that end the fault."""
    hook = make_webhook(groups=groups, resources=resources, policy=policy)
    admission = FakeAdmissionApi()
    getattr(admission, kind).append(hook)
    _refused(
        _exp(valid_yaml), _core(services=HOOK), "policy.example.com.*undo", admission=admission
    )


@pytest.mark.parametrize(
    "hook",
    [
        make_webhook(policy="Ignore"),
        make_webhook(groups=["apps"]),
        make_webhook(groups=[""], resources=["pods"]),
        make_webhook(service=("other", "hook")),
        make_webhook(service=("tremor-demo", "someone-else")),
        make_webhook(service=("tremor-demo", "gone")),
        make_webhook(service=("tremor-demo", "no-selector")),
        make_webhook(service=None),
    ],
)
def test_webhooks_that_cannot_block_the_clean_up_are_fine(
    valid_yaml: str, hook: SimpleNamespace
) -> None:
    services = {
        **HOOK,
        ("tremor-demo", "someone-else"): {"app": "db"},
        ("tremor-demo", "no-selector"): {},
    }
    _, custom = _inject(
        _exp(valid_yaml), _core(services=services), admission=FakeAdmissionApi(validating=[hook])
    )
    assert len(custom.created) == 1


def test_webhooks_that_cannot_be_read_are_refused(valid_yaml: str) -> None:
    denied = FakeAdmissionApi(error=FakeApiException(403, "forbidden"))
    _refused(_exp(valid_yaml), _core(), "webhook.*forbidden", admission=denied)


def test_a_fault_that_will_not_clear_says_what_does_clear_it(valid_yaml: str) -> None:
    """On CRI-O, Chaos Mesh cannot reach the network of a pod whose container is down."""
    core = _core()
    custom = FakeCustomObjectsApi(core=core, delete_delay_gets=None)
    clock = FakeClock()
    engine = ChaosMeshEngine(
        core,
        custom,
        policy_v1=FakePolicyApi(),
        discovery_v1=FakeDiscoveryApi(),
        admission_v1=FakeAdmissionApi(),
        sleep=clock.sleep,
        clock=clock,
    )
    exp = _exp(valid_yaml)
    before = engine.snapshot(exp)
    engine.inject(exp)
    result = engine.restore(exp, before)
    assert not result.ok
    assert "deleting the affected pods also ends it" in result.detail
