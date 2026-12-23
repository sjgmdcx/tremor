"""An apps/v1 API fake with a controller: it scales, rolls and reports status like the real one."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .fakes import FakeApiException, FakeCoreV1Api, make_pod


def make_workload(name: str = "demo", replicas: int = 3, **extra: Any) -> dict[str, Any]:
    """A settled workload as plain data. ``extra`` replaces keys of the spec."""
    spec: dict[str, Any] = {
        "replicas": replicas,
        "selector": {"matchLabels": {"app": name}},
        "template": {"metadata": {"labels": {"app": name}}},
    }
    spec.update(extra)
    return {
        "metadata": {"name": name, "uid": f"uid-{name}", "resourceVersion": "1", "generation": 1},
        "spec": spec,
    }


def _snake(name: str) -> str:
    return "".join(f"_{c.lower()}" if c.isupper() else c for c in name)


def _obj(value: Any, *, keys_are_data: bool = False) -> Any:
    """Plain data as the client's objects: attributes in snake case, label maps as dicts."""
    if isinstance(value, dict) and not keys_are_data:
        return SimpleNamespace(
            **{
                _snake(k): _obj(v, keys_are_data=k in {"labels", "annotations", "matchLabels"})
                for k, v in value.items()
            }
        )
    if isinstance(value, list):
        return [_obj(v) for v in value]
    return copy.deepcopy(value)


def _merge(into: dict[str, Any], patch: dict[str, Any]) -> None:
    for key, value in patch.items():
        if value is None:
            into.pop(key, None)
        elif isinstance(value, dict):
            _merge(into.setdefault(key, {}), value)
        else:
            into[key] = value


@dataclass
class SelectingCoreApi(FakeCoreV1Api):
    """Lists only the pods that match an equality selector, as the API server does."""

    def list_namespaced_pod(self, namespace: str, label_selector: str = "", **kw: Any) -> Any:
        resp = super().list_namespaced_pod(namespace, label_selector, **kw)
        wanted = dict(term.split("=", 1) for term in label_selector.split(",") if term)
        resp.items = [p for p in resp.items if wanted.items() <= (p.metadata.labels or {}).items()]
        return resp


@dataclass
class FakeAppsApi:
    """Holds Deployments and StatefulSets and keeps ``core``'s pods in step with them."""

    core: FakeCoreV1Api
    workloads: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    patches: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    #: A rollout to a changed template never finishes, as with an image that is gone.
    stuck: bool = False
    #: Raised by the next patches, one each.
    patch_errors: list[Exception] = field(default_factory=list)
    #: The patch is applied, but its response is lost.
    lose_response: bool = False
    _original: dict[tuple[str, str], Any] = field(default_factory=dict)

    def add(self, kind: str, workload: dict[str, Any]) -> dict[str, Any]:
        key = (kind, workload["metadata"]["name"])
        self.workloads[key] = workload
        self._original[key] = self._annotations(workload)
        self._sync_pods(workload)
        return workload

    @staticmethod
    def _annotations(workload: dict[str, Any]) -> dict[str, str]:
        found = workload["spec"]["template"]["metadata"].get("annotations") or {}
        return dict(found)

    def _sync_pods(self, workload: dict[str, Any]) -> None:
        name, spec = workload["metadata"]["name"], workload["spec"]
        labels = dict(spec["selector"]["matchLabels"])
        others = [p for p in self.core.pods if (p.metadata.labels or {}) != labels]
        mine = [make_pod(f"{name}-{i}", labels=labels) for i in range(spec["replicas"])]
        self.core.pods[:] = others + mine

    def _status(self, kind: str, workload: dict[str, Any]) -> dict[str, Any]:
        if "status" in workload:
            return dict(workload["status"])
        n = workload["spec"]["replicas"]
        key = (kind, workload["metadata"]["name"])
        rolling = self.stuck and self._annotations(workload) != self._original[key]
        updated = 1 if rolling else n
        return {
            "observedGeneration": workload["metadata"]["generation"],
            "replicas": n + 1 if rolling and kind == "deployment" else n,
            "updatedReplicas": updated,
            "readyReplicas": n - 1 if rolling and kind == "stateful_set" else n,
            "availableReplicas": n,
            "currentRevision": "a",
            "updateRevision": "b" if rolling else "a",
        }

    def _get(self, kind: str, name: str) -> dict[str, Any]:
        found = self.workloads.get((kind, name))
        if found is None:
            raise FakeApiException(404, "not found")
        return found

    def _read(self, kind: str, name: str) -> Any:
        workload = self._get(kind, name)
        return _obj({**workload, "status": self._status(kind, workload)})

    def _read_scale(self, kind: str, name: str) -> Any:
        workload = self._get(kind, name)
        meta, spec = workload["metadata"], {"replicas": workload["spec"]["replicas"]}
        return _obj({"metadata": meta, "spec": spec})

    def _patch(self, kind: str, name: str, body: dict[str, Any], what: str) -> Any:
        workload = self._get(kind, name)
        if self.patch_errors:
            raise self.patch_errors.pop(0)
        want = (body.get("metadata") or {}).get("resourceVersion")
        if want is not None and want != workload["metadata"]["resourceVersion"]:
            raise FakeApiException(409, "conflict")
        self.patches.append((f"{what}/{name}", copy.deepcopy(body)))
        _merge(workload["spec"], copy.deepcopy(body["spec"]))
        workload["metadata"]["generation"] += 1
        workload["metadata"]["resourceVersion"] = str(
            int(workload["metadata"]["resourceVersion"]) + 1
        )
        self._sync_pods(workload)
        if self.lose_response:
            raise TimeoutError("timed out")
        return self._read(kind, name)

    def read_namespaced_deployment(self, name: str, namespace: str, **_: Any) -> Any:
        return self._read("deployment", name)

    def read_namespaced_stateful_set(self, name: str, namespace: str, **_: Any) -> Any:
        return self._read("stateful_set", name)

    def read_namespaced_deployment_scale(self, name: str, namespace: str, **_: Any) -> Any:
        return self._read_scale("deployment", name)

    def read_namespaced_stateful_set_scale(self, name: str, namespace: str, **_: Any) -> Any:
        return self._read_scale("stateful_set", name)

    def patch_namespaced_deployment(self, name: str, namespace: str, body: Any, **_: Any) -> Any:
        return self._patch("deployment", name, body, "deployment")

    def patch_namespaced_stateful_set(self, name: str, namespace: str, body: Any, **_: Any) -> Any:
        return self._patch("stateful_set", name, body, "stateful_set")

    def patch_namespaced_deployment_scale(
        self, name: str, namespace: str, body: Any, **_: Any
    ) -> Any:
        return self._patch("deployment", name, body, "deployment-scale")

    def patch_namespaced_stateful_set_scale(
        self, name: str, namespace: str, body: Any, **_: Any
    ) -> Any:
        return self._patch("stateful_set", name, body, "stateful_set-scale")


@dataclass
class FakeAutoscalingApi:
    #: (kind, name) of each workload a HorizontalPodAutoscaler targets.
    targets: list[tuple[str, str]] = field(default_factory=list)

    def list_namespaced_horizontal_pod_autoscaler(self, namespace: str, **_: Any) -> Any:
        return _obj(
            {
                "items": [
                    {
                        "metadata": {"name": f"{name}-hpa"},
                        "spec": {"scaleTargetRef": {"kind": kind, "name": name}},
                    }
                    for kind, name in self.targets
                ]
            }
        )
