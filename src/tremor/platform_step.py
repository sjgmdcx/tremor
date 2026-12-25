"""What ``tremor request`` does besides, when it is a step of one particular chaos platform.

Most platforms need nothing: they read the exit code and stop the pod. Two need more, going by
the source of Chaos Mesh 2.8.10 and of LitmusChaos's chaos-runner and chaos-operator.

**Chaos Mesh** leaves a Workflow Task's pod running when the Workflow is aborted or the Task's
deadline passes; only deleting the Workflow deletes the pod. So the step reads its own
``WorkflowNode`` and stops the run when that says so.

**LitmusChaos** ignores the exit code. It reads the verdict from a ``ChaosResult`` that the
experiment's own pod has to write. That object outlives a run, so the last run's ``Pass`` is
overwritten before anything is asked for. The pod belongs to a Job that replaces a failed pod,
while Litmus gives up at the first failure. A replacement therefore asks for nothing.

Both check that they can do their part before the request is made. A step that could not be
stopped, or whose verdict nobody would see, starts no run.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

CHAOS_MESH = "chaos-mesh"
LITMUS = "litmus"
PLATFORMS = (CHAOS_MESH, LITMUS)

REQUEST_TIMEOUT = 5.0
WRITE_TRIES = 3


class PlatformError(Exception):
    """The step cannot do its part for the platform, so it must not ask for a run."""


class AlreadyAsked(Exception):
    """An earlier pod of this step was here first. The platform has been told."""


@dataclass
class Outcome:
    """How a request ended: its status, or as much as is known."""

    message: str
    status: dict[str, Any] = field(default_factory=dict)
    #: The platform or a signal stopped the step.
    stopped: bool = False


class Cluster(Protocol):
    def get(self, group: str, plural: str, namespace: str, name: str) -> dict[str, Any]: ...

    def create(self, group: str, plural: str, namespace: str, body: dict[str, Any]) -> None: ...

    def replace(self, group: str, plural: str, namespace: str, body: dict[str, Any]) -> None: ...

    def pod(self, namespace: str, name: str) -> dict[str, Any]: ...

    def pods_of_job(self, namespace: str, job: str) -> list[dict[str, Any]]: ...


class _KubeCluster:
    """Chaos Mesh and LitmusChaos both serve ``v1alpha1``."""

    def __init__(self, api_client: Any) -> None:
        from kubernetes import client

        self._client = api_client
        self._custom: Any = client.CustomObjectsApi(api_client)
        self._core: Any = client.CoreV1Api(api_client)

    def get(self, group: str, plural: str, namespace: str, name: str) -> dict[str, Any]:
        return dict(
            self._custom.get_namespaced_custom_object(
                group, "v1alpha1", namespace, plural, name, _request_timeout=REQUEST_TIMEOUT
            )
        )

    def create(self, group: str, plural: str, namespace: str, body: dict[str, Any]) -> None:
        self._custom.create_namespaced_custom_object(
            group, "v1alpha1", namespace, plural, body, _request_timeout=REQUEST_TIMEOUT
        )

    def replace(self, group: str, plural: str, namespace: str, body: dict[str, Any]) -> None:
        self._custom.replace_namespaced_custom_object(
            group,
            "v1alpha1",
            namespace,
            plural,
            body["metadata"]["name"],
            body,
            _request_timeout=REQUEST_TIMEOUT,
        )

    def pod(self, namespace: str, name: str) -> dict[str, Any]:
        found = self._core.read_namespaced_pod(name, namespace, _request_timeout=REQUEST_TIMEOUT)
        return dict(self._client.sanitize_for_serialization(found))

    def pods_of_job(self, namespace: str, job: str) -> list[dict[str, Any]]:
        found = self._core.list_namespaced_pod(
            namespace, label_selector=f"job-name={job}", _request_timeout=REQUEST_TIMEOUT
        )
        return list(self._client.sanitize_for_serialization(found)["items"])


def build_cluster(context: str | None) -> Cluster:
    from tremor.kube import api_client

    return _KubeCluster(api_client(context))


class Platform:
    """A platform that needs nothing: it reads the exit code and stops the pod."""

    #: A label for people, used if the caller gives none.
    requested_by: str | None = None
    #: The request's name, where two pods of one step must not make two requests.
    request_name: str | None = None

    def prepare(self) -> None:
        """Before the request. Raises :class:`PlatformError` or :class:`AlreadyAsked`."""

    def stop_reason(self) -> str | None:
        """Why the run is no longer wanted, or None. Called every few seconds."""
        return None

    def finish(self, outcome: Outcome, code: int) -> int:
        """Tell the platform how it ended, and return the exit code."""
        return code


def _env(name: str, why: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise PlatformError(f"${name} is not set: {why}")
    return value


def _describe(exc: Exception) -> str:
    status = getattr(exc, "status", None)
    return f"HTTP {status} {getattr(exc, 'reason', '') or ''}".strip() if status else str(exc)


class ChaosMeshTask(Platform):
    """A ``Task`` in a Chaos Mesh Workflow."""

    GROUP = "chaos-mesh.org"
    STOPPED = ("Aborted", "DeadlineExceed")

    def __init__(self, cluster: Cluster, window: float, clock: Callable[[], float]) -> None:
        from tremor.kube import pod_namespace

        self._node = _env(
            "WORKFLOW_NODE",
            "set it from the pod's label chaos-mesh.org/controlled-by, as in "
            "examples/steps/chaos-mesh/workflow.yaml",
        )
        namespace = pod_namespace()
        if namespace is None:
            raise PlatformError("a Chaos Mesh step has to run in the Task's pod")
        self._namespace = namespace
        self._cluster = cluster
        self._window = window
        self._clock = clock
        self._read_at = clock()
        self.requested_by = f"Chaos Mesh {self._namespace}/{self._node}"

    def _look(self) -> str | None:
        try:
            node = self._cluster.get(self.GROUP, "workflownodes", self._namespace, self._node)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise
            return "the Workflow was deleted"
        self._read_at = self._clock()
        for condition in (node.get("status") or {}).get("conditions") or []:
            if condition.get("type") in self.STOPPED and condition.get("status") == "True":
                return f"Chaos Mesh marked this Task {condition['type']}"
        return None

    def prepare(self) -> None:
        try:
            reason = self._look()
        except Exception as exc:
            raise PlatformError(
                f"cannot read workflownodes in {self._namespace}, so aborting the Workflow would "
                f"not stop the run: {_describe(exc)}"
            ) from exc
        if reason:
            raise PlatformError(reason)

    def stop_reason(self) -> str | None:
        try:
            return self._look()
        except Exception as exc:
            if self._clock() - self._read_at > self._window:
                return (
                    f"this Task's WorkflowNode could not be read for {self._window:g}s, so an "
                    f"abort would go unseen: {_describe(exc)}"
                )
            return None


class LitmusExperiment(Platform):
    """The pod of a LitmusChaos ``ChaosExperiment``."""

    GROUP = "litmuschaos.io"

    def __init__(self, cluster: Cluster, sleep: Callable[[float], None]) -> None:
        why = "LitmusChaos sets it on the pod of a ChaosExperiment"
        self._engine = _env("CHAOSENGINE", why)
        self._experiment = _env("EXPERIMENT_NAME", why)
        self._namespace = _env("CHAOS_NAMESPACE", why)
        self._uid = _env("CHAOS_UID", why)
        self._pod = _env("POD_NAME", why)
        self._instance = os.environ.get("INSTANCE_ID", "").strip()
        self._cluster = cluster
        self._sleep = sleep
        self.requested_by = f"LitmusChaos {self._namespace}/{self._engine}"

    @property
    def _name(self) -> str:
        """The name under which chaos-runner looks for it."""
        parts = [self._engine, self._experiment, self._instance]
        return "-".join(part for part in parts if part)

    def prepare(self) -> None:
        try:
            pod = self._cluster.pod(self._namespace, self._pod)["metadata"]
            job = pod["labels"]["job-name"]
            siblings = self._cluster.pods_of_job(self._namespace, job)
            again = any(p["metadata"]["name"] != self._pod for p in siblings)
            if again:
                self._write("Error", "Error", "0", "an earlier pod of this Job ended early")
            else:
                self._write("Running", "Awaited", "Awaited")
        except Exception as exc:
            raise PlatformError(
                f"cannot write the ChaosResult {self._namespace}/{self._name}, so nobody would "
                f"learn the verdict: {_describe(exc)}"
            ) from exc
        if again:
            raise AlreadyAsked(f"another pod of the Job {job} was here first")
        owner = (pod.get("ownerReferences") or [{}])[0].get("uid") or job
        self.request_name = f"litmus-{hashlib.sha256(owner.encode()).hexdigest()[:16]}"

    def finish(self, outcome: Outcome, code: int) -> int:
        status = outcome.status
        result: tuple[str, str, str, str | None]
        if status.get("passed") is True:
            result = ("Completed", "Pass", "100", None)
        elif outcome.stopped:
            result = ("Stopped", "Stopped", "0", outcome.message)
        elif status.get("verdict") == "refuted":
            result = ("Completed", "Fail", "0", outcome.message)
        else:
            result = ("Error", "Error", "0", outcome.message)
        for left in reversed(range(WRITE_TRIES)):
            try:
                self._write(*result)
                return 0
            except Exception as exc:
                problem = _describe(exc)
            if left:
                self._sleep(1.0)
        from tremor.request_cli import say

        say(f"cannot write the ChaosResult {self._namespace}/{self._name}: {problem}")
        return 1

    def _write(self, phase: str, verdict: str, score: str, reason: str | None = None) -> None:
        try:
            result = self._cluster.get(self.GROUP, "chaosresults", self._namespace, self._name)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise
            result = {}
        write = self._cluster.replace if result else self._cluster.create
        result["apiVersion"] = f"{self.GROUP}/v1alpha1"
        result["kind"] = "ChaosResult"
        meta = result.setdefault("metadata", {"name": self._name, "namespace": self._namespace})
        # The operator finds the results of a ChaosEngine by this label.
        meta["labels"] = {**(meta.get("labels") or {}), "chaosUID": self._uid}
        result["spec"] = {"engine": self._engine, "experiment": self._experiment}
        if self._instance:
            result["spec"]["instance"] = self._instance
        status: dict[str, Any] = result.setdefault("status", {})
        status["experimentStatus"] = {
            "phase": phase,
            "verdict": verdict,
            "probeSuccessPercentage": score,
        }
        if reason:
            status["experimentStatus"]["errorOutput"] = {
                "errorCode": f"TREMOR_{verdict.upper()}",
                "reason": reason,
            }
        history = {
            "passedRuns": 0,
            "failedRuns": 0,
            "stoppedRuns": 0,
            **(status.get("history") or {}),
        }
        counted = {"Pass": "passedRuns", "Fail": "failedRuns", "Stopped": "stoppedRuns"}
        if verdict in counted:
            history[counted[verdict]] += 1
        status["history"] = history
        write(self.GROUP, "chaosresults", self._namespace, result)


def build_platform(
    name: str | None,
    context: str | None,
    *,
    window: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> Platform:
    if name == CHAOS_MESH:
        return ChaosMeshTask(build_cluster(context), window, clock)
    if name == LITMUS:
        return LitmusExperiment(build_cluster(context), sleep)
    return Platform()
