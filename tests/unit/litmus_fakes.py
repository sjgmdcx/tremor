"""An in-memory LitmusChaos: ChaosEngines go in, and its operator writes ChaosResults."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .fakes import FakeApiException, FakeCoreV1Api, make_pod

LITMUS_NS = "litmus"
EXPERIMENTS = (
    "pod-network-latency",
    "pod-network-loss",
    "pod-network-rate-limit",
    "pod-cpu-hog",
    "pod-memory-hog",
    "container-kill",
)


def pod(name: str, ip: str = "10.0.0.1", **kwargs: Any) -> SimpleNamespace:
    made = make_pod(name, **kwargs)
    made.metadata.uid = f"uid-{name}"
    made.metadata.namespace = "tremor-demo"
    made.status.pod_ip = ip
    return made


@dataclass
class LitmusCore(FakeCoreV1Api):
    """Pods in the target namespace, which can also be read by name."""

    def read_namespaced_pod(self, name: str, namespace: str, **_: Any) -> Any:
        for found in self.pods:
            if found.metadata.name == name:
                return found
        raise FakeApiException(404, "not found")


@dataclass
class FakeLitmus:
    """The parts of ``CustomObjectsApi`` the engine uses, acting as the operator would."""

    core: LitmusCore
    installed: tuple[str, ...] = EXPERIMENTS
    engines: dict[str, dict[str, Any]] = field(default_factory=dict)
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Every body that was created, also once it is gone.
    created: list[dict[str, Any]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    #: Raised by the next call of that name.
    fail: dict[str, Exception] = field(default_factory=dict)
    #: Reads of an engine before its fault is in.
    slow: int = 0
    #: Pods Litmus fails to reach, or fails to clean up.
    never_injected: tuple[str, ...] = ()
    never_reverted: tuple[str, ...] = ()
    #: What Litmus says went wrong, instead of injecting.
    error: str | None = None
    #: With no operator, nothing is injected and a deleted engine keeps its finalizer.
    operator: bool = True

    def _start(self, call: str) -> None:
        self.calls.append(call)
        if call.split()[0] in self.fail:
            raise self.fail.pop(call.split()[0])

    @staticmethod
    def experiment_of(body: dict[str, Any]) -> str:
        return str(body["spec"]["experiments"][0]["name"])

    @staticmethod
    def env_of(body: dict[str, Any]) -> dict[str, str]:
        env = body["spec"]["experiments"][0]["spec"]["components"]["env"]
        return {e["name"]: e["value"] for e in env}

    @staticmethod
    def pods_of(body: dict[str, Any]) -> list[str]:
        (selected,) = body["spec"]["selectors"]["pods"]
        return str(selected["names"]).split(",")

    def _inject(self, body: dict[str, Any]) -> None:
        experiment = self.experiment_of(body)
        kills = experiment == "container-kill"
        result: dict[str, Any] = {
            "metadata": {"name": f"{body['metadata']['name']}-{experiment}", "annotations": {}},
            "status": {"experimentStatus": {"phase": "Running", "verdict": "Awaited"}},
        }
        self.results[result["metadata"]["name"]] = result
        if self.error is not None:
            result["status"]["experimentStatus"] = {
                "phase": "Error",
                "verdict": "Error",
                "errorOutput": {"errorCode": "CHAOS_INJECT_ERROR", "reason": self.error},
            }
            body["status"] = {"engineStatus": "completed"}
            return
        for name in self.pods_of(body):
            if name not in self.never_injected:
                state = "targeted" if kills else "injected"
                result["metadata"]["annotations"][f"pod/{name}"] = state
        if kills:
            self._kill(self.pods_of(body), self.env_of(body)["TARGET_CONTAINER"])

    def _kill(self, names: list[str], container: str) -> None:
        for found in self.core.pods:
            for status in found.status.container_statuses:
                if found.metadata.name in names and status.name == container:
                    status.restart_count += 1

    def end(self, name: str) -> None:
        """The operator's clean-up: revert, move the states into the history, let go."""
        body = self.engines.pop(name)
        result = self.results.get(f"{name}-{self.experiment_of(body)}")
        if result is None:
            return
        states = result["metadata"]["annotations"]
        targets = [
            {
                "name": key.split("/")[1],
                "kind": "pod",
                "chaosStatus": "reverted"
                if state == "injected" and key.split("/")[1] not in self.never_reverted
                else state,
            }
            for key, state in states.items()
        ]
        result["metadata"]["annotations"] = {}
        result["status"]["history"] = {"targets": targets}

    def _store(self, plural: str) -> dict[str, dict[str, Any]]:
        return {"chaosengines": self.engines, "chaosresults": self.results}[plural]

    def get_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **_: Any
    ) -> Any:
        assert (group, version, namespace) == ("litmuschaos.io", "v1alpha1", LITMUS_NS)
        self._start(f"get-{plural} {name}")
        if plural == "chaosexperiments":
            if name in self.installed:
                return {"metadata": {"name": name}}
            raise FakeApiException(404, "not found")
        found = self._store(plural).get(name)
        if found is None:
            raise FakeApiException(404, "not found")
        if plural == "chaosengines" and self.operator and "status" not in found:
            if self.slow > 0:
                self.slow -= 1
            else:
                found["status"] = {"engineStatus": "initialized"}
                self._inject(found)
        return copy.deepcopy(found)

    def create_namespaced_custom_object(
        self,
        group: str,
        version: str,
        namespace: str,
        plural: str,
        body: dict[str, Any],
        **_: Any,
    ) -> Any:
        assert (group, version, namespace) == ("litmuschaos.io", "v1alpha1", LITMUS_NS)
        assert plural == "chaosengines"
        self._start(f"create-{plural} {body['metadata']['name']}")
        self.created.append(copy.deepcopy(body))
        self.engines[body["metadata"]["name"]] = copy.deepcopy(body)
        return body

    def delete_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **_: Any
    ) -> Any:
        assert (group, version, namespace) == ("litmuschaos.io", "v1alpha1", LITMUS_NS)
        self._start(f"delete-{plural} {name}")
        if name not in self._store(plural):
            raise FakeApiException(404, "not found")
        if plural == "chaosresults":
            del self.results[name]
        elif self.operator:
            self.end(name)
        return {}
