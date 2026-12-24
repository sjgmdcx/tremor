"""A route behind Envoy Gateway, and an API server and controller that act like the real ones."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .fakes import FakeApiException, FakeCoreV1Api, make_pod

NS = "tremor-demo"
POLICIES = "backendtrafficpolicies"
CONTROLLER = "gateway.envoyproxy.io/gatewayclass-controller"


def make_route(
    *backends: dict[str, Any], labels: dict[str, str] | None = None, kind: str = "HTTPRoute"
) -> dict[str, Any]:
    refs = list(backends) or [{"name": "demo", "port": 80}]
    return {
        "apiVersion": "gateway.networking.k8s.io/v1",
        "kind": kind,
        "metadata": {"name": "shop", "namespace": NS, "labels": labels or {}},
        "spec": {"parentRefs": [{"name": "eg"}], "rules": [{"backendRefs": refs}]},
    }


def make_policy(name: str = "team-policy", **spec: Any) -> dict[str, Any]:
    return {"metadata": {"name": name, "namespace": NS}, "spec": spec}


@dataclass
class GatewayCoreApi(FakeCoreV1Api):
    """Pods, and Services by name with the selector of each."""

    match_labels: bool = True
    services: dict[str, dict[str, str] | None] = field(
        default_factory=lambda: {"demo": {"app": "demo"}, "db": {"app": "db"}}
    )

    def read_namespaced_service(self, name: str, namespace: str, **kw: Any) -> Any:
        self.kwargs_seen.append(kw)
        if name not in self.services:
            raise FakeApiException(404, "Not Found")
        return SimpleNamespace(spec=SimpleNamespace(selector=self.services[name]))


def core() -> GatewayCoreApi:
    demo = [make_pod(f"demo-{c}") for c in "abc"]
    return GatewayCoreApi(pods=[*demo, make_pod("db-0", labels={"app": "db"})])


@dataclass
class FakeGatewayApi:
    """Routes and BackendTrafficPolicies. Accepts a policy as Envoy Gateway does."""

    routes: dict[tuple[str, str], dict[str, Any]] = field(
        default_factory=lambda: {
            ("httproutes", "shop"): make_route(),
            ("grpcroutes", "shop"): make_route(kind="GRPCRoute"),
        }
    )
    policies: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: One list of conditions for each Gateway. None: the controller never answers.
    verdicts: list[list[dict[str, Any]]] | None = field(
        default_factory=lambda: [[{"type": "Accepted", "status": "True"}]]
    )
    #: Reads that still show no status.
    slow_reads: int = 0
    fail_create: Exception | None = None
    #: Store the policy before raising ``fail_create``, like a request that timed out.
    create_then_fail: bool = False
    fail_delete: Exception | None = None
    installed: bool = True
    #: A deleted policy stays visible.
    stuck: bool = False
    created: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    kwargs_seen: list[dict[str, Any]] = field(default_factory=list)

    def _seen(self, group: str, version: str, plural: str, kw: dict[str, Any]) -> None:
        self.kwargs_seen.append(kw)
        want = (
            ("gateway.envoyproxy.io", "v1alpha1")
            if plural == POLICIES
            else ("gateway.networking.k8s.io", "v1")
        )
        assert (group, version) == want

    def get_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **kw: Any
    ) -> dict[str, Any]:
        self._seen(group, version, plural, kw)
        assert namespace == NS
        if plural != POLICIES:
            if (plural, name) not in self.routes:
                raise FakeApiException(404, "Not Found")
            return copy.deepcopy(self.routes[(plural, name)])
        if name not in self.policies:
            raise FakeApiException(404, "Not Found")
        policy = copy.deepcopy(self.policies[name])
        if self.slow_reads > 0:
            self.slow_reads -= 1
            return policy
        if self.verdicts is not None:
            policy["status"] = {
                "ancestors": [
                    {
                        "ancestorRef": {"kind": "Gateway", "name": f"eg-{i}", "namespace": "infra"},
                        "controllerName": CONTROLLER,
                        "conditions": [{"observedGeneration": 1, **c} for c in conditions],
                    }
                    for i, conditions in enumerate(self.verdicts)
                ]
            }
        return policy

    def list_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, **kw: Any
    ) -> dict[str, Any]:
        self._seen(group, version, plural, kw)
        if not self.installed:
            raise FakeApiException(404, "Not Found")
        return {"items": copy.deepcopy(list(self.policies.values()))}

    def create_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, body: dict[str, Any], **kw: Any
    ) -> dict[str, Any]:
        self._seen(group, version, plural, kw)
        if self.fail_create is not None and not self.create_then_fail:
            raise self.fail_create
        self.created.append(body)
        stored = copy.deepcopy(body)
        stored["metadata"]["generation"] = 1
        self.policies[body["metadata"]["name"]] = stored
        if self.fail_create is not None:
            raise self.fail_create
        return copy.deepcopy(stored)

    def delete_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **kw: Any
    ) -> dict[str, Any]:
        self._seen(group, version, plural, kw)
        if self.fail_delete is not None:
            raise self.fail_delete
        if name not in self.policies:
            raise FakeApiException(404, "Not Found")
        self.deleted.append(name)
        if not self.stuck:
            del self.policies[name]
        return {}
