"""Toxiproxy pods, and an API server that passes calls on to them and runs Jobs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from .fakes import FakeCoreV1Api, make_pod

NS = "tremor-demo"
HOME = "tremor-system"


class ApiError(Exception):
    def __init__(self, status: int, text: str = "no") -> None:
        super().__init__(f"({status}) {text}")
        self.status = status


def proxy_pod(name: str = "toxiproxy-a", ip: str | None = "10.0.0.1", **kw: Any) -> Any:
    pod = make_pod(name, labels={"app": "toxiproxy"}, **kw)
    pod.status.pod_ip = ip
    return pod


class ProxyCore(FakeCoreV1Api):
    """The demo's own pods, and one Service in front of the Toxiproxy pods."""

    def __init__(self, proxies: list[Any], selector: Any = None) -> None:
        super().__init__(pods=[make_pod("demo-a"), make_pod("demo-b"), *proxies], match_labels=True)
        self.selector = {"app": "toxiproxy"} if selector is None else selector

    def read_namespaced_service(self, name: str, namespace: str, **_: Any) -> Any:
        if (namespace, name) != (NS, "toxiproxy"):
            raise ApiError(404)
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name), spec=SimpleNamespace(selector=self.selector)
        )


class FakeToxiproxies:
    """Toxiproxy's API in each pod, behaving as version 2.13 does. Records every call."""

    def __init__(self, *pods: str, version: str = "2.13.0") -> None:
        self.version = version
        self.toxics: dict[str, list[dict[str, Any]]] = {p: [] for p in pods or ("toxiproxy-a",)}
        self.enabled = True
        #: (method, pod, path) of every call that could change something.
        self.writes: list[tuple[str, str, str]] = []
        #: Pod to the status, or the exception, its next calls meet.
        self.broken: dict[str, int | Exception] = {}
        self.port = 8474

    def call(
        self,
        method: str,
        namespace: str,
        pod: str,
        port: int,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        assert (namespace, port) == (NS, self.port)
        if method != "GET":
            self.writes.append((method, pod, path))
        broken = self.broken.get(pod)
        if isinstance(broken, Exception):
            raise broken
        if broken is not None:
            return broken, {"error": "broken", "message": "broken"}
        if pod not in self.toxics:
            return 404, {"kind": "Status", "message": f'pods "{pod}" not found'}
        toxics = self.toxics[pod]
        if path == "/version":
            return 200, {"version": self.version}
        parts = path.strip("/").split("/")
        if parts[:2] != ["proxies", "redis"]:
            return 404, {"error": "proxy not found", "status": 404}
        if len(parts) == 2:
            return 200, {
                "name": "redis",
                "listen": "[::]:6379",
                "upstream": "redis:6379",
                "enabled": self.enabled,
                "toxics": list(toxics),
            }
        if method == "POST" and len(parts) == 3:
            assert body is not None
            toxics.append(body)
            return 200, body
        found = [t for t in toxics if t["name"] == parts[3]]
        if not found:
            return 404, {"error": "toxic not found", "status": 404}
        if method == "DELETE":
            toxics.remove(found[0])
            return 204, None
        return 200, found[0]


class FakeJobs:
    """``BatchV1Api``. A Job is ready at its second read, unless it is ``stuck``."""

    def __init__(self) -> None:
        self.jobs: dict[tuple[str, str], dict[str, Any]] = {}
        self.stuck = False
        self.skew = timedelta(0)
        self.create_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.deleted: list[str] = []
        self.reads = 0

    def create_namespaced_job(self, namespace: str, body: dict[str, Any], **_: Any) -> Any:
        if self.create_error is not None:
            raise self.create_error
        self.jobs[namespace, body["metadata"]["name"]] = body
        created = datetime.now(timezone.utc) + self.skew
        return SimpleNamespace(metadata=SimpleNamespace(creation_timestamp=created))

    def read_namespaced_job(self, name: str, namespace: str, **_: Any) -> Any:
        if (namespace, name) not in self.jobs:
            raise ApiError(404)
        self.reads += 1
        ready = 0 if self.stuck or self.reads < 2 else 1
        return SimpleNamespace(status=SimpleNamespace(ready=ready, failed=None))

    def delete_namespaced_job(self, name: str, namespace: str, **kw: Any) -> None:
        assert kw["propagation_policy"] == "Background"
        if self.delete_error is not None:
            raise self.delete_error
        if self.jobs.pop((namespace, name), None) is None:
            raise ApiError(404)
        self.deleted.append(name)
