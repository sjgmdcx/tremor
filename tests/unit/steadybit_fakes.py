"""The cluster behind the Steadybit extension: Experiments and run requests, in memory."""

from __future__ import annotations

import copy
from typing import Any

from tremor.resources import RunRequest, api_version

from .fakes import FakeApiException

NS = "tremor-system"


def experiment(name: str = "demo", phase: str | None = "Ready", **spec: Any) -> dict[str, Any]:
    return {
        "apiVersion": api_version(),
        "kind": "Experiment",
        "metadata": {"name": name, "namespace": NS, "uid": f"uid-{name}"},
        "spec": {
            "description": "Delete a pod.",
            "hypothesis": "The shop keeps answering.",
            "steadyState": {
                "allowedHosts": ["shop.internal"],
                "probes": [
                    {
                        "name": "shop",
                        "type": "http",
                        "url": "http://shop.internal/",
                        "expectStatus": 200,
                    }
                ],
            },
            "fault": {"type": "pod-delete"},
            "blastRadius": {"namespace": "shop", "labelSelector": "app=shop", "maxPods": 1},
            "abortConditions": [{"probe": "shop", "consecutiveFailures": 3}],
            "duration": "30s",
            "restore": {"timeoutSeconds": 90},
            **spec,
        },
        "status": {"phase": phase} if phase else {},
    }


class FakeCluster:
    """What the extension's account can reach. ``answer`` is the status the runner has given."""

    def __init__(self, *experiments: dict[str, Any]) -> None:
        self.experiments = {e["metadata"]["name"]: e for e in experiments}
        self.requests: dict[str, dict[str, Any]] = {}
        self.answer: dict[str, Any] | None = None
        #: The status once a cancelled request has been patched or read this often.
        self.after_cancel: dict[str, Any] | None = None
        self.reads_to_stop = 1
        self.fail: int | None = None
        self.beats: list[str] = []

    def _check(self) -> None:
        if self.fail is not None:
            raise FakeApiException(self.fail, "the API server says no")

    def _view(self, request: dict[str, Any]) -> dict[str, Any]:
        status = self.answer or {}
        if request["spec"].get("cancel") and self.after_cancel is not None:
            if self.reads_to_stop <= 0:
                status = self.after_cancel
            self.reads_to_stop -= 1
        return copy.deepcopy({**request, "status": status})

    def list_experiments(self, namespace: str) -> list[dict[str, Any]]:
        self._check()
        assert namespace == NS
        return copy.deepcopy(list(self.experiments.values()))

    def get_experiment(self, namespace: str, name: str) -> dict[str, Any]:
        self._check()
        if name not in self.experiments:
            raise FakeApiException(404)
        return copy.deepcopy(self.experiments[name])

    def create(self, namespace: str, body: dict[str, Any]) -> dict[str, Any]:
        self._check()
        RunRequest.from_resource(body)
        assert namespace == NS
        name = body["metadata"]["name"]
        if name in self.requests:
            raise FakeApiException(409)
        self.requests[name] = copy.deepcopy(body)
        return body

    def get(self, namespace: str, name: str) -> dict[str, Any]:
        self._check()
        if name not in self.requests:
            raise FakeApiException(404)
        return self._view(self.requests[name])

    def patch(self, namespace: str, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        self._check()
        if name not in self.requests:
            raise FakeApiException(404)
        self.requests[name]["spec"].update(spec)
        if "heartbeatAt" in spec:
            self.beats.append(spec["heartbeatAt"])
        return self._view(self.requests[name])
