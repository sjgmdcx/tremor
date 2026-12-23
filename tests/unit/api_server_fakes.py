"""Test doubles for what a fault on traffic to the API server reads first."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .fakes import FakeApiException, FakeCoreV1Api, matches_selector


def make_slice(
    addresses: list[str], port: int | None = 6443, name: str = "https"
) -> SimpleNamespace:
    return SimpleNamespace(
        endpoints=[SimpleNamespace(addresses=[a]) for a in addresses],
        ports=[SimpleNamespace(name=name, port=port)],
    )


@dataclass
class FakeDiscoveryApi:
    slices: list[SimpleNamespace] = field(default_factory=lambda: [make_slice(["192.0.2.10"])])
    error: Exception | None = None

    def list_namespaced_endpoint_slice(
        self, namespace: str, label_selector: str = "", **kw: Any
    ) -> Any:
        assert namespace == "default"
        assert matches_selector(label_selector, {"kubernetes.io/service-name": "kubernetes"})
        assert "kubernetes.io/service-name" in label_selector
        assert kw["_request_timeout"]
        if self.error is not None:
            raise self.error
        return SimpleNamespace(items=self.slices)


@dataclass
class ServicesCoreApi(FakeCoreV1Api):
    """A core API that also has Services: (namespace, name) to selector."""

    cluster_ip: str | None = "10.96.0.1"
    services: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    service_error: Exception | None = None

    def read_namespaced_service(self, name: str, namespace: str, **kw: Any) -> Any:
        assert kw["_request_timeout"]
        if self.service_error is not None:
            raise self.service_error
        if (namespace, name) == ("default", "kubernetes"):
            return SimpleNamespace(
                spec=SimpleNamespace(
                    cluster_ip=self.cluster_ip,
                    selector=None,
                    ports=[SimpleNamespace(name="https", port=443)],
                )
            )
        if (namespace, name) not in self.services:
            raise FakeApiException(404, "not found")
        selector = self.services[(namespace, name)]
        return SimpleNamespace(spec=SimpleNamespace(cluster_ip="10.96.0.9", selector=selector))


def make_webhook(
    *,
    name: str = "policy.example.com",
    service: tuple[str, str] | None = ("tremor-demo", "hook"),
    policy: str | None = "Fail",
    groups: list[str] | None = None,
    resources: list[str] | None = None,
) -> SimpleNamespace:
    ref = SimpleNamespace(namespace=service[0], name=service[1]) if service else None
    return SimpleNamespace(
        name=name,
        failure_policy=policy,
        client_config=SimpleNamespace(service=ref, url=None if ref else "https://hook.example"),
        rules=[
            SimpleNamespace(
                api_groups=["*"] if groups is None else groups,
                resources=["*"] if resources is None else resources,
            )
        ],
    )


@dataclass
class FakeAdmissionApi:
    validating: list[SimpleNamespace] = field(default_factory=list)
    mutating: list[SimpleNamespace] = field(default_factory=list)
    error: Exception | None = None

    def _list(self, webhooks: list[SimpleNamespace], kw: dict[str, Any]) -> Any:
        assert kw["_request_timeout"]
        if self.error is not None:
            raise self.error
        # The API leaves the list out when a configuration has no webhooks.
        empty = SimpleNamespace(metadata=SimpleNamespace(name="empty"), webhooks=None)
        full = SimpleNamespace(metadata=SimpleNamespace(name="hooks"), webhooks=webhooks)
        return SimpleNamespace(items=[empty, full])

    def list_validating_webhook_configuration(self, **kw: Any) -> Any:
        return self._list(self.validating, kw)

    def list_mutating_webhook_configuration(self, **kw: Any) -> Any:
        return self._list(self.mutating, kw)
