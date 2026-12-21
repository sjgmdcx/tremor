"""Control-plane faults on kind: stop the scheduler or controller manager, then start it.

kind runs each control-plane component as a static pod whose manifest lives in
``/etc/kubernetes/manifests`` inside the node's docker container. Moving a manifest
out of that directory makes the kubelet stop the component. Moving it back starts it.
Tremor does both through ``docker exec``, not through the Kubernetes API, so the
undo does not depend on the control plane it has just disturbed.

The guard rails are the point. Before a stop, and on a dry run, the run is refused if:

- the tool config has not set ``controlPlaneFaults.enabled``, or the duration is over
  its ``maxDurationSeconds``;
- Tremor runs inside the cluster (the restore must come from the host running kind);
- no control-plane node is visible, which is how managed control planes (EKS, GKE,
  AKS and similar) look, or any node is not a kind node on the docker provider;
- the target node is not a control-plane node, or several exist and none is named;
- the docker container with that name is not the kind control plane of that cluster;
- the component is not running and Ready, its manifest is missing, or an earlier
  run left a parked manifest behind.

Before the manifest moves, a timer starts inside the node container that moves it
back after ``duration + restore.timeoutSeconds + BACKSTOP_MARGIN_SECONDS``. It is a
dead man's switch: if Tremor is killed outright, the component still comes back.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from tremor.engines.base import (
    EngineError,
    Injection,
    RestoreResult,
    TargetSnapshot,
    UndoAction,
    UndoRecorder,
    record_undo,
)
from tremor.engines.kubernetes import DEFAULT_REQUEST_TIMEOUT, KubernetesEngine, _describe
from tremor.engines.nodes import (
    CONTROL_PLANE_LABELS,
    RunnerIdentity,
    detect_runner,
)
from tremor.schema import ControlPlaneStopFault, Experiment
from tremor.toolconfig import (
    ControlPlaneNotAllowedError,
    ToolConfig,
    check_control_plane_allowed,
)

MANIFEST_DIR = "/etc/kubernetes/manifests"
#: Where stopped components' manifests wait. Outside the kubelet's manifest directory.
PARKED_DIR = "/etc/kubernetes/tremor-parked"
#: Extra seconds the backstop waits beyond the run's own fault window and restore.
BACKSTOP_MARGIN_SECONDS = 30
#: How long to wait for the kubelet to stop the component after its manifest moves.
STOP_TIMEOUT_SECONDS = 90
#: Seconds between checks while stopping and restoring.
POLL_SECONDS = 2.0
KIND_CLUSTER_LABEL = "io.x-k8s.kind.cluster"
KIND_ROLE_LABEL = "io.x-k8s.kind.role"
#: Seconds a single docker command may take.
DOCKER_TIMEOUT_SECONDS = 30.0


class ControlPlaneGuardError(EngineError):
    """A guard rail refused the control-plane fault. Nothing was changed."""


class NodeShell(Protocol):
    """File operations inside a kind node container, without the Kubernetes API."""

    def labels(self, container: str) -> dict[str, str]:
        """The container's labels. Raise :class:`EngineError` if there is no such container."""
        ...

    def exists(self, container: str, path: str) -> bool: ...

    def list_dir(self, container: str, path: str) -> list[str]:
        """Entries in ``path``, or an empty list if it does not exist."""
        ...

    def move_if_present(self, container: str, src: str, dst: str) -> bool:
        """Move ``src`` to ``dst`` if ``src`` exists. Return whether it moved."""
        ...

    def start_backstop(self, container: str, delay_seconds: int, src: str, dst: str) -> None:
        """Start a detached timer in the container that moves ``src`` back to ``dst``."""
        ...

    def manual_move(self, container: str, src: str, dst: str) -> str:
        """The command a person runs to make the same move by hand."""
        ...


Runner = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


def _run_process(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    # argv is built from fixed strings and validated node names, never a shell string.
    return subprocess.run(  # noqa: S603
        argv, capture_output=True, text=True, timeout=timeout, check=False
    )


class DockerNodeShell:
    """:class:`NodeShell` over the ``docker`` CLI on the host that runs kind."""

    def __init__(self, docker: str = "docker", run: Runner = _run_process) -> None:
        self._docker = docker
        self._run = run

    def _call(self, args: list[str]) -> str:
        argv = [self._docker, *args]
        try:
            proc = self._run(argv, DOCKER_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EngineError(f"{' '.join(argv[:3])} failed: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise EngineError(f"{' '.join(argv[:3])} exited {proc.returncode}: {detail}")
        return proc.stdout

    def _sh(self, container: str, script: str) -> str:
        return self._call(["exec", container, "sh", "-c", script])

    def labels(self, container: str) -> dict[str, str]:
        out = self._call(["inspect", "--format", "{{json .Config.Labels}}", container])
        try:
            data = json.loads(out or "null")
        except json.JSONDecodeError as exc:
            raise EngineError(f"cannot read labels of container {container!r}") from exc
        return {str(k): str(v) for k, v in (data or {}).items()}

    def exists(self, container: str, path: str) -> bool:
        q = shlex.quote(path)
        return self._sh(container, f"if [ -e {q} ]; then echo yes; else echo no; fi").strip() == (
            "yes"
        )

    def list_dir(self, container: str, path: str) -> list[str]:
        q = shlex.quote(path)
        out = self._sh(container, f"if [ -d {q} ]; then ls -A {q}; fi")
        return sorted(line for line in out.splitlines() if line.strip())

    @staticmethod
    def _move_script(src: str, dst: str) -> str:
        s, d = shlex.quote(src), shlex.quote(dst)
        parent = shlex.quote(dst.rsplit("/", 1)[0] or "/")
        return f"if [ -e {s} ]; then mkdir -p {parent} && mv {s} {d} && echo moved; fi"

    def move_if_present(self, container: str, src: str, dst: str) -> bool:
        return self._sh(container, self._move_script(src, dst)).strip() == "moved"

    def start_backstop(self, container: str, delay_seconds: int, src: str, dst: str) -> None:
        script = f"sleep {int(delay_seconds)}; {self._move_script(src, dst)}"
        self._call(["exec", "-d", container, "sh", "-c", script])

    def manual_move(self, container: str, src: str, dst: str) -> str:
        return f"docker exec {container} mv {src} {dst}"


def _ready(obj: Any) -> bool:
    for cond in getattr(obj.status, "conditions", None) or []:
        if cond.type == "Ready":
            return bool(cond.status == "True")
    return False


def _is_control_plane(node: Any) -> bool:
    labels = getattr(node.metadata, "labels", None) or {}
    return any(label in labels for label in CONTROL_PLANE_LABELS)


@dataclass(frozen=True)
class _Target:
    node: str
    cluster: str
    component: str

    @property
    def manifest(self) -> str:
        return f"{MANIFEST_DIR}/{self.component}.yaml"

    @property
    def mirror_pod(self) -> str:
        return f"{self.component}-{self.node}"


class ControlPlaneEngine:
    """Stops one kind control-plane component and restores it out of band."""

    name = "kubernetes"

    def __init__(
        self,
        core_v1: Any,
        *,
        shell: NodeShell,
        tool_config: ToolConfig,
        context: str | None,
        runner: RunnerIdentity,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        run_id: str | None = None,
    ) -> None:
        self._api = core_v1
        self._shell = shell
        self._config = tool_config
        self._context = context
        self._runner = runner
        self._timeout = request_timeout
        self._sleep = sleep
        self._clock = clock
        self._run_id = run_id or uuid.uuid4().hex[:12]
        self._pods = KubernetesEngine(
            core_v1, request_timeout=request_timeout, sleep=sleep, clock=clock
        )
        #: Set once the manifest may have moved, so restore knows what to undo.
        self._parked: _Target | None = None
        self._recorder: UndoRecorder | None = None

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        """Record undo steps in the ledger, and name the parked manifest after the run."""
        self._recorder = recorder
        if recorder is not None and self._parked is None:
            self._run_id = run_id

    @classmethod
    def from_kubeconfig(
        cls, context: str | None, *, tool_config: ToolConfig, shell: NodeShell | None = None
    ) -> ControlPlaneEngine:
        from kubernetes import client, config

        try:
            config.load_kube_config(context=context)  # type: ignore[no-untyped-call]
        except Exception as exc:
            raise EngineError(f"cannot load kubeconfig (context={context!r}): {exc}") from exc
        api = client.CoreV1Api()
        return cls(
            api,
            shell=shell or DockerNodeShell(),
            tool_config=tool_config,
            context=context,
            runner=detect_runner(api),
        )

    def _parked_path(self, component: str) -> str:
        return f"{PARKED_DIR}/{component}.{self._run_id}.yaml"

    # --- observation --------------------------------------------------------------

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        return self._pods.snapshot(experiment)

    def _component_state(self, target: _Target) -> str:
        """``ready``, ``not-ready`` or ``absent``. Raises EngineError if the API fails."""
        try:
            pod = self._api.read_namespaced_pod(
                target.mirror_pod, "kube-system", _request_timeout=self._timeout
            )
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return "absent"
            raise EngineError(
                f"reading kube-system/{target.mirror_pod} failed: {_describe(exc)}"
            ) from exc
        return "ready" if _ready(pod) else "not-ready"

    # --- guard rails ----------------------------------------------------------------

    def _check(self, experiment: Experiment) -> _Target:
        fault = experiment.fault
        if not isinstance(fault, ControlPlaneStopFault):
            raise EngineError(f"the control-plane engine cannot run fault {fault.type!r}")
        try:
            check_control_plane_allowed(experiment, self._config)
        except ControlPlaneNotAllowedError as exc:
            raise ControlPlaneGuardError(str(exc)) from exc
        if self._runner.in_cluster:
            raise ControlPlaneGuardError(
                "control-plane faults must run from outside the cluster, on the host that runs "
                "kind, so the restore does not depend on the cluster"
            )
        try:
            nodes = self._api.list_node(_request_timeout=self._timeout).items
        except Exception as exc:
            raise EngineError(f"listing nodes failed: {_describe(exc)}") from exc
        control_planes = [n for n in nodes if _is_control_plane(n)]
        if not control_planes:
            raise ControlPlaneGuardError(
                "no control-plane node is visible, which is what a managed control plane "
                "(EKS, GKE, AKS and similar) looks like; managed control planes are refused"
            )
        clusters: set[str] = set()
        for node in nodes:
            name = node.metadata.name
            provider_id = getattr(node.spec, "provider_id", None) or ""
            if not provider_id.startswith("kind://"):
                raise ControlPlaneGuardError(
                    f"only kind clusters are supported; node {name!r} has providerID "
                    f"{provider_id or '(none)'!r}, not kind://"
                )
            parts = provider_id[len("kind://") :].split("/")
            if len(parts) != 3 or parts[2] != name:
                raise ControlPlaneGuardError(
                    f"node {name!r} has an unexpected kind providerID {provider_id!r}"
                )
            if parts[0] != "docker":
                raise ControlPlaneGuardError(
                    f"only kind's docker provider is supported; node {name!r} uses {parts[0]!r}"
                )
            clusters.add(parts[1])
        if len(clusters) != 1:
            raise ControlPlaneGuardError(
                f"nodes claim more than one kind cluster: {', '.join(sorted(clusters))}"
            )
        cluster = clusters.pop()

        if fault.node is not None:
            by_name = {n.metadata.name: n for n in nodes}
            chosen = by_name.get(fault.node)
            if chosen is None:
                raise ControlPlaneGuardError(f"node {fault.node!r} not found")
            if not _is_control_plane(chosen):
                raise ControlPlaneGuardError(f"node {fault.node!r} is not a control-plane node")
        elif len(control_planes) > 1:
            raise ControlPlaneGuardError(
                "the cluster has several control-plane nodes; name one in fault.node"
            )
        else:
            chosen = control_planes[0]
        target = _Target(node=chosen.metadata.name, cluster=cluster, component=fault.component)

        try:
            labels = self._shell.labels(target.node)
        except EngineError as exc:
            raise ControlPlaneGuardError(
                f"cannot inspect docker container {target.node!r} on this host: {exc}"
            ) from exc
        if (
            labels.get(KIND_CLUSTER_LABEL) != cluster
            or labels.get(KIND_ROLE_LABEL) != "control-plane"
        ):
            raise ControlPlaneGuardError(
                f"docker container {target.node!r} is not the kind control plane of cluster "
                f"{cluster!r} (labels {KIND_CLUSTER_LABEL}={labels.get(KIND_CLUSTER_LABEL)!r}, "
                f"{KIND_ROLE_LABEL}={labels.get(KIND_ROLE_LABEL)!r})"
            )
        state = self._component_state(target)
        if state != "ready":
            raise ControlPlaneGuardError(
                f"{target.component} on {target.node} is {state}, not Ready; nothing to stop"
            )
        leftovers = self._shell.list_dir(target.node, PARKED_DIR)
        if leftovers:
            raise ControlPlaneGuardError(
                f"an earlier run left parked manifests in {PARKED_DIR} on {target.node}: "
                f"{', '.join(leftovers)}; move them back to {MANIFEST_DIR} before running again"
            )
        if not self._shell.exists(target.node, target.manifest):
            raise ControlPlaneGuardError(f"{target.manifest} not found on {target.node}")
        return target

    # --- injection ------------------------------------------------------------------

    def planned_restore(self, experiment: Experiment) -> list[str]:
        """The manual undo, known before anything changes, for the pre-injection report."""
        fault = experiment.fault
        if not isinstance(fault, ControlPlaneStopFault):
            return []
        node = fault.node or self._single_control_plane() or "<control-plane node>"
        manifest = f"{MANIFEST_DIR}/{fault.component}.yaml"
        return [self._shell.manual_move(node, self._parked_path(fault.component), manifest)]

    def _single_control_plane(self) -> str | None:
        try:
            nodes = self._api.list_node(_request_timeout=self._timeout).items
        except Exception:
            return None
        names = [n.metadata.name for n in nodes if _is_control_plane(n)]
        return names[0] if len(names) == 1 else None

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        target = self._check(experiment)
        parked = self._parked_path(target.component)
        backstop = (
            experiment.duration_seconds
            + experiment.restore.timeout_seconds
            + BACKSTOP_MARGIN_SECONDS
        )
        details: dict[str, Any] = {
            "component": target.component,
            "node": target.node,
            "cluster": target.cluster,
            "parkedManifest": parked,
            "backstopSeconds": backstop,
        }
        started = datetime.now(timezone.utc)
        if not dry_run:
            try:
                self._shell.start_backstop(target.node, backstop, parked, target.manifest)
            except EngineError as exc:
                raise EngineError(f"could not start the restore backstop: {exc}") from exc
            record_undo(
                self._recorder,
                UndoAction(
                    kind="restore-manifest",
                    label=f"move {target.component}'s manifest back on {target.node}",
                    manual=self._shell.manual_move(target.node, parked, target.manifest),
                    params={
                        "container": target.node,
                        "parked": parked,
                        "manifest": target.manifest,
                    },
                ),
            )
            self._parked = target
            try:
                moved = self._shell.move_if_present(target.node, target.manifest, parked)
            except EngineError as exc:
                raise EngineError(f"stopping {target.component} failed: {exc}") from exc
            if not moved:
                raise EngineError(f"{target.manifest} vanished before Tremor could move it")
            details["stoppedAfterSeconds"] = self._wait_stopped(target)
        return Injection(
            engine=self.name,
            fault_type=experiment.fault.type,
            targets=[f"{target.node}/{target.component}"],
            started_at=started,
            dry_run=dry_run,
            details=details,
        )

    def _wait_stopped(self, target: _Target) -> float:
        start = self._clock()
        deadline = start + STOP_TIMEOUT_SECONDS
        while True:
            try:
                if self._component_state(target) == "absent":
                    return round(self._clock() - start, 1)
            except EngineError:
                pass
            if self._clock() >= deadline:
                raise EngineError(
                    f"{target.component} on {target.node} still running "
                    f"{STOP_TIMEOUT_SECONDS}s after its manifest was moved"
                )
            self._sleep(POLL_SECONDS)

    # --- halt and restore -----------------------------------------------------------

    def halt(self, injection: Injection) -> str:
        if self._parked is None:
            return "nothing to halt"
        return (
            f"{self._parked.component} is started again during restore, "
            "by moving its manifest back with docker exec"
        )

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        timeout = experiment.restore.timeout_seconds
        start = self._clock()
        deadline = start + timeout
        target = self._parked
        if target is None:
            return RestoreResult(ok=True, detail="nothing was stopped", waited_seconds=0.0)
        parked = self._parked_path(target.component)
        manual = self._shell.manual_move(target.node, parked, target.manifest)
        last_error = ""
        while True:
            try:
                self._shell.move_if_present(target.node, parked, target.manifest)
                if self._shell.exists(target.node, target.manifest):
                    last_error = ""
                    break
                last_error = f"{target.manifest} is not back on {target.node}"
            except EngineError as exc:
                last_error = str(exc)
            if self._clock() >= deadline:
                waited = self._clock() - start
                return RestoreResult(
                    ok=False,
                    detail=(
                        f"could not move {target.component}'s manifest back after {waited:.1f}s "
                        f"(timeout {timeout}s): {last_error}"
                    ),
                    waited_seconds=waited,
                    manual_actions=[manual],
                )
            self._sleep(min(POLL_SECONDS, max(deadline - self._clock(), 0)))
        self._parked = None
        return self._wait_recovered(experiment, before, target, start, deadline, timeout)

    def _wait_recovered(
        self,
        experiment: Experiment,
        before: TargetSnapshot | None,
        target: _Target,
        start: float,
        deadline: float,
        timeout: int,
    ) -> RestoreResult:
        want = max(len(before.ready), 1) if before is not None else 1
        state = "unknown"
        ready = 0
        last_error = ""
        while True:
            try:
                state = self._component_state(target)
                ready = len(self._pods.snapshot(experiment).ready)
                last_error = ""
            except EngineError as exc:
                last_error = str(exc)
            waited = self._clock() - start
            if not last_error and state == "ready" and ready >= want:
                return RestoreResult(
                    ok=True,
                    detail=(
                        f"{target.component} Ready again; {ready}/{want} pods ready "
                        f"after {waited:.1f}s"
                    ),
                    waited_seconds=waited,
                )
            if self._clock() >= deadline:
                detail = (
                    f"{target.component} is {state}; {ready}/{want} pods ready after "
                    f"{waited:.1f}s (timeout {timeout}s)"
                )
                if last_error:
                    detail += f"; last error: {last_error}"
                return RestoreResult(
                    ok=False,
                    detail=detail,
                    waited_seconds=waited,
                    manual_actions=[
                        f"check kube-system/{target.mirror_pod}: the manifest is back in "
                        f"{MANIFEST_DIR} on {target.node} but the component was not Ready"
                    ],
                )
            self._sleep(min(POLL_SECONDS, max(deadline - self._clock(), 0)))


def manifest_undoer(shell: NodeShell) -> Callable[[UndoAction], tuple[str, str]]:
    """Move a parked manifest back. Needs docker on the host that runs kind."""

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        container, parked, manifest = p["container"], p["parked"], p["manifest"]
        if shell.move_if_present(container, parked, manifest):
            return "undone", f"moved {parked} back to {manifest} on {container}"
        if shell.exists(container, manifest):
            return "already-undone", f"{manifest} is in place on {container}"
        raise EngineError(
            f"neither {parked} nor {manifest} exists on {container}; restore the manifest by hand"
        )

    return undo
