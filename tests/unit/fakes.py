"""Test doubles for the Kubernetes CoreV1Api and for engines."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from tremor.engines.base import EngineError, Injection, TargetSnapshot
from tremor.schema import Experiment


def make_pod(
    name: str,
    *,
    phase: str = "Running",
    ready: bool = True,
    terminating: bool = False,
    labels: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            labels=labels or {"app": "demo"},
            deletion_timestamp=datetime.now(timezone.utc) if terminating else None,
        ),
        status=SimpleNamespace(
            phase=phase,
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")],
        ),
    )


@dataclass
class FakeCoreV1Api:
    pods: list[SimpleNamespace]
    deleted: list[tuple[str, str, int | None]] = field(default_factory=list)
    list_calls: list[tuple[str, str]] = field(default_factory=list)
    fail_delete: bool = False

    def list_namespaced_pod(self, namespace: str, label_selector: str = "", **_: Any) -> Any:
        self.list_calls.append((namespace, label_selector))
        return SimpleNamespace(items=list(self.pods))

    def delete_namespaced_pod(
        self, name: str, namespace: str, grace_period_seconds: int | None = None, **_: Any
    ) -> Any:
        if self.fail_delete:
            raise RuntimeError("apiserver said no")
        self.deleted.append((namespace, name, grace_period_seconds))
        self.pods = [p for p in self.pods if p.metadata.name != name]
        return SimpleNamespace(status="Success")


@dataclass
class FakeEngine:
    """Records calls; optionally fails on inject."""

    name: str = "fake"
    fail_inject: bool = False
    calls: list[str] = field(default_factory=list)

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        self.calls.append("snapshot")
        return TargetSnapshot(
            namespace=experiment.blast_radius.namespace,
            label_selector=experiment.blast_radius.label_selector,
            pods=["demo-a", "demo-b"],
            ready=["demo-a", "demo-b"],
        )

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        self.calls.append(f"inject(dry_run={dry_run})")
        if self.fail_inject:
            raise EngineError("injection exploded")
        return Injection(
            engine=self.name,
            fault_type=experiment.fault.type,
            targets=["demo-a"],
            started_at=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
            dry_run=dry_run,
        )

    def halt(self, injection: Injection) -> str:
        self.calls.append("halt")
        return "nothing to halt"
