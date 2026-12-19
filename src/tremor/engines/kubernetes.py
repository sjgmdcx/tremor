"""Native engine using the official Kubernetes Python client."""

from __future__ import annotations

import random
from datetime import datetime, timezone
from typing import Any

from tremor.engines.base import EngineError, Injection, TargetSnapshot
from tremor.schema import Experiment


def _is_ready(pod: Any) -> bool:
    for cond in getattr(pod.status, "conditions", None) or []:
        if cond.type == "Ready":
            return bool(cond.status == "True")
    return False


def _is_eligible(pod: Any) -> bool:
    return pod.status.phase == "Running" and pod.metadata.deletion_timestamp is None


class KubernetesEngine:
    """Pod deletion through ``CoreV1Api``.

    ``core_v1`` is injected so tests can pass a fake; :meth:`from_kubeconfig`
    builds the real client. Credentials come from the kubeconfig (or
    ``KUBECONFIG``) on the machine running Tremor, never from the experiment file.
    """

    name = "kubernetes"

    def __init__(self, core_v1: Any, rng: random.Random | None = None) -> None:
        self._api = core_v1
        # Random target selection is a chaos choice, not a security one.
        self._rng = rng or random.Random()  # noqa: S311

    @classmethod
    def from_kubeconfig(cls, context: str | None = None) -> KubernetesEngine:
        from kubernetes import client, config

        try:
            config.load_kube_config(context=context)  # type: ignore[no-untyped-call]
        except Exception as exc:
            raise EngineError(f"cannot load kubeconfig (context={context!r}): {exc}") from exc
        return cls(core_v1=client.CoreV1Api())

    def _list(self, experiment: Experiment) -> list[Any]:
        br = experiment.blast_radius
        try:
            resp = self._api.list_namespaced_pod(br.namespace, label_selector=br.label_selector)
        except Exception as exc:
            raise EngineError(f"listing pods in {br.namespace!r} failed: {exc}") from exc
        return sorted(resp.items, key=lambda p: p.metadata.name)

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        pods = self._list(experiment)
        return TargetSnapshot(
            namespace=experiment.blast_radius.namespace,
            label_selector=experiment.blast_radius.label_selector,
            pods=[p.metadata.name for p in pods],
            ready=[p.metadata.name for p in pods if _is_ready(p) and _is_eligible(p)],
            taken_at=datetime.now(timezone.utc),
        )

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        br = experiment.blast_radius
        eligible = [p.metadata.name for p in self._list(experiment) if _is_eligible(p)]
        if not eligible:
            raise EngineError(
                f"no running pods match {br.label_selector!r} in namespace {br.namespace!r}"
            )
        targets = sorted(self._rng.sample(eligible, k=min(br.max_pods, len(eligible))))
        started = datetime.now(timezone.utc)
        grace = experiment.fault.grace_period_seconds
        if not dry_run:
            for name in targets:
                try:
                    self._api.delete_namespaced_pod(name, br.namespace, grace_period_seconds=grace)
                except Exception as exc:
                    raise EngineError(f"deleting pod {name!r} failed: {exc}") from exc
        return Injection(
            engine=self.name,
            fault_type=experiment.fault.type,
            targets=targets,
            started_at=started,
            dry_run=dry_run,
            details={"eligible": len(eligible), "gracePeriodSeconds": grace},
        )

    def halt(self, injection: Injection) -> str:
        return (
            "pod deletion is instantaneous and cannot be halted; "
            "recovery is left to the owning controller"
        )
