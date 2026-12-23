"""Kubernetes probes: one number from the API server, compared with a threshold.

- ``available-replicas``: how many replicas the workload's controller reports available.
- ``disruptions-allowed``: how many more pods a PodDisruptionBudget lets go.
- ``restart-count``: how many times containers restarted since the run's first check.

The first two are what the cluster's controllers last wrote, so they lag what happened by
as long as the controllers do, and stand still if the controller manager is down.

Every read is a ``get`` or a ``list``. Like any probe, one that cannot get its number
fails its check and never raises.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from tremor.engines.base import EngineError
from tremor.probes import ProbeOutcome, judge
from tremor.schema import BlastRadius, KubernetesProbe
from tremor.symptoms import Symptom
from tremor.targeting import read_workload, resolve

#: How many restarted containers a check names.
_MAX_NAMED = 3


@dataclass(frozen=True)
class Apis:
    """The three client APIs the checks read."""

    core: Any
    apps: Any
    policy: Any


def connect(context: str | None) -> Apis:
    """Clients for the cluster ``context`` reaches, which give up after one attempt.

    By default the client tries a timed-out read three more times, so a check could take
    four times its ``timeoutSeconds``.
    """
    from kubernetes import client

    from tremor import kube

    kube.load_config(context)
    config = client.Configuration.get_default_copy()
    config.retries = False
    api = client.ApiClient(config)
    return Apis(
        core=client.CoreV1Api(api), apps=client.AppsV1Api(api), policy=client.PolicyV1Api(api)
    )


@dataclass
class _Restarts:
    """Restarts since the first look, by container. Those of deleted pods are kept."""

    seen: dict[tuple[str, str], int] = field(default_factory=dict)
    since: dict[str, int] = field(default_factory=dict)

    def look(self, pods: list[Any], *, baseline: bool = False) -> None:
        for pod in pods:
            status = pod.status
            for container in [
                *(status.init_container_statuses or []),
                *(status.container_statuses or []),
            ]:
                key = (str(pod.metadata.uid), container.name)
                more = container.restart_count - self.seen.get(key, 0)
                self.seen[key] = container.restart_count
                if more > 0 and not baseline:
                    label = f"{pod.metadata.name}/{container.name}"
                    self.since[label] = self.since.get(label, 0) + more

    def named(self) -> str:
        names = sorted(self.since)
        more = f" and {len(names) - _MAX_NAMED} more" if len(names) > _MAX_NAMED else ""
        return ", ".join(names[:_MAX_NAMED]) + more


class KubernetesReader:
    """Evaluates the kubernetes probes of one run, whose restart counts it remembers."""

    def __init__(self, radius: BlastRadius, *, connect: Callable[[], Apis]) -> None:
        self._radius = radius
        self._namespace = radius.namespace
        self._selector: str | None = None
        self._connect = connect
        self._apis: Apis | None = None
        self._restarts: dict[str, _Restarts] = {}
        self._lock = threading.Lock()

    def evaluate(self, probe: KubernetesProbe) -> ProbeOutcome:
        namespace = probe.namespace or self._namespace
        try:
            if probe.workload is not None:
                return self._replicas(probe, namespace)
            if probe.pod_disruption_budget is not None:
                return self._disruptions(probe, namespace)
            return self._restart_count(probe, namespace)
        except Exception as exc:
            return _unreadable(exc, probe, namespace)

    def _api(self) -> Apis:
        with self._lock:
            if self._apis is None:
                self._apis = self._connect()
            return self._apis

    def _blast_radius_selector(self, timeout: float) -> str:
        """Read once if it takes a read: a workload's selector cannot change."""
        apps = self._api().apps
        if self._selector is None:
            self._selector = str(resolve(self._radius, apps, timeout))
        return self._selector

    def _replicas(self, probe: KubernetesProbe, namespace: str) -> ProbeOutcome:
        if probe.workload is None:  # refused by validation
            raise ValueError("no workload")
        found = read_workload(self._api().apps, probe.workload, namespace, probe.timeout_seconds)
        return judge(
            found.status.available_replicas or 0,
            probe.comparator,
            probe.threshold,
            Symptom.KUBERNETES_THRESHOLD,
            f"{found.spec.replicas} replicas wanted",
        )

    def _disruptions(self, probe: KubernetesProbe, namespace: str) -> ProbeOutcome:
        found = self._api().policy.read_namespaced_pod_disruption_budget(
            probe.pod_disruption_budget, namespace, _request_timeout=probe.timeout_seconds
        )
        status = found.status
        # Kubernetes defines disruptionsAllowed only for the generation it was worked out for.
        if status is None or status.observed_generation != found.metadata.generation:
            return ProbeOutcome(
                ok=False,
                detail="the budget's status is out of date; its controller has not caught up",
                symptom=Symptom.PROBE_INVALID_RESULT,
            )
        return judge(
            status.disruptions_allowed,
            probe.comparator,
            probe.threshold,
            Symptom.KUBERNETES_THRESHOLD,
        )

    def _restart_count(self, probe: KubernetesProbe, namespace: str) -> ProbeOutcome:
        selector = probe.label_selector or self._blast_radius_selector(probe.timeout_seconds)
        pods = (
            self._api()
            .core.list_namespaced_pod(
                namespace, label_selector=selector, _request_timeout=probe.timeout_seconds
            )
            .items
        )
        with self._lock:
            count = self._restarts.get(probe.name)
            if count is None:
                if not pods:
                    return ProbeOutcome(
                        ok=False,
                        detail=f"no pods in namespace {namespace} match {selector!r}",
                        symptom=Symptom.PROBE_INVALID_RESULT,
                    )
                count = self._restarts[probe.name] = _Restarts()
                count.look(pods, baseline=True)
            else:
                count.look(pods)
            return judge(
                sum(count.since.values()),
                probe.comparator,
                probe.threshold,
                Symptom.KUBERNETES_THRESHOLD,
                count.named(),
            )


def _unreadable(exc: Exception, probe: KubernetesProbe, namespace: str) -> ProbeOutcome:
    from urllib3.exceptions import HTTPError, NewConnectionError
    from urllib3.exceptions import TimeoutError as Urllib3Timeout

    # urllib3 files a refused connection under timeouts too.
    timed_out = isinstance(exc, (Urllib3Timeout, TimeoutError))
    if timed_out and not isinstance(exc, NewConnectionError):
        return ProbeOutcome(
            ok=False,
            detail=f"timed out after {probe.timeout_seconds:g}s",
            symptom=Symptom.PROBE_TIMEOUT,
        )
    status = getattr(exc, "status", None)
    if status:
        hint = (
            f"; the account may not read this in namespace {namespace}. In the Helm chart, "
            "list the namespace in probes.kubernetes.namespaces"
            if status == 403
            else ""
        )
        reason = getattr(exc, "reason", None) or "error"
        return ProbeOutcome(
            ok=False,
            detail=f"the API server returned {status} {reason}{hint}",
            symptom=Symptom.PROBE_HTTP_STATUS,
        )
    if isinstance(exc, (HTTPError, OSError, EngineError)) or status is not None:
        return ProbeOutcome(
            ok=False,
            detail=f"request failed: {exc}",
            symptom=Symptom.PROBE_CONNECTION_ERROR,
        )
    return ProbeOutcome(
        ok=False,
        detail=f"cannot read the value: {type(exc).__name__}: {exc}",
        symptom=Symptom.PROBE_INVALID_RESULT,
    )
