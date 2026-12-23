"""Kubernetes probes: read one number from the API server and compare it."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest
from urllib3.exceptions import NewConnectionError, ReadTimeoutError

from tremor.engines.base import EngineError
from tremor.kubeprobes import Apis, KubernetesReader
from tremor.probes import ProbeOutcome, Prober
from tremor.schema import BlastRadius, KubernetesProbe
from tremor.symptoms import Symptom

from .fakes import FakeApiException

RADIUS = BlastRadius(namespace="shop", label_selector="app=demo")


class FakeApi:
    """Answers every read with ``answer``, or raises it if it is an exception."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple[Any, ...]] = []
        self.timeouts: list[float] = []

    def __getattr__(self, method: str) -> Any:
        def call(*args: Any, _request_timeout: float, **kw: Any) -> Any:
            self.calls.append((method, *args, *kw.values()))
            self.timeouts.append(_request_timeout)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        return call


def pod(name: str, restarts: dict[str, int] | None, init: dict[str, int] | None = None) -> NS:
    def statuses(counts: dict[str, int] | None) -> list[NS] | None:
        if counts is None:
            return None
        return [NS(name=c, restart_count=n) for c, n in counts.items()]

    return NS(
        metadata=NS(name=name, uid=f"uid-{name}"),
        status=NS(container_statuses=statuses(restarts), init_container_statuses=statuses(init)),
    )


def probe(check: str, comparator: str, threshold: int, **fields: Any) -> KubernetesProbe:
    return KubernetesProbe.model_validate(
        {
            "type": "kubernetes",
            "name": "p",
            "check": check,
            "comparator": comparator,
            "threshold": threshold,
            **fields,
        }
    )


def replicas(comparator: str = ">=", threshold: int = 2, **fields: Any) -> KubernetesProbe:
    workload = {"kind": "Deployment", "name": "demo"}
    return probe("available-replicas", comparator, threshold, **{"workload": workload, **fields})


def reader(api: FakeApi) -> KubernetesReader:
    return KubernetesReader(RADIUS, connect=lambda: Apis(api, api, api))


def workload(available: int | None, wanted: int = 3) -> NS:
    return NS(spec=NS(replicas=wanted), status=NS(available_replicas=available))


def budget(allowed: int, generation: int = 4, observed: int | None = 4) -> NS:
    return NS(
        metadata=NS(generation=generation),
        status=NS(disruptions_allowed=allowed, observed_generation=observed),
    )


# --- available replicas -----------------------------------------------------------


def test_available_replicas_come_from_the_workload_status() -> None:
    api = FakeApi(workload(3))
    outcome = reader(api).evaluate(replicas(timeoutSeconds=2))
    assert outcome == ProbeOutcome(ok=True, detail="value 3 >= 2 (3 replicas wanted)")
    assert api.calls == [("read_namespaced_deployment", "demo", "shop")]
    assert api.timeouts == [2]


def test_too_few_replicas_fail_with_a_symptom() -> None:
    outcome = reader(FakeApi(workload(1))).evaluate(replicas())
    assert not outcome.ok
    assert outcome.detail == "value 1 not >= 2 (3 replicas wanted)"
    assert outcome.symptom is Symptom.KUBERNETES_THRESHOLD


def test_a_workload_with_nothing_available_counts_as_zero() -> None:
    """The API server leaves availableReplicas out when it is zero."""
    outcome = reader(FakeApi(workload(None))).evaluate(replicas())
    assert outcome.detail.startswith("value 0 not >= 2")


def test_a_stateful_set_in_another_namespace() -> None:
    api = FakeApi(workload(3))
    db = {"kind": "StatefulSet", "name": "db"}
    assert reader(api).evaluate(replicas(workload=db, namespace="data")).ok
    assert api.calls == [("read_namespaced_stateful_set", "db", "data")]


# --- disruptions allowed ----------------------------------------------------------


def test_disruptions_allowed_come_from_the_budget() -> None:
    api = FakeApi(budget(1))
    check = probe("disruptions-allowed", ">=", 1, podDisruptionBudget="demo")
    assert reader(api).evaluate(check).ok
    assert api.calls == [("read_namespaced_pod_disruption_budget", "demo", "shop")]
    api.answer = budget(0)
    outcome = reader(api).evaluate(check)
    assert outcome.detail == "value 0 not >= 1"
    assert outcome.symptom is Symptom.KUBERNETES_THRESHOLD


@pytest.mark.parametrize("observed", [None, 3])
def test_a_budget_its_controller_has_not_caught_up_with_is_not_trusted(
    observed: int | None,
) -> None:
    check = probe("disruptions-allowed", ">=", 1, podDisruptionBudget="demo")
    outcome = reader(FakeApi(budget(1, generation=4, observed=observed))).evaluate(check)
    assert not outcome.ok
    assert outcome.symptom is Symptom.PROBE_INVALID_RESULT


# --- restarts ---------------------------------------------------------------------

NO_RESTARTS = probe("restart-count", "<=", 0)


def test_restarts_from_before_the_run_do_not_count() -> None:
    api = FakeApi(NS(items=[pod("a", {"web": 7}), pod("b", {"web": 0})]))
    read = reader(api)
    assert read.evaluate(NO_RESTARTS).detail == "value 0 <= 0"
    assert api.calls == [("list_namespaced_pod", "shop", "app=demo")]

    api.answer = NS(items=[pod("a", {"web": 8}), pod("b", {"web": 0})])
    outcome = read.evaluate(NO_RESTARTS)
    assert outcome.detail == "value 1 not <= 0 (a/web)"
    assert outcome.symptom is Symptom.KUBERNETES_THRESHOLD


def test_restarts_of_new_pods_count_and_those_of_deleted_pods_are_kept() -> None:
    api = FakeApi(NS(items=[pod("a", {"web": 0})]))
    read = reader(api)
    read.evaluate(NO_RESTARTS)
    api.answer = NS(items=[pod("a", {"web": 1}), pod("b", {"web": 2}, init={"proxy": 1})])
    assert read.evaluate(NO_RESTARTS).detail == "value 4 not <= 0 (a/web, b/proxy, b/web)"
    # Every pod is gone for a moment: the count neither drops nor errors.
    api.answer = NS(items=[])
    assert read.evaluate(NO_RESTARTS).detail.startswith("value 4 not <= 0")


def test_many_restarted_containers_are_not_all_listed() -> None:
    api = FakeApi(NS(items=[pod("a", None)]))
    read = reader(api)
    read.evaluate(NO_RESTARTS)
    api.answer = NS(items=[pod(f"p{n}", {"web": 1}) for n in range(5)])
    detail = read.evaluate(NO_RESTARTS).detail
    assert detail == "value 5 not <= 0 (p0/web, p1/web, p2/web and 2 more)"


def test_a_selector_that_matches_nothing_does_not_pass() -> None:
    outcome = reader(FakeApi(NS(items=[]))).evaluate(NO_RESTARTS)
    assert not outcome.ok
    assert outcome.symptom is Symptom.PROBE_INVALID_RESULT
    assert "app=demo" in outcome.detail


def test_two_restart_probes_count_apart() -> None:
    api = FakeApi(NS(items=[pod("a", {"web": 0})]))
    read = reader(api)
    other = probe("restart-count", "<=", 0, name="other", labelSelector="app=other")
    read.evaluate(NO_RESTARTS)
    api.answer = NS(items=[pod("a", {"web": 1})])
    assert read.evaluate(other).ok  # its own first look
    assert api.calls[-1] == ("list_namespaced_pod", "shop", "app=other")
    assert not read.evaluate(NO_RESTARTS).ok


# --- the API server says no ---------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "symptom", "says"),
    [
        (FakeApiException(404, "Not Found"), Symptom.PROBE_HTTP_STATUS, "404"),
        (
            FakeApiException(403, "Forbidden"),
            Symptom.PROBE_HTTP_STATUS,
            "probes.kubernetes.namespaces",
        ),
        (
            ReadTimeoutError(None, "/", "Read timed out."),  # type: ignore[arg-type]
            Symptom.PROBE_TIMEOUT,
            "timed out after 5s",
        ),
        (
            NewConnectionError(None, "refused"),  # type: ignore[arg-type]
            Symptom.PROBE_CONNECTION_ERROR,
            "refused",
        ),
    ],
)
def test_an_api_error_is_a_failed_check(error: Exception, symptom: Symptom, says: str) -> None:
    outcome = reader(FakeApi(error)).evaluate(replicas())
    assert not outcome.ok
    assert outcome.symptom is symptom
    assert says in outcome.detail


def test_a_cluster_that_cannot_be_reached_is_a_failed_check() -> None:
    def connect() -> Apis:
        raise EngineError("cannot load the kubeconfig")

    outcome = KubernetesReader(RADIUS, connect=connect).evaluate(replicas())
    assert not outcome.ok
    assert outcome.symptom is Symptom.PROBE_CONNECTION_ERROR
    assert "kubeconfig" in outcome.detail


# --- through the prober ---------------------------------------------------------------


def test_the_prober_hands_kubernetes_probes_to_the_reader() -> None:
    assert Prober(kubernetes=reader(FakeApi(workload(3)))).evaluate(replicas()).ok


def test_a_prober_without_a_cluster_fails_the_check() -> None:
    outcome = Prober().evaluate(replicas())
    assert not outcome.ok
    assert "no cluster" in outcome.detail


def test_a_failed_read_is_not_retried_behind_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """The client's own retries would turn a 5 second timeout into 20."""
    from kubernetes import client

    from tremor import kube, kubeprobes

    monkeypatch.setattr(kube, "load_config", lambda _: None)
    apis = kubeprobes.connect("kind-tremor")
    assert isinstance(apis.core, client.CoreV1Api)
    pool = apis.core.api_client.rest_client.pool_manager
    assert pool.connection_pool_kw["retries"].total is False


# --- the blast radius's pods ------------------------------------------------------------


def test_restarts_are_counted_in_the_blast_radius_as_it_is_written() -> None:
    radius = BlastRadius.model_validate(
        {
            "namespace": "shop",
            "workloadRef": {"kind": "StatefulSet", "name": "db"},
            "excludeLabels": ["tier=canary"],
        }
    )
    selector = NS(match_labels={"app": "db"}, match_expressions=None)
    apps = FakeApi(NS(spec=NS(selector=selector)))
    core = FakeApi(NS(items=[pod("db-0", {"db": 0})]))
    watch = KubernetesReader(radius, connect=lambda: Apis(core, apps, core))
    for _ in range(2):
        assert watch.evaluate(probe("restart-count", "<=", 0)).ok
    assert core.calls == [("list_namespaced_pod", "shop", "app=db,tier!=canary")] * 2
    # The selector of a workload cannot change, so it is read once.
    assert apps.calls == [("read_namespaced_stateful_set", "db", "shop")]


def test_a_workload_that_is_not_there_is_a_failed_check() -> None:
    radius = BlastRadius.model_validate(
        {"namespace": "shop", "workloadRef": {"kind": "Deployment", "name": "gone"}}
    )
    api = FakeApi(FakeApiException(404, "Not Found"))
    outcome = KubernetesReader(radius, connect=lambda: Apis(api, api, api)).evaluate(
        probe("restart-count", "<=", 0)
    )
    assert not outcome.ok
    assert "deployment/gone not found" in outcome.detail
