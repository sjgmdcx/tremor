"""Test doubles for the fault ledger: an in-memory store and a ConfigMap API fake."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from tremor.ledger import LedgerConflictError, LedgerEntry, LedgerError, StoredEntry


@dataclass
class MemoryStore:
    """A :class:`~tremor.ledger.LedgerStore` held in a dict, with versions like the API."""

    location: str = "memory"
    entries: dict[str, tuple[LedgerEntry, datetime, int]] = field(default_factory=dict)
    fail_create: bool = False
    fail_replace: bool = False
    fail_heartbeat: bool = False
    fail_delete: bool = False
    fail_list: bool = False
    heartbeats: list[tuple[str, datetime]] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)

    def create(self, entry: LedgerEntry) -> None:
        if self.fail_create:
            raise LedgerError("create refused")
        if entry.run_id in self.entries:
            raise LedgerError("exists")
        self.writes.append(f"create {entry.run_id}")
        self.entries[entry.run_id] = (entry.model_copy(deep=True), entry.opened_at, 1)

    def replace(self, entry: LedgerEntry, version: str | None, heartbeat_at: datetime) -> None:
        if self.fail_replace:
            raise LedgerError("replace refused")
        current = self.entries.get(entry.run_id)
        if current is None:
            raise LedgerError("missing")
        if version is not None and str(current[2]) != version:
            raise LedgerConflictError("version changed")
        self.writes.append(f"replace {entry.run_id} {entry.state.value}")
        self.entries[entry.run_id] = (entry.model_copy(deep=True), heartbeat_at, current[2] + 1)

    def heartbeat(self, run_id: str, at: datetime) -> None:
        if self.fail_heartbeat:
            raise LedgerError("heartbeat refused")
        entry, _, version = self.entries[run_id]
        self.heartbeats.append((run_id, at))
        self.entries[run_id] = (entry, at, version + 1)

    def delete(self, run_id: str) -> None:
        if self.fail_delete:
            raise LedgerError("delete refused")
        self.writes.append(f"delete {run_id}")
        self.entries.pop(run_id, None)

    def list(self) -> list[StoredEntry]:
        if self.fail_list:
            raise LedgerError("list refused")
        return [
            StoredEntry(entry=e.model_copy(deep=True), heartbeat_at=h, version=str(v))
            for e, h, v in sorted(self.entries.values(), key=lambda t: t[0].run_id)
        ]


class ApiStatusError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"status {status}")
        self.status = status


@dataclass
class FakeConfigMapApi:
    """Just enough of CoreV1Api for ConfigMaps, with resourceVersion checks on patch."""

    objects: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    version: int = 0

    def _bump(self) -> str:
        self.version += 1
        return str(self.version)

    def create_namespaced_config_map(self, namespace: str, body: dict[str, Any], **_: Any) -> Any:
        name = body["metadata"]["name"]
        self.calls.append(f"create {namespace}/{name}")
        if (namespace, name) in self.objects:
            raise ApiStatusError(409)
        obj = copy.deepcopy(body)
        obj["metadata"]["resourceVersion"] = self._bump()
        self.objects[(namespace, name)] = obj
        return obj

    def read_namespaced_config_map(self, name: str, namespace: str, **_: Any) -> Any:
        self.calls.append(f"read {namespace}/{name}")
        obj = self.objects.get((namespace, name))
        if obj is None:
            raise ApiStatusError(404)
        return SimpleNamespace(data=dict(obj["data"]) if "data" in obj else None)

    def patch_namespaced_config_map(
        self, name: str, namespace: str, body: dict[str, Any], **_: Any
    ) -> Any:
        self.calls.append(f"patch {namespace}/{name}")
        obj = self.objects.get((namespace, name))
        if obj is None:
            raise ApiStatusError(404)
        want = (body.get("metadata") or {}).get("resourceVersion")
        if want is not None and want != obj["metadata"]["resourceVersion"]:
            raise ApiStatusError(409)
        meta = body.get("metadata") or {}
        for key in ("labels", "annotations"):
            if key in meta:
                obj["metadata"].setdefault(key, {}).update(meta[key])
        if "data" in body:
            obj.setdefault("data", {}).update(body["data"])
        obj["metadata"]["resourceVersion"] = self._bump()
        return obj

    def delete_namespaced_config_map(self, name: str, namespace: str, **_: Any) -> Any:
        self.calls.append(f"delete {namespace}/{name}")
        if (namespace, name) not in self.objects:
            raise ApiStatusError(404)
        del self.objects[(namespace, name)]
        return {}

    def list_namespaced_config_map(self, namespace: str, label_selector: str = "", **_: Any) -> Any:
        self.calls.append(f"list {namespace} {label_selector}")
        wanted = dict(part.split("=", 1) for part in label_selector.split(",") if part)
        items = []
        for (ns, _name), obj in sorted(self.objects.items()):
            labels = obj["metadata"].get("labels") or {}
            if ns == namespace and all(labels.get(k) == v for k, v in wanted.items()):
                meta = obj["metadata"]
                items.append(
                    SimpleNamespace(
                        metadata=SimpleNamespace(
                            name=meta["name"],
                            namespace=ns,
                            labels=dict(labels),
                            annotations=dict(meta.get("annotations") or {}),
                            resource_version=meta["resourceVersion"],
                        ),
                        data=dict(obj.get("data") or {}),
                    )
                )
        return SimpleNamespace(items=items)
