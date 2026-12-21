"""Kubernetes Leases that keep runs apart.

Two kinds of Lease live in the runner's namespace:

* ``tremor-blast-<hash>``: held by a run Job from just before injection until it
  has restored, so two experiments never break the same blast radius at once.
  Pod faults share a key per target namespace. Node faults share one key for the
  whole cluster, since a node holds pods from many namespaces.
* ``tremor-runner``: held by the runner replica that is allowed to start Jobs, so
  a second replica (during a rollout, say) waits instead of starting duplicates.

A Lease that is not renewed expires after ``leaseDurationSeconds`` and can be
taken over. Writes use the Lease's resourceVersion, so two takers cannot both
win.
"""

from __future__ import annotations

import contextlib
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from tremor.resources import LABEL_PREFIX
from tremor.schema import Experiment, is_control_plane_fault, is_node_fault

KEY_ANNOTATION = f"{LABEL_PREFIX}/blast-radius"


class LeaseError(Exception):
    """A Lease could not be read or written."""


class LeaseConflictError(LeaseError):
    """Someone else changed or created the Lease first."""


class LeaseApi(Protocol):
    def read(self, namespace: str, name: str) -> dict[str, Any] | None: ...

    def create(self, namespace: str, body: dict[str, Any]) -> None: ...

    def replace(self, namespace: str, name: str, body: dict[str, Any]) -> None: ...

    def delete(self, namespace: str, name: str, resource_version: str) -> None: ...


@dataclass(frozen=True)
class LeaseResult:
    acquired: bool
    holder: str | None


def micro_time(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _expired(spec: dict[str, Any], now: datetime) -> bool:
    if not spec.get("holderIdentity"):
        return True
    renewed = _parse_time(spec.get("renewTime")) or _parse_time(spec.get("acquireTime"))
    duration = spec.get("leaseDurationSeconds")
    if renewed is None or not isinstance(duration, int):
        return True
    return now >= renewed + timedelta(seconds=duration)


def _body(
    name: str,
    *,
    holder: str,
    duration_seconds: int,
    now: datetime,
    acquired_at: datetime,
    annotations: dict[str, str] | None,
    resource_version: str | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"name": name}
    if annotations:
        metadata["annotations"] = dict(annotations)
    if resource_version is not None:
        metadata["resourceVersion"] = resource_version
    return {
        "apiVersion": "coordination.k8s.io/v1",
        "kind": "Lease",
        "metadata": metadata,
        "spec": {
            "holderIdentity": holder,
            "leaseDurationSeconds": duration_seconds,
            "acquireTime": micro_time(acquired_at),
            "renewTime": micro_time(now),
        },
    }


def try_acquire(
    api: LeaseApi,
    namespace: str,
    name: str,
    *,
    holder: str,
    duration_seconds: int,
    now: datetime | None = None,
    annotations: dict[str, str] | None = None,
) -> LeaseResult:
    """Take or renew the Lease. Refuse, naming the holder, if someone else has it."""
    now = now or datetime.now(timezone.utc)
    current = api.read(namespace, name)
    try:
        if current is None:
            api.create(
                namespace,
                _body(
                    name,
                    holder=holder,
                    duration_seconds=duration_seconds,
                    now=now,
                    acquired_at=now,
                    annotations=annotations,
                ),
            )
            return LeaseResult(True, holder)
        spec = current.get("spec") or {}
        held_by = spec.get("holderIdentity")
        if held_by != holder and not _expired(spec, now):
            return LeaseResult(False, held_by)
        acquired_at = (_parse_time(spec.get("acquireTime")) or now) if held_by == holder else now
        api.replace(
            namespace,
            name,
            _body(
                name,
                holder=holder,
                duration_seconds=duration_seconds,
                now=now,
                acquired_at=acquired_at,
                annotations=annotations,
                resource_version=current["metadata"].get("resourceVersion"),
            ),
        )
        return LeaseResult(True, holder)
    except LeaseConflictError:
        latest = api.read(namespace, name)
        held = ((latest or {}).get("spec") or {}).get("holderIdentity")
        return LeaseResult(False, held)


def release(api: LeaseApi, namespace: str, name: str, *, holder: str) -> None:
    """Give the Lease up if this holder still has it."""
    current = api.read(namespace, name)
    if current is None or (current.get("spec") or {}).get("holderIdentity") != holder:
        return
    with contextlib.suppress(LeaseConflictError):
        api.delete(namespace, name, current["metadata"]["resourceVersion"])


def holder_of(api: LeaseApi, namespace: str, name: str, now: datetime | None = None) -> str | None:
    """Who holds the Lease now, or None if it is free or expired."""
    current = api.read(namespace, name)
    if current is None:
        return None
    spec = current.get("spec") or {}
    if _expired(spec, now or datetime.now(timezone.utc)):
        return None
    held = spec.get("holderIdentity")
    return str(held) if held else None


def blast_radius_key(experiment: Experiment) -> str:
    if is_node_fault(experiment) or is_control_plane_fault(experiment):
        return "nodes"
    return f"namespace/{experiment.blast_radius.namespace}"


def lease_name(key: str) -> str:
    return "tremor-blast-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


class KubeLeaseApi:
    """:class:`LeaseApi` on the coordination.k8s.io/v1 API."""

    def __init__(self, api_client: Any, *, request_timeout: float = 10.0) -> None:
        from kubernetes import client

        self._client = api_client
        self._api: Any = client.CoordinationV1Api(api_client)
        self._timeout = request_timeout

    @staticmethod
    def _status(exc: Exception) -> int | None:
        status = getattr(exc, "status", None)
        return status if isinstance(status, int) else None

    def read(self, namespace: str, name: str) -> dict[str, Any] | None:
        try:
            obj = self._api.read_namespaced_lease(name, namespace, _request_timeout=self._timeout)
        except Exception as exc:
            if self._status(exc) == 404:
                return None
            raise LeaseError(f"cannot read Lease {namespace}/{name}: {exc}") from exc
        data: dict[str, Any] = self._client.sanitize_for_serialization(obj)
        return data

    def _write(self, action: str, call: Any) -> None:
        try:
            call()
        except Exception as exc:
            if self._status(exc) in {404, 409}:
                raise LeaseConflictError(str(exc)) from exc
            raise LeaseError(f"cannot {action} Lease: {exc}") from exc

    def create(self, namespace: str, body: dict[str, Any]) -> None:
        self._write(
            "create",
            lambda: self._api.create_namespaced_lease(
                namespace, body, _request_timeout=self._timeout
            ),
        )

    def replace(self, namespace: str, name: str, body: dict[str, Any]) -> None:
        self._write(
            "update",
            lambda: self._api.replace_namespaced_lease(
                name, namespace, body, _request_timeout=self._timeout
            ),
        )

    def delete(self, namespace: str, name: str, resource_version: str) -> None:
        from kubernetes import client

        options = client.V1DeleteOptions(
            preconditions=client.V1Preconditions(resource_version=resource_version)
        )
        try:
            self._write(
                "delete",
                lambda: self._api.delete_namespaced_lease(
                    name, namespace, body=options, _request_timeout=self._timeout
                ),
            )
        except LeaseConflictError:
            if self.read(namespace, name) is not None:
                raise
