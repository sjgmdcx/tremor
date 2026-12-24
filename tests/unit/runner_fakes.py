"""In-memory stand-ins for the Kubernetes calls the runner and its Jobs make."""

from __future__ import annotations

import copy
from typing import Any

from tremor.killswitch import HaltFlag, KillSwitchError
from tremor.lease import LeaseConflictError


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386, as the API server applies it: None removes a key, objects merge."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    merged = copy.deepcopy(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = merge_patch(merged.get(key), value)
    return merged


class FakeLeases:
    def __init__(self, *, conflict_next: bool = False) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self._rv = 0
        self.conflict_next = conflict_next

    def _next_version(self) -> str:
        self._rv += 1
        return str(self._rv)

    def read(self, namespace: str, name: str) -> dict[str, Any] | None:
        obj = self.objects.get(f"{namespace}/{name}")
        return copy.deepcopy(obj) if obj else None

    def create(self, namespace: str, body: dict[str, Any]) -> None:
        key = f"{namespace}/{body['metadata']['name']}"
        if self.conflict_next or key in self.objects:
            self.conflict_next = False
            raise LeaseConflictError("exists")
        stored = copy.deepcopy(body)
        stored["metadata"]["resourceVersion"] = self._next_version()
        self.objects[key] = stored

    def replace(self, namespace: str, name: str, body: dict[str, Any]) -> None:
        key = f"{namespace}/{name}"
        current = self.objects.get(key)
        if current is None or current["metadata"]["resourceVersion"] != body["metadata"].get(
            "resourceVersion"
        ):
            raise LeaseConflictError("stale")
        stored = copy.deepcopy(body)
        stored["metadata"]["resourceVersion"] = self._next_version()
        self.objects[key] = stored

    def delete(self, namespace: str, name: str, resource_version: str) -> None:
        key = f"{namespace}/{name}"
        current = self.objects.get(key)
        if current is None:
            return
        if current["metadata"]["resourceVersion"] != resource_version:
            raise LeaseConflictError("stale")
        del self.objects[key]


class FakeCluster:
    """Experiments, approvals, Jobs and their pods' termination messages."""

    def __init__(self) -> None:
        self.experiments: dict[str, dict[str, Any]] = {}
        self.approvals: dict[str, dict[str, Any]] = {}
        self.run_requests: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, str] = {}
        self.leases = FakeLeases()
        self.status_writes: list[tuple[str, str]] = []
        self.fail_create_job = False
        self.halt: HaltFlag | None = None
        self.fail_read_halt = False
        self._made = 0

    # --- set-up helpers ---------------------------------------------------------

    def _new_uid(self, kind: str) -> str:
        self._made += 1
        return f"uid-{kind}-{self._made}"

    def add_experiment(
        self, manifest: dict[str, Any], created: str = "2026-12-21T10:00:00Z"
    ) -> None:
        obj = copy.deepcopy(manifest)
        obj.setdefault("metadata", {})
        obj["metadata"].setdefault("uid", self._new_uid("exp"))
        obj["metadata"].setdefault("creationTimestamp", created)
        self.experiments[obj["metadata"]["name"]] = obj

    def add_approval(self, manifest: dict[str, Any], created: str = "2026-12-21T11:00:00Z") -> None:
        obj = copy.deepcopy(manifest)
        obj["metadata"].setdefault("uid", self._new_uid("apr"))
        obj["metadata"].setdefault("creationTimestamp", created)
        self.approvals[obj["metadata"]["name"]] = obj

    def finish_job(self, name: str, *, succeeded: bool, message: str | None = None) -> None:
        job = self.jobs[name]
        job["status"] = {"succeeded": 1} if succeeded else {"failed": 1}
        if message is not None:
            self.messages[name] = message

    def start_job(self, name: str) -> None:
        self.jobs[name]["status"] = {"active": 1}

    # --- ClusterApi ---------------------------------------------------------------

    def read_halt(self, namespace: str) -> HaltFlag | None:
        if self.fail_read_halt:
            raise KillSwitchError("API server unavailable")
        return self.halt

    def list_experiments(self, namespace: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(o) for o in self.experiments.values()]

    def get_experiment(self, namespace: str, name: str) -> dict[str, Any] | None:
        obj = self.experiments.get(name)
        return copy.deepcopy(obj) if obj else None

    def list_approvals(self, namespace: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(o) for o in self.approvals.values()]

    def get_approval(self, namespace: str, name: str) -> dict[str, Any] | None:
        obj = self.approvals.get(name)
        return copy.deepcopy(obj) if obj else None

    def list_jobs(self, namespace: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(o) for o in self.jobs.values()]

    def create_job(self, namespace: str, body: dict[str, Any]) -> bool:
        if self.fail_create_job:
            raise RuntimeError("API server unavailable")
        name = body["metadata"]["name"]
        if name in self.jobs:
            return False
        stored = copy.deepcopy(body)
        stored["status"] = {}
        self.jobs[name] = stored
        return True

    def job_message(self, namespace: str, job_name: str) -> str | None:
        return self.messages.get(job_name)

    def patch_experiment_status(self, namespace: str, name: str, status: dict[str, Any]) -> None:
        self.status_writes.append(("experiment", name))
        obj = self.experiments[name]
        obj["status"] = merge_patch(obj.get("status"), status)

    def patch_approval_status(self, namespace: str, name: str, status: dict[str, Any]) -> None:
        self.status_writes.append(("approval", name))
        obj = self.approvals[name]
        obj["status"] = merge_patch(obj.get("status"), status)

    # --- run requests ---------------------------------------------------------------

    def add_run_request(
        self, manifest: dict[str, Any], created: str = "2026-12-21T12:00:00Z"
    ) -> None:
        obj = copy.deepcopy(manifest)
        obj["metadata"].setdefault("uid", self._new_uid("req"))
        obj["metadata"].setdefault("creationTimestamp", created)
        self.run_requests[obj["metadata"]["name"]] = obj

    def list_run_requests(self, namespace: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(o) for o in self.run_requests.values()]

    def get_run_request(self, namespace: str, name: str) -> dict[str, Any] | None:
        obj = self.run_requests.get(name)
        return copy.deepcopy(obj) if obj else None

    def patch_run_request_status(self, namespace: str, name: str, status: dict[str, Any]) -> None:
        self.status_writes.append(("request", name))
        obj = self.run_requests[name]
        obj["status"] = merge_patch(obj.get("status"), status)

    def delete_run_request(self, namespace: str, name: str, uid: str) -> None:
        if self.run_requests.get(name, {}).get("metadata", {}).get("uid") == uid:
            del self.run_requests[name]
