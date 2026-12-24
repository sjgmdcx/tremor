"""An in-memory stand-in for the API server, holding Services, pods and VirtualServices."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .fakes import FakeCoreV1Api

NS = "tremor-demo"


class ApiError(Exception):
    def __init__(self, status: int, reason: str = "refused") -> None:
        super().__init__(f"{status} {reason}")
        self.status = status


def service(
    name: str = "checkout",
    *,
    selector: dict[str, str] | None = None,
    ports: list[tuple[str | None, str | None]] | None = None,
    kind: str = "ClusterIP",
    labels: dict[str, str] | None = None,
) -> Any:
    """``ports`` are pairs of port name and appProtocol."""
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels=labels),
        spec=SimpleNamespace(
            type=kind,
            selector={"app": "demo"} if selector is None else selector,
            ports=[
                SimpleNamespace(name=n, app_protocol=p, protocol="TCP", port=80 + i)
                for i, (n, p) in enumerate(ports or [("http", None)])
            ],
        ),
    )


def virtual_service(
    name: str = "checkout",
    *,
    namespace: str = NS,
    hosts: list[str] | None = None,
    **spec: Any,
) -> dict[str, Any]:
    routes = [
        {
            "match": [{"uri": {"prefix": "/v2"}}],
            "route": [{"destination": {"host": "checkout", "subset": "v2"}}],
            "retries": {"attempts": 3},
        },
        {"route": [{"destination": {"host": "checkout"}}], "timeout": "2s"},
    ]
    return {
        "apiVersion": "networking.istio.io/v1",
        "kind": "VirtualService",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"hosts": hosts or ["checkout"], "http": routes, **spec},
    }


@dataclass
class IstioCore(FakeCoreV1Api):
    services: list[Any] = field(default_factory=lambda: [service()])
    namespace_labels: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.match_labels = True

    def read_namespaced_service(self, name: str, namespace: str, **_: Any) -> Any:
        for found in self.services:
            if (found.metadata.name, namespace) == (name, NS):
                return found
        raise ApiError(404, "not found")

    def read_namespace(self, name: str, **_: Any) -> Any:
        return SimpleNamespace(metadata=SimpleNamespace(name=name, labels=self.namespace_labels))


@dataclass
class IstioObjects:
    """The parts of ``CustomObjectsApi`` the engine uses, with versions like the API server."""

    objects: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    #: Gateway API routes, by plural.
    routes: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    #: Raised by the next call of that name.
    fail: dict[str, Exception] = field(default_factory=dict)
    #: Runs just before a patch lands, to stand in for somebody else's change.
    before_patch: Any = None
    installed: bool = True
    _version: int = 0

    def add(self, vs: dict[str, Any]) -> dict[str, Any]:
        self._version += 1
        stored = copy.deepcopy(vs)
        meta = stored["metadata"]
        meta.setdefault("uid", f"uid-{self._version}")
        meta["resourceVersion"] = str(self._version)
        self.objects[meta["namespace"], meta["name"]] = stored
        return stored

    def _start(self, call: str, dry_run: str | None = None) -> None:
        self.calls.append(f"{call}{' (dry run)' if dry_run else ''}")
        if call in self.fail:
            raise self.fail.pop(call)
        if not self.installed:
            raise ApiError(404, "the server could not find the requested resource")

    def _get(self, namespace: str, name: str) -> dict[str, Any]:
        if (namespace, name) not in self.objects:
            raise ApiError(404, "not found")
        return self.objects[namespace, name]

    def list_cluster_custom_object(self, group: str, version: str, plural: str, **_: Any) -> Any:
        assert (group, version, plural) == ("networking.istio.io", "v1", "virtualservices")
        self._start("list")
        return {"items": copy.deepcopy(list(self.objects.values()))}

    def list_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, **_: Any
    ) -> Any:
        assert (group, version, namespace) == ("gateway.networking.k8s.io", "v1", NS)
        if plural not in self.routes:
            raise ApiError(404, "the server could not find the requested resource")
        return {"items": self.routes[plural]}

    def get_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **_: Any
    ) -> Any:
        self._start("get")
        return copy.deepcopy(self._get(namespace, name))

    def create_namespaced_custom_object(
        self,
        group: str,
        version: str,
        namespace: str,
        plural: str,
        body: dict[str, Any],
        *,
        dry_run: str | None = None,
        **_: Any,
    ) -> Any:
        self._start("create", dry_run)
        assert body["metadata"]["namespace"] == namespace
        return body if dry_run else copy.deepcopy(self.add(body))

    def delete_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **_: Any
    ) -> Any:
        self._start("delete")
        self._get(namespace, name)
        del self.objects[namespace, name]
        return {}

    def patch_namespaced_custom_object(
        self,
        group: str,
        version: str,
        namespace: str,
        plural: str,
        name: str,
        body: Any,
        *,
        dry_run: str | None = None,
        **_: Any,
    ) -> Any:
        # The Python client sends a dict as a JSON Patch too, which the API server refuses.
        assert isinstance(body, list)
        self._start("patch", dry_run)
        if self.before_patch is not None:
            change, self.before_patch = self.before_patch, None
            change()
        changed = copy.deepcopy(self._get(namespace, name))
        for op in body:
            *parents, last = op["path"].strip("/").split("/")
            at: Any = changed
            for part in parents:
                at = at[int(part)] if isinstance(at, list) else at[part]
            if op["path"] == "/metadata/resourceVersion":
                if op["value"] != changed["metadata"]["resourceVersion"]:
                    raise ApiError(409, "conflict")
            elif op["op"] == "remove":
                del at[last]
            else:
                at[last] = op["value"]
        return changed if dry_run else copy.deepcopy(self.add(changed))
