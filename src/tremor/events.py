"""Kubernetes Events on the objects a run targets.

Someone looking at a pod that just died, a Deployment that was scaled down or a node
that was just cordoned sees in ``kubectl get events`` that Tremor did it and which run to
ask about. Each target gets one Event when its fault is injected and one when the restore
ends.

Events are a courtesy, never part of the run: they are written on a background thread,
and one that cannot be written changes nothing but a line on stderr. Like the sinks,
they carry only public fields of the run record.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from tremor.background import Background
from tremor.resources import label_prefix
from tremor.schema import (
    Experiment,
    RolloutRestartFault,
    ScaleDownFault,
    TcpFault,
    TrafficFault,
    is_control_plane_fault,
    is_node_fault,
)
from tremor.targeting import read_workload, resolve

if TYPE_CHECKING:
    from tremor.engines.base import Injection
    from tremor.runner import RunResult

COMPONENT = "tremor"
#: The API server accepts Events on cluster-scoped objects, such as nodes, only here.
CLUSTER_SCOPED_NAMESPACE = "default"
REQUEST_TIMEOUT_SECONDS = 5.0


def _reason(exc: Exception) -> str:
    """One line. An API error's own text runs to its headers and body."""
    status = getattr(exc, "status", None)
    if status:
        return f"{status} {getattr(exc, 'reason', '')}".strip()
    return f"{type(exc).__name__}: {exc}"


def _traffic_target(fault: TrafficFault) -> dict[str, Any]:
    if isinstance(fault, TcpFault):
        return {"apiVersion": "v1", "kind": "Service", "name": fault.proxy.service}
    if fault.route is not None:
        return {
            "apiVersion": "gateway.networking.k8s.io/v1",
            "kind": fault.route.kind,
            "name": fault.route.name,
        }
    return {"apiVersion": "v1", "kind": "Service", "name": fault.service}


class TargetEvents:
    """Observes one run and writes its Events, with a ``CoreV1Api`` and an ``AppsV1Api``."""

    def __init__(self, core_v1: Any, apps_v1: Any, experiment: Experiment, run_id: str) -> None:
        self._api = core_v1
        self._apps = apps_v1
        self._experiment = experiment
        self._run_id = run_id
        self._nodes = is_node_fault(experiment) or is_control_plane_fault(experiment)
        fault = experiment.fault
        #: The Deployment or StatefulSet a workload fault acts on, its only target.
        self._workload = (
            fault.workload if isinstance(fault, (ScaleDownFault, RolloutRestartFault)) else None
        )
        #: What the requests go to, or the proxy the connections go through: its only target.
        self._traffic = _traffic_target(fault) if isinstance(fault, TrafficFault) else None
        self._namespace = (
            CLUSTER_SCOPED_NAMESPACE if self._nodes else experiment.blast_radius.namespace
        )
        self._targets: list[str] = []
        self._uids: dict[str, str] = {}
        self._wanted = 0
        self._written = 0
        self._error: str | None = None
        self._worker = Background("tremor-events")

    def phase(self, name: str) -> None:
        if name == "steady-state":
            # Before the fault: a deleted pod can no longer be asked for its uid.
            self._worker.submit(self._read_uids)

    def injected(self, injection: Injection) -> None:
        if injection.dry_run:
            return
        # Control-plane targets are node/component, so several can share a node.
        names = [t.split("/", 1)[0] if self._nodes else t for t in injection.targets]
        self._targets = list(dict.fromkeys(names))
        self._write(
            "ChaosInjected",
            "Normal",
            f"injected {injection.fault_type} (engine {injection.engine})",
        )

    def finish(self, result: RunResult) -> None:
        if result.restore is None:
            return
        if result.restore.ok:
            self._write(
                "ChaosRestored",
                "Normal",
                f"ended: the blast radius was restored after {result.restore.waited_seconds:.1f}s",
            )
        else:
            self._write(
                "ChaosNotRestored",
                "Warning",
                "ended, but the blast radius did not return to its baseline in time",
            )

    def close(self, timeout: float) -> str | None:
        """Wait for the last Events. Returns what went wrong, if anything did."""
        if not self._worker.close(timeout):
            return f"{self._wanted - self._written} of {self._wanted} not written in time"
        if self._error is not None:
            return f"{self._wanted - self._written} of {self._wanted} not written: {self._error}"
        return None

    def _read_uids(self) -> None:
        """Best effort: an Event without a uid is still found by its object's name."""
        try:
            if self._nodes:
                names = self._experiment.nodes.names if self._experiment.nodes is not None else []
                found = [
                    self._api.read_node(n, _request_timeout=REQUEST_TIMEOUT_SECONDS) for n in names
                ]
            elif self._workload is not None:
                found = [
                    read_workload(
                        self._apps, self._workload, self._namespace, REQUEST_TIMEOUT_SECONDS
                    )
                ]
            elif self._traffic is not None:
                if self._traffic["kind"] != "Service":
                    return
                found = [
                    self._api.read_namespaced_service(
                        self._traffic["name"],
                        self._namespace,
                        _request_timeout=REQUEST_TIMEOUT_SECONDS,
                    )
                ]
            else:
                selection = resolve(
                    self._experiment.blast_radius, self._apps, REQUEST_TIMEOUT_SECONDS
                )
                found = self._api.list_namespaced_pod(
                    self._namespace,
                    label_selector=str(selection),
                    _request_timeout=REQUEST_TIMEOUT_SECONDS,
                ).items
            self._uids = {o.metadata.name: o.metadata.uid for o in found}
        except Exception:
            self._uids = {}

    def _write(self, reason: str, kind: str, what: str) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        message = f"Tremor run {self._run_id} of experiment {self._experiment.metadata.name} {what}"
        self._wanted += len(self._targets)
        for index, target in enumerate(self._targets):
            self._worker.submit(
                lambda index=index, target=target: self._create(  # type: ignore[misc]
                    index, target, reason, kind, message, now
                )
            )

    def _create(
        self, index: int, target: str, reason: str, kind: str, message: str, now: str
    ) -> None:
        involved: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "Node" if self._nodes else "Pod",
            "name": target,
        }
        if self._workload is not None:
            target = self._workload.name  # the engine reports it as kind/name
            involved = {"apiVersion": "apps/v1", "kind": self._workload.kind, "name": target}
        if self._traffic is not None:
            involved, target = dict(self._traffic), self._traffic["name"]
        if not self._nodes:
            involved["namespace"] = self._namespace
        if uid := self._uids.get(target):
            involved["uid"] = uid
        body = {
            "apiVersion": "v1",
            "kind": "Event",
            "metadata": {
                "name": f"tremor-{self._run_id}-{reason.lower()}-{index}",
                "namespace": self._namespace,
                "labels": {
                    "app.kubernetes.io/managed-by": COMPONENT,
                    f"{label_prefix()}/run-id": self._run_id,
                },
            },
            "involvedObject": involved,
            "reason": reason,
            "type": kind,
            "message": message,
            "source": {"component": COMPONENT},
            "reportingComponent": COMPONENT,
            "reportingInstance": self._run_id,
            "firstTimestamp": now,
            "lastTimestamp": now,
            "count": 1,
        }
        try:
            self._api.create_namespaced_event(
                self._namespace, body, _request_timeout=REQUEST_TIMEOUT_SECONDS
            )
            self._written += 1
        except Exception as exc:
            self._error = _reason(exc)
