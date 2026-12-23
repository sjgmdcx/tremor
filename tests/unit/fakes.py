"""Test doubles for the Kubernetes CoreV1Api, engines, probes and time."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from tremor.engines.base import EngineError, Injection, RestoreResult, TargetSnapshot
from tremor.probes import ProbeOutcome
from tremor.schema import Experiment, Probe
from tremor.symptoms import Symptom


def matches_selector(selector: str, labels: dict[str, str]) -> bool:
    """Whether the API server would return an object with ``labels`` for ``selector``."""
    for term in re.split(r",(?![^(]*\))", selector):
        if not term:
            continue
        if found := re.fullmatch(r"(\S+) (in|notin) \((.*)\)", term):
            key, operator, values = found.groups()
            ok = (labels.get(key) in values.split(",")) == (operator == "in")
        elif "!=" in term:
            key, value = term.split("!=", 1)
            ok = labels.get(key) != value
        elif "=" in term:
            key, value = term.split("=", 1)
            ok = labels.get(key) == value.lstrip("=")
        else:
            ok = (term.lstrip("!") in labels) != term.startswith("!")
        if not ok:
            return False
    return True


def make_pod(
    name: str,
    *,
    phase: str = "Running",
    ready: bool = True,
    terminating: bool = False,
    labels: dict[str, str] | None = None,
    host_network: bool | None = None,
    containers: dict[str, str | None] | None = None,
    restart_policy: str = "Always",
    owner: tuple[str, str] | None = None,
) -> SimpleNamespace:
    """``containers`` maps each container's name to its memory limit. ``owner`` is the kind and
    name of the pod's controller."""
    named = {"web": "64Mi"} if containers is None else containers
    return SimpleNamespace(
        spec=SimpleNamespace(
            host_network=host_network,
            restart_policy=restart_policy,
            containers=[
                SimpleNamespace(
                    name=c, resources=SimpleNamespace(limits={"memory": m} if m else None)
                )
                for c, m in named.items()
            ],
        ),
        metadata=SimpleNamespace(
            name=name,
            labels=labels or {"app": "demo"},
            owner_references=[SimpleNamespace(kind=owner[0], name=owner[1], controller=True)]
            if owner
            else None,
            deletion_timestamp=datetime.now(timezone.utc) if terminating else None,
        ),
        status=SimpleNamespace(
            phase=phase,
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")],
            container_statuses=[SimpleNamespace(name=c, restart_count=0) for c in named],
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
    #: Honour label selectors when listing.
    match_labels: bool = False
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
        return SimpleNamespace(
            items=[
                p
                for p in self.pods
                if not self.match_labels or matches_selector(label_selector, p.metadata.labels)
            ]
        )

    def delete_namespaced_pod(
        self, name: str, namespace: str, grace_period_seconds: int | None = None, **kw: Any
    ) -> Any:
        self.kwargs_seen.append(kw)
        if self.fail_delete:
            raise RuntimeError("apiserver said no")
        self.deleted.append((namespace, name, grace_period_seconds))
        self.pods = [p for p in self.pods if p.metadata.name != name]
        return SimpleNamespace(status="Success")


def make_budget(
    name: str = "demo",
    allowed: int = 1,
    *,
    labels: dict[str, str] | None = None,
    expressions: list[tuple[str, str, list[str] | None]] | None = None,
    current: bool = True,
) -> SimpleNamespace:
    """A PodDisruptionBudget. Not ``current`` means its status is for an older spec."""
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, generation=2),
        spec=SimpleNamespace(
            selector=SimpleNamespace(
                match_labels={"app": "demo"} if labels is None else labels,
                match_expressions=[
                    SimpleNamespace(key=k, operator=o, values=v) for k, o, v in expressions or []
                ],
            )
        ),
        status=SimpleNamespace(
            disruptions_allowed=allowed, observed_generation=2 if current else 1
        ),
    )


@dataclass
class FakePolicyApi:
    budgets: list[SimpleNamespace] = field(default_factory=list)
    error: Exception | None = None
    #: If set, each call pops the next list of budgets (the last one repeats).
    script: list[list[SimpleNamespace]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    kwargs_seen: list[dict[str, Any]] = field(default_factory=list)

    def list_namespaced_pod_disruption_budget(self, namespace: str, **kw: Any) -> Any:
        self.calls.append(namespace)
        self.kwargs_seen.append(kw)
        if self.error is not None:
            raise self.error
        if self.script:
            now = self.script.pop(0) if len(self.script) > 1 else self.script[0]
            return SimpleNamespace(items=list(now))
        return SimpleNamespace(items=list(self.budgets))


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
    restore_waited: float = 3.0
    ready_before: int = 2
    calls: list[str] = field(default_factory=list)

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        self.calls.append("snapshot")
        return TargetSnapshot(
            namespace=experiment.blast_radius.namespace,
            label_selector=experiment.blast_radius.label_selector or "app=demo",
            pods=["demo-a", "demo-b"],
            ready=["demo-a", "demo-b"][: self.ready_before],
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
            waited_seconds=self.restore_waited,
        )


@dataclass
class FakeProber:
    """Scripted probe outcomes per probe name. The last outcome repeats."""

    script: dict[str, list[bool]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    raise_for: set[str] = field(default_factory=set)

    def evaluate(self, probe: Probe) -> ProbeOutcome:
        self.calls.append(probe.name)
        if probe.name in self.raise_for:
            raise RuntimeError("prober bug")
        outcomes = self.script.get(probe.name, [True])
        ok = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        return ProbeOutcome(
            ok=ok,
            detail="ok" if ok else "scripted failure",
            symptom=None if ok else Symptom.PROBE_HTTP_STATUS,
        )


class FakeApiException(Exception):
    """Stands in for kubernetes.client.ApiException."""

    def __init__(self, status: int, reason: str = "") -> None:
        super().__init__(f"({status}) {reason}")
        self.status = status
        self.reason = reason


@dataclass
class FakeCustomObjectsApi:
    """Records Chaos Mesh objects and, like its controller, acts on them.

    ``core`` is the FakeCoreV1Api whose pods the "controller" deletes for a pod-kill. A
    container-kill leaves the pod and restarts the container. A NetworkChaos or StressChaos
    leaves pods alone, and a NetworkChaos also reports the pods at the other end.
    """

    core: FakeCoreV1Api
    #: Report killed pods in status.experiment.containerRecords.
    report_records: bool = True
    #: Condition to publish once the kill happened; None means never injected.
    final_condition: str | None = "AllInjected"
    fail_create: Exception | None = None
    #: Create the object before raising ``fail_create``, like a request that timed out.
    create_then_fail: bool = False
    #: Whether the kubelet brings killed containers back.
    restart_containers: bool = True
    #: Events the controller publishes on each record.
    record_events: list[dict[str, Any]] = field(default_factory=list)
    #: Like a Chaos Mesh finalizer: a deleted object stays visible for this many
    #: reads (marked with deletionTimestamp) before it disappears. None = forever.
    delete_delay_gets: int | None = 0
    pending_delete: dict[tuple[str, str], int] = field(default_factory=dict)
    objects: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    created: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[tuple[str, str]] = field(default_factory=list)
    kwargs_seen: list[dict[str, Any]] = field(default_factory=list)

    def create_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, body: dict[str, Any], **kw: Any
    ) -> dict[str, Any]:
        self.kwargs_seen.append(kw)
        if self.fail_create is not None and not self.create_then_fail:
            raise self.fail_create
        assert (group, version) == ("chaos-mesh.org", "v1alpha1")
        assert plural == body["kind"].lower()
        assert plural in {"podchaos", "networkchaos", "stresschaos"}
        obj = {**body, "status": {}}
        spec = body["spec"]
        victims = self._select(spec)
        containers = spec.get("containerNames")
        if spec.get("action") == "container-kill" and self.restart_containers:
            for pod in self.core.pods:
                for container in pod.status.container_statuses:
                    if pod.metadata.name in victims and container.name in containers:
                        container.restart_count += 1
        if spec.get("action") == "pod-kill":
            self.core.pods = [p for p in self.core.pods if p.metadata.name not in victims]
        picked = [(".", name) for name in victims]
        if "target" in spec:
            picked += [(".Target", name) for name in self._select(spec["target"])]
        status: dict[str, Any] = {"conditions": []}
        if self.final_condition:
            status["conditions"] = [{"type": self.final_condition, "status": "True"}]
        if self.report_records:
            status["experiment"] = {
                "containerRecords": [
                    {
                        "id": "/".join([namespace, name, *(containers or [])]),
                        "selectorKey": key,
                        "injectedCount": 1,
                        "phase": "Injected",
                        "events": list(self.record_events),
                    }
                    for key, name in picked
                ]
            }
        obj["status"] = status
        self.objects[(namespace, body["metadata"]["name"])] = obj
        self.created.append(body)
        if self.fail_create is not None:
            raise self.fail_create
        return obj

    def _select(self, spec: dict[str, Any]) -> list[str]:
        selector = spec["selector"]
        terms = [f"{k}={v}" for k, v in selector.get("labelSelectors", {}).items()]
        for e in selector.get("expressionSelectors", []):
            values = f"({','.join(e.get('values', []))})"
            terms.append(
                {
                    "In": f"{e['key']} in {values}",
                    "NotIn": f"{e['key']} notin {values}",
                    "Exists": e["key"],
                    "DoesNotExist": f"!{e['key']}",
                }[e["operator"]]
            )
        return [
            p.metadata.name
            for p in self.core.pods
            if p.status.phase == "Running" and matches_selector(",".join(terms), p.metadata.labels)
        ][: int(spec["value"])]

    def get_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **kw: Any
    ) -> dict[str, Any]:
        self.kwargs_seen.append(kw)
        key = (namespace, name)
        if key not in self.objects:
            raise FakeApiException(404, "not found")
        if key in self.pending_delete:
            left = self.pending_delete[key]
            if left == 0:
                del self.objects[key]
                del self.pending_delete[key]
                raise FakeApiException(404, "not found")
            if left > 0:
                self.pending_delete[key] = left - 1
        return self.objects[key]

    def delete_namespaced_custom_object(
        self, group: str, version: str, namespace: str, plural: str, name: str, **kw: Any
    ) -> dict[str, Any]:
        self.kwargs_seen.append(kw)
        key = (namespace, name)
        if key not in self.objects:
            raise FakeApiException(404, "not found")
        self.deleted.append(key)
        if self.delete_delay_gets == 0:
            del self.objects[key]
        else:
            self.objects[key]["metadata"]["deletionTimestamp"] = "2026-12-19T12:00:00Z"
            self.pending_delete[key] = (
                -1 if self.delete_delay_gets is None else self.delete_delay_gets
            )
        return {"status": "Success"}
