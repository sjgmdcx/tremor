"""Native engine using the official Kubernetes Python client."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from tremor.engines.base import (
    EngineError,
    Injection,
    NothingOptedIn,
    RestoreResult,
    TargetSnapshot,
    describe_error,
)
from tremor.engines.budgets import check_budgets
from tremor.schema import BlastRadius, Experiment, PodDeleteFault, is_in_pod_fault, takes_pods_down
from tremor.targeting import Selection, belongs_to, resolve

#: Default per-request timeout for Kubernetes API calls, in seconds.
DEFAULT_REQUEST_TIMEOUT = 10.0
#: Seconds between readiness checks while restoring.
RESTORE_POLL_SECONDS = 2.0


def _is_ready(pod: Any) -> bool:
    for cond in getattr(pod.status, "conditions", None) or []:
        if cond.type == "Ready":
            return bool(cond.status == "True")
    return False


def _is_eligible(pod: Any) -> bool:
    return pod.status.phase == "Running" and pod.metadata.deletion_timestamp is None


def kill_record(pod: Any) -> dict[str, Any]:
    """What the run record says about one deleted pod. Its name alone is soon meaningless."""
    owner = next(
        (o for o in getattr(pod.metadata, "owner_references", None) or [] if o.controller), None
    )
    return {
        "pod": pod.metadata.name,
        "uid": getattr(pod.metadata, "uid", None),
        "node": getattr(pod.spec, "node_name", None),
        "owner": f"{owner.kind.lower()}/{owner.name}" if owner is not None else None,
        "at": datetime.now(timezone.utc).isoformat(),
    }


def pods_to_hit(radius: BlastRadius, running: int) -> int:
    """How many of the ``running`` pods the fault hits.

    Raises :class:`EngineError` if the share the file asks for cannot be hit as written.
    """
    if radius.percent is None:
        return min(radius.max_pods, running)
    share = f"{radius.percent}% of {running} running pod(s)"
    hit = running * radius.percent // 100
    if hit < 1:
        raise EngineError(
            f"{share} is less than one pod; percent has to be at least {-(-100 // running)}"
        )
    if hit > radius.max_pods:
        raise EngineError(f"{share} is {hit}, but blastRadius.maxPods is {radius.max_pods}")
    return hit


class KubernetesEngine:
    """Pod deletion through ``CoreV1Api``.

    The clients are injected so tests can pass fakes; :meth:`from_kubeconfig` builds
    the real ones. ``apps_v1`` is needed only for a blast radius that names a workload, and
    ``policy_v1`` only to inject. Without one that is needed, the run is refused.
    Credentials come from the kubeconfig (or ``KUBECONFIG``) on the machine running
    Tremor, never from the experiment file.

    Restore for pod deletion means waiting for the owning controller to bring
    the ready count back to the baseline, within ``restore.timeoutSeconds``.
    Tremor does not recreate pods itself.
    """

    name = "kubernetes"

    def __init__(
        self,
        core_v1: Any,
        rng: random.Random | None = None,
        *,
        apps_v1: Any = None,
        policy_v1: Any = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = core_v1
        self._apps = apps_v1
        self._policy = policy_v1
        self._selections: dict[str, Selection] = {}
        self._so_far: Injection | None = None
        # Random target selection is a chaos choice, not a security one.
        self._rng = rng or random.Random()  # noqa: S311
        self._timeout = request_timeout
        self._sleep = sleep
        self._clock = clock

    @classmethod
    def from_kubeconfig(cls, context: str | None = None) -> KubernetesEngine:
        from kubernetes import client

        from tremor.kube import load_config

        load_config(context)
        return cls(
            core_v1=client.CoreV1Api(),
            apps_v1=client.AppsV1Api(),
            policy_v1=client.PolicyV1Api(),
        )

    def selection(self, experiment: Experiment) -> Selection:
        """The blast radius's selector. A workload is read once: its selector cannot change,
        and restore must still work if it is gone."""
        radius = experiment.blast_radius
        key = radius.model_dump_json()
        if key not in self._selections:
            self._selections[key] = resolve(radius, self._apps, self._timeout)
        return self._selections[key]

    def _list(self, namespace: str, label_selector: str) -> list[Any]:
        try:
            resp = self._api.list_namespaced_pod(
                namespace, label_selector=label_selector, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise EngineError(
                f"listing pods in {namespace!r} failed: {describe_error(exc)}"
            ) from exc
        return sorted(resp.items, key=lambda p: p.metadata.name)

    def running_pods(self, namespace: str, label_selector: str) -> list[Any]:
        """Pods a fault can hit: running and not already being deleted."""
        return [p for p in self._list(namespace, label_selector) if _is_eligible(p)]

    def eligible(self, experiment: Experiment) -> list[Any]:
        """The blast radius's running pods, if there are any and all are the ones it means."""
        br = experiment.blast_radius
        pods = self.running_pods(br.namespace, str(self.selection(experiment)))
        if (
            not pods
            and br.opt_in_label is not None
            and not self._list(br.namespace, str(self.selection(experiment)))
        ):
            raise NothingOptedIn(
                f"no pods {br.pods_text()} in namespace {br.namespace!r}; nothing was done"
            )
        if not pods:
            raise EngineError(f"no running pods {br.pods_text()} in namespace {br.namespace!r}")
        if br.workload_ref is not None:
            strays = [p.metadata.name for p in pods if not belongs_to(p, br.workload_ref)]
            if strays:
                raise EngineError(
                    f"pod(s) {', '.join(strays)} match the selector of {br.workload_ref.ref} but "
                    f"do not belong to {br.workload_ref.ref}; leave them out with excludeLabels"
                )
        return pods

    def choose(self, experiment: Experiment, eligible: list[Any]) -> list[str]:
        """Names of as many of the eligible pods as the blast radius allows, at random."""
        names = [p.metadata.name for p in eligible]
        hit = pods_to_hit(experiment.blast_radius, len(names))
        return sorted(self._rng.sample(names, k=hit))

    def targeting_details(self, experiment: Experiment, eligible: list[Any]) -> dict[str, Any]:
        """What the injection record says about the choice. Refuses one that breaks a budget."""
        br = experiment.blast_radius
        details: dict[str, Any] = {"eligible": len(eligible)}
        if br.percent is not None:
            details["percent"] = br.percent
        if takes_pods_down(experiment.fault):
            allowed = self.check_budgets(br, eligible, pods_to_hit(br, len(eligible)))
            if allowed:
                details["disruptionsAllowed"] = allowed
        return details

    def check_budgets(self, radius: BlastRadius, pods: list[Any], down: int) -> dict[str, int]:
        """See :func:`tremor.engines.budgets.check_budgets`. Reads nothing if told to ignore."""
        if radius.pod_disruption_budgets == "ignore":
            return {}
        return check_budgets(
            self._policy,
            radius.namespace,
            pods,
            down,
            timeout=self._timeout,
            sleep=self._sleep,
            clock=self._clock,
        )

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        br = experiment.blast_radius
        selector = str(self.selection(experiment))
        pods = self._list(br.namespace, selector)
        return TargetSnapshot(
            namespace=br.namespace,
            label_selector=selector,
            pods=[p.metadata.name for p in pods],
            ready=[p.metadata.name for p in pods if _is_ready(p) and _is_eligible(p)],
            taken_at=datetime.now(timezone.utc),
        )

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        self._so_far = None
        fault = experiment.fault
        if not isinstance(fault, PodDeleteFault):
            hint = "; it needs --engine chaos-mesh or litmus" if is_in_pod_fault(experiment) else ""
            raise EngineError(f"the {self.name} pod engine cannot run fault {fault.type!r}{hint}")
        br = experiment.blast_radius
        eligible = self.eligible(experiment)
        details = self.targeting_details(experiment, eligible)
        targets = self.choose(experiment, eligible)
        started = datetime.now(timezone.utc)
        grace = fault.grace_period_seconds
        injection = Injection(
            engine=self.name,
            fault_type=fault.type,
            targets=targets,
            started_at=started,
            dry_run=dry_run,
            details={**details, "gracePeriodSeconds": grace},
        )
        if not dry_run:
            pods = {p.metadata.name: p for p in eligible}
            kills: list[dict[str, Any]] = []
            for name in targets:
                try:
                    self._api.delete_namespaced_pod(
                        name,
                        br.namespace,
                        grace_period_seconds=grace,
                        _request_timeout=self._timeout,
                    )
                except Exception as exc:
                    raise EngineError(
                        f"deleting pod {name!r} failed: {describe_error(exc)}"
                    ) from exc
                kills.append(kill_record(pods[name]))
                injection = injection.model_copy(
                    update={
                        "targets": [k["pod"] for k in kills],
                        "details": {**injection.details, "kills": list(kills)},
                    }
                )
                self._so_far = injection
        return injection

    def injected_so_far(self) -> Injection | None:
        return self._so_far

    def halt(self, injection: Injection) -> str:
        return (
            "pod deletion is instantaneous and cannot be halted; "
            "recovery is left to the owning controller"
        )

    def restore(
        self,
        experiment: Experiment,
        before: TargetSnapshot | None,
        *,
        outstanding: Callable[[], str | None] | None = None,
    ) -> RestoreResult:
        """Wait for the ready count to return to its baseline.

        ``outstanding`` names anything else that has not recovered yet, or returns None.
        """
        want = max(len(before.ready), 1) if before is not None else 1
        timeout = experiment.restore.timeout_seconds
        start = self._clock()
        ready = 0
        last_error: str | None = None
        waiting_for: str | None = None
        while True:
            try:
                waiting_for = outstanding() if outstanding is not None else None
                ready = len(self.snapshot(experiment).ready)
                last_error = None
            except EngineError as exc:
                last_error = str(exc)
            waited = self._clock() - start
            if last_error is None and waiting_for is None and ready >= want:
                return RestoreResult(
                    ok=True,
                    detail=f"{ready}/{want} pods ready after {waited:.1f}s",
                    waited_seconds=waited,
                )
            if waited >= timeout:
                detail = f"{ready}/{want} pods ready after {waited:.1f}s (timeout {timeout}s)"
                if waiting_for:
                    detail += f"; {waiting_for}"
                if last_error:
                    detail += f"; last error: {last_error}"
                return RestoreResult(ok=False, detail=detail, waited_seconds=waited)
            self._sleep(min(RESTORE_POLL_SECONDS, timeout - waited))
