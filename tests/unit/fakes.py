"""Test doubles for the Kubernetes CoreV1Api, engines, probes and time."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from tremor.engines.base import EngineError, Injection, RestoreResult, TargetSnapshot
from tremor.probes import ProbeOutcome
from tremor.schema import Experiment, HttpProbe, PrometheusProbe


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
    kwargs_seen: list[dict[str, Any]] = field(default_factory=list)
    fail_delete: bool = False
    #: If set, each list call pops the next pod list (the last one repeats).
    list_script: list[list[SimpleNamespace]] | None = None
    #: If set, list calls raise this.
    list_error: Exception | None = None

    def list_namespaced_pod(self, namespace: str, label_selector: str = "", **kw: Any) -> Any:
        self.list_calls.append((namespace, label_selector))
        self.kwargs_seen.append(kw)
        if self.list_error is not None:
            raise self.list_error
        if self.list_script:
            items = self.list_script.pop(0) if len(self.list_script) > 1 else self.list_script[0]
            return SimpleNamespace(items=list(items))
        return SimpleNamespace(items=list(self.pods))

    def delete_namespaced_pod(
        self, name: str, namespace: str, grace_period_seconds: int | None = None, **kw: Any
    ) -> Any:
        self.kwargs_seen.append(kw)
        if self.fail_delete:
            raise RuntimeError("apiserver said no")
        self.deleted.append((namespace, name, grace_period_seconds))
        self.pods = [p for p in self.pods if p.metadata.name != name]
        return SimpleNamespace(status="Success")


@dataclass
class FakeClock:
    """Monotonic clock whose sleep advances time instantly."""

    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@dataclass
class FakeEngine:
    """Records calls; optionally fails on inject or restore."""

    name: str = "fake"
    fail_inject: bool = False
    restore_ok: bool = True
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
            raise EngineError("listing pods timed out")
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

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        self.calls.append("restore")
        return RestoreResult(
            ok=self.restore_ok,
            detail="2/2 ready" if self.restore_ok else "1/2 ready after 120s",
            waited_seconds=3.0,
        )




@dataclass
class FakeProber:
    """Scripted probe outcomes per probe name. The last outcome repeats."""

    script: dict[str, list[bool]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    raise_for: set[str] = field(default_factory=set)

    def evaluate(self, probe: HttpProbe | PrometheusProbe) -> ProbeOutcome:
        self.calls.append(probe.name)
        if probe.name in self.raise_for:
            raise RuntimeError("prober bug")
        outcomes = self.script.get(probe.name, [True])
        ok = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        return ProbeOutcome(ok=ok, detail="ok" if ok else "scripted failure")
