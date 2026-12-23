"""Node faults: cordon, drain, cloud VM stop and chaosd host stress.

The guard rails are the point of this module. Before any node fault, and on a dry
run, :class:`NodeEngine` checks every named node and refuses the run if:

- a node does not exist, or more nodes are named than ``nodeFaults.maxNodes`` in
  Tremor's tool config (default 1, ceiling 3);
- a node is a control-plane node;
- a node is where the runner is running. In a pod, the runner's node comes from
  ``TREMOR_NODE_NAME`` (set it from the downward API) or the runner's own pod, and
  the run is refused if neither works. Outside the cluster, a node whose name or
  addresses match this host's names or addresses is refused (best effort);
- a node is not Ready and schedulable before the fault;
- no other Ready, schedulable, untainted node would be left (the last ready node).

Every change is undone in :meth:`NodeEngine.restore`. The undo is recorded before
the change is made, so a change whose response was lost is still undone. Restore
retries each undo until ``restore.timeoutSeconds``. Anything it could not undo is
returned as a manual action that the report prints.

Cordon and drain use the Kubernetes API only. VM stop goes through a
:class:`~tremor.engines.cloud.VmAdapter`; host stress and runtime outages through
chaosd. A runtime outage also needs the node labelled ``<API group>/chaos=allowed``,
because it makes no Kubernetes write that an admission policy could refuse.
"""

from __future__ import annotations

import os
import socket
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tremor.apigroup import api_group
from tremor.engines import runtime
from tremor.engines.base import (
    EngineError,
    Injection,
    RestoreResult,
    StopCheck,
    TargetSnapshot,
    UndoAction,
    UndoRecorder,
    describe_error,
    record_undo,
)
from tremor.engines.chaosd import (
    ChaosdAttackFailedError,
    ChaosdClient,
    ChaosdNotFoundError,
)
from tremor.engines.cloud import VmAdapter, VmRef
from tremor.engines.kubernetes import DEFAULT_REQUEST_TIMEOUT, KubernetesEngine
from tremor.schema import (
    Experiment,
    HostStressFault,
    NodeCordonFault,
    NodeDrainFault,
    NodeStopFault,
    RuntimeOutageFault,
)
from tremor.toolconfig import ToolConfig

#: Set on nodes Tremor cordons, so a run killed with SIGKILL leaves a trace.
CORDON_ANNOTATION = "tremor/cordoned-by"
#: Set with it: the run that cordoned the node, so ``tremor recover`` only uncordons
#: nodes this run cordoned.
RUN_ID_ANNOTATION = "tremor/run-id"
NODE_NAME_ENV = "TREMOR_NODE_NAME"
CONTROL_PLANE_LABELS = (
    "node-role.kubernetes.io/control-plane",
    "node-role.kubernetes.io/master",
)
_SA_NAMESPACE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
#: Seconds between undo attempts and readiness checks while restoring.
RESTORE_POLL_SECONDS = 2.0
#: Seconds between eviction attempts that a PodDisruptionBudget refused.
EVICTION_RETRY_SECONDS = 5.0


class NodeGuardError(EngineError):
    """A guard rail refused the node fault. Nothing was changed."""


@dataclass(frozen=True)
class RunnerIdentity:
    """Where the Tremor process runs, so it never targets its own node."""

    in_cluster: bool
    node_name: str | None
    local_names: frozenset[str]


def _read_sa_namespace() -> str:
    return _SA_NAMESPACE.read_text(encoding="utf-8").strip()


def _resolve(host: str) -> list[str]:
    try:
        name, aliases, addresses = socket.gethostbyname_ex(host)
    except OSError:
        return []
    return [name, *aliases, *addresses]


def detect_runner(
    core_v1: Any,
    *,
    env: Mapping[str, str] | None = None,
    hostname: Callable[[], str] = socket.gethostname,
    namespace_reader: Callable[[], str] = _read_sa_namespace,
    resolve: Callable[[str], list[str]] = _resolve,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> RunnerIdentity:
    env = os.environ if env is None else env
    in_cluster = bool(env.get("KUBERNETES_SERVICE_HOST"))
    node = env.get(NODE_NAME_ENV) or None
    if in_cluster and node is None and env.get("HOSTNAME"):
        try:
            pod = core_v1.read_namespaced_pod(
                env["HOSTNAME"], namespace_reader(), _request_timeout=request_timeout
            )
            node = getattr(pod.spec, "node_name", None) or None
        except Exception:
            node = None
    names: set[str] = set()
    try:
        host = hostname()
    except OSError:
        host = ""
    if host:
        names.update({host.lower(), host.split(".")[0].lower()})
        names.update(n.lower() for n in resolve(host))
    return RunnerIdentity(in_cluster=in_cluster, node_name=node, local_names=frozenset(names))


def _ready(node: Any) -> bool:
    for cond in getattr(node.status, "conditions", None) or []:
        if cond.type == "Ready":
            return bool(cond.status == "True")
    return False


def _labels(obj: Any) -> dict[str, str]:
    return dict(getattr(obj.metadata, "labels", None) or {})


def _is_control_plane(node: Any) -> bool:
    return any(label in _labels(node) for label in CONTROL_PLANE_LABELS)


def _schedulable(node: Any) -> bool:
    if getattr(node.spec, "unschedulable", False):
        return False
    taints = getattr(node.spec, "taints", None) or []
    return not any(t.effect in {"NoSchedule", "NoExecute"} for t in taints)


def _addresses(node: Any) -> dict[str, str]:
    return {a.type: a.address for a in getattr(node.status, "addresses", None) or []}


def _key(pod: Any) -> str:
    return f"{pod.metadata.namespace}/{pod.metadata.name}"


@dataclass
class _Undo:
    label: str
    run: Callable[[], None]
    manual: str
    last_error: str = ""


@dataclass
class _DrainPlan:
    evict: list[Any] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    #: Pod key -> the node it was on when the drain was planned.
    origin: dict[str, str] = field(default_factory=dict)


class NodeEngine:
    """Runs node faults and restores them. Pod observation reuses the native engine."""

    name = "kubernetes"

    def __init__(
        self,
        core_v1: Any,
        *,
        tool_config: ToolConfig,
        context: str | None,
        runner: RunnerIdentity,
        vm_adapter: VmAdapter | None = None,
        chaosd: ChaosdClient | None = None,
        apps_v1: Any = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = core_v1
        self._config = tool_config
        self._context = context
        self._runner = runner
        self._vm = vm_adapter
        self._chaosd = chaosd
        self._timeout = request_timeout
        self._sleep = sleep
        self._clock = clock
        self._pods = KubernetesEngine(
            core_v1, apps_v1=apps_v1, request_timeout=request_timeout, sleep=sleep, clock=clock
        )
        self._undo: list[_Undo] = []
        self._cordoned: set[str] = set()
        #: Nodes Tremor changed, or tried to change. Restore checks only these.
        self._touched: set[str] = set()
        self._recorder: UndoRecorder | None = None
        self._run_id: str | None = None
        self._stop_check: StopCheck | None = None

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self._recorder = recorder
        self._run_id = run_id

    def set_stop_check(self, check: StopCheck | None) -> None:
        self._stop_check = check

    def _check_stop(self) -> None:
        if self._stop_check is not None:
            self._stop_check()

    @classmethod
    def from_kubeconfig(
        cls,
        context: str | None,
        *,
        tool_config: ToolConfig,
        vm_adapter: VmAdapter | None = None,
        chaosd: ChaosdClient | None = None,
    ) -> NodeEngine:
        from kubernetes import client

        from tremor.kube import load_config

        load_config(context)
        api = client.CoreV1Api()
        return cls(
            api,
            apps_v1=client.AppsV1Api(),
            tool_config=tool_config,
            context=context,
            runner=detect_runner(api),
            vm_adapter=vm_adapter,
            chaosd=chaosd,
        )

    # --- observation --------------------------------------------------------------

    def _nodes(self) -> dict[str, Any]:
        try:
            resp = self._api.list_node(_request_timeout=self._timeout)
        except Exception as exc:
            raise EngineError(f"listing nodes failed: {describe_error(exc)}") from exc
        return {n.metadata.name: n for n in resp.items}

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        pods = self._pods.snapshot(experiment)
        names = list(experiment.nodes.names) if experiment.nodes else []
        nodes = self._nodes()
        present = [n for n in names if n in nodes]
        return pods.model_copy(
            update={
                "nodes": present,
                "ready_nodes": [n for n in present if _ready(nodes[n])],
                "cordoned_nodes": [n for n in present if nodes[n].spec.unschedulable],
            }
        )

    # --- guard rails ----------------------------------------------------------------

    def _check_targets(self, experiment: Experiment) -> dict[str, Any]:
        if experiment.nodes is None:
            raise NodeGuardError("a node fault needs nodes.names")
        names = list(experiment.nodes.names)
        cap = self._config.node_faults.max_nodes
        if len(names) > cap:
            raise NodeGuardError(
                f"{len(names)} nodes named, but the tool config allows nodeFaults.maxNodes={cap}"
            )
        runner = self._runner
        if runner.in_cluster and runner.node_name is None:
            raise NodeGuardError(
                "Tremor is running in a pod but cannot tell which node it is on; set "
                f"{NODE_NAME_ENV} from the downward API (spec.nodeName)"
            )
        nodes = self._nodes()
        targets: dict[str, Any] = {}
        for name in names:
            node = nodes.get(name)
            if node is None:
                raise NodeGuardError(f"node {name!r} not found")
            if _is_control_plane(node):
                raise NodeGuardError(
                    f"node {name!r} is a control-plane node; node faults do not target them"
                )
            own = {name.lower(), *(a.lower() for a in _addresses(node).values())}
            if name == runner.node_name or own & runner.local_names:
                raise NodeGuardError(f"node {name!r} is where the Tremor runner is running")
            if not (_ready(node) and not node.spec.unschedulable):
                raise NodeGuardError(
                    f"node {name!r} must be Ready and schedulable before the fault"
                )
            targets[name] = node
        spare = [
            n
            for n, node in nodes.items()
            if n not in targets and _ready(node) and _schedulable(node)
        ]
        if not spare:
            raise NodeGuardError(
                "refusing to take the last ready, schedulable node: no other node could run pods"
            )
        return targets

    # --- injection ------------------------------------------------------------------

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        fault = experiment.fault
        targets = self._check_targets(experiment)
        started = datetime.now(timezone.utc)
        details: dict[str, Any]
        attacks: dict[str, str]
        if isinstance(fault, NodeCordonFault):
            details = {}
            if not dry_run:
                for name in targets:
                    self._check_stop()
                    self._cordon(name, experiment)
        elif isinstance(fault, NodeDrainFault):
            plan = self._plan_drain(list(targets), fault)
            details = {
                "evictions": [_key(p) for p in plan.evict],
                "skipped": plan.skipped,
                "gracePeriodSeconds": fault.grace_period_seconds,
            }
            if not dry_run:
                for name in targets:
                    self._cordon(name, experiment)
                self._evict(plan, fault)
        elif isinstance(fault, NodeStopFault):
            refs = self._plan_stop(targets, fault)
            details = {
                "provider": fault.provider,
                "instances": {n: r.instance_id for n, r in refs.items()},
            }
            if not dry_run:
                for name, ref in refs.items():
                    self._check_stop()
                    self._stop(name, ref)
        elif isinstance(fault, RuntimeOutageFault):
            hosts, client = self._plan_runtime(targets, fault)
            attacks = {}
            restart_after = experiment.duration_seconds + runtime.RESTART_MARGIN_SECONDS
            details = {
                "runtime": fault.runtime,
                "mode": fault.mode,
                "restartAfterSeconds": restart_after,
                "attacks": attacks,
            }
            if not dry_run:
                for name, host in hosts.items():
                    self._check_stop()
                    attacks[name] = self._take_down(client, name, host, fault, restart_after)
        elif isinstance(fault, HostStressFault):
            hosts, client = self._plan_stress(targets)
            attacks = {}
            details = {"stressor": fault.stressor, "attacks": attacks}
            if not dry_run:
                for name, host in hosts.items():
                    self._check_stop()
                    attacks[name] = self._stress(client, name, host, fault)
        else:
            raise EngineError(f"the node engine cannot run fault {fault.type!r}")
        return Injection(
            engine=self.name,
            fault_type=fault.type,
            targets=list(targets),
            started_at=started,
            dry_run=dry_run,
            details=details,
        )

    def _cordon(self, name: str, experiment: Experiment) -> None:
        if name not in self._cordoned:
            record_undo(
                self._recorder,
                UndoAction(
                    kind="uncordon",
                    label=f"uncordon {name}",
                    manual=self._manual_uncordon(name),
                    params={"node": name, "runId": self._run_id or ""},
                ),
            )
        self._touched.add(name)
        if name not in self._cordoned:
            self._cordoned.add(name)
            self._undo.append(
                _Undo(
                    label=f"uncordon {name}",
                    run=lambda: self._patch_cordon(name, None),
                    manual=self._manual_uncordon(name),
                )
            )
        stamp = f"{experiment.metadata.name}@{datetime.now(timezone.utc).isoformat()}"
        try:
            self._patch_cordon(name, stamp)
        except Exception as exc:
            raise EngineError(f"cordoning node {name!r} failed: {describe_error(exc)}") from exc

    def _manual_uncordon(self, name: str) -> str:
        return f"kubectl --context {self._context or '<context>'} uncordon {name}"

    def _patch_cordon(self, name: str, stamp: str | None) -> None:
        run_id = self._run_id if stamp is not None else None
        body = {
            "spec": {"unschedulable": stamp is not None},
            "metadata": {"annotations": {CORDON_ANNOTATION: stamp, RUN_ID_ANNOTATION: run_id}},
        }
        self._api.patch_node(name, body, _request_timeout=self._timeout)

    def _plan_drain(self, names: list[str], fault: NodeDrainFault) -> _DrainPlan:
        protected = self._config.all_protected_namespaces()
        plan = _DrainPlan()
        bare: list[str] = []
        local: list[str] = []
        for name in names:
            try:
                resp = self._api.list_pod_for_all_namespaces(
                    field_selector=f"spec.nodeName={name}", _request_timeout=self._timeout
                )
            except Exception as exc:
                raise EngineError(
                    f"listing pods on node {name!r} failed: {describe_error(exc)}"
                ) from exc
            for pod in sorted(resp.items, key=_key):
                owners = getattr(pod.metadata, "owner_references", None) or []
                controller = next((o for o in owners if getattr(o, "controller", False)), None)
                annotations = getattr(pod.metadata, "annotations", None) or {}
                if (
                    pod.status.phase in {"Succeeded", "Failed"}
                    or "kubernetes.io/config.mirror" in annotations
                    or (controller is not None and controller.kind == "DaemonSet")
                    or pod.metadata.namespace in protected
                ):
                    plan.skipped.append(_key(pod))
                elif controller is None:
                    bare.append(_key(pod))
                elif not fault.delete_empty_dir_data and any(
                    getattr(v, "empty_dir", None) is not None
                    for v in getattr(pod.spec, "volumes", None) or []
                ):
                    local.append(_key(pod))
                else:
                    plan.evict.append(pod)
                    plan.origin[_key(pod)] = name
        if bare:
            raise NodeGuardError(
                f"pods with no controller would be lost and are never evicted: {', '.join(bare)}"
            )
        if local:
            raise NodeGuardError(
                f"pods with emptyDir data would lose it: {', '.join(local)}; "
                "set deleteEmptyDirData: true to allow it"
            )
        if len(plan.evict) > fault.max_evictions:
            raise NodeGuardError(
                f"draining would evict {len(plan.evict)} pods, more than maxEvictions="
                f"{fault.max_evictions}"
            )
        # A dry-run eviction passes through RBAC and admission, so a namespace that a
        # policy protects is found before any node is cordoned. A 429 is a budget that
        # may free up, which the drain itself waits for.
        for pod in plan.evict:
            self._request_eviction(pod, fault, dry_run=True)
        return plan

    def _request_eviction(
        self, pod: Any, fault: NodeDrainFault, *, dry_run: bool = False
    ) -> int | None:
        """Ask for an eviction. Returns None if accepted, else 404 or 429; raises on others."""
        body: dict[str, Any] = {
            "apiVersion": "policy/v1",
            "kind": "Eviction",
            "metadata": {"name": pod.metadata.name, "namespace": pod.metadata.namespace},
        }
        if fault.grace_period_seconds is not None:
            body["deleteOptions"] = {"gracePeriodSeconds": fault.grace_period_seconds}
        extra = {"dry_run": "All"} if dry_run else {}
        try:
            self._api.create_namespaced_pod_eviction(
                pod.metadata.name,
                pod.metadata.namespace,
                body,
                _request_timeout=self._timeout,
                **extra,
            )
        except Exception as exc:
            status = getattr(exc, "status", None)
            if status in (404, 429):
                return int(status)
            if status == 403 and dry_run:
                raise NodeGuardError(
                    f"evicting {_key(pod)} is not allowed, so nothing was changed: "
                    f"{describe_error(exc)}"
                ) from exc
            raise EngineError(f"evicting {_key(pod)} failed: {describe_error(exc)}") from exc
        return None

    def _evict(self, plan: _DrainPlan, fault: NodeDrainFault) -> None:
        deadline = self._clock() + fault.eviction_timeout_seconds
        pending = list(plan.evict)
        while pending:
            blocked: list[Any] = []
            for pod in pending:
                self._check_stop()
                if self._request_eviction(pod, fault) == 429:
                    blocked.append(pod)
            pending = blocked
            if not pending:
                break
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise EngineError(
                    "drain incomplete: a PodDisruptionBudget still blocks evicting "
                    f"{', '.join(_key(p) for p in pending)} after "
                    f"{fault.eviction_timeout_seconds}s"
                )
            self._sleep(min(EVICTION_RETRY_SECONDS, remaining))
        self._wait_evicted(plan, deadline, fault.eviction_timeout_seconds)

    def _wait_evicted(self, plan: _DrainPlan, deadline: float, timeout: int) -> None:
        wanted = set(plan.origin.items())
        while True:
            self._check_stop()
            left: list[str] = []
            for node in sorted({n for _, n in wanted}):
                try:
                    resp = self._api.list_pod_for_all_namespaces(
                        field_selector=f"spec.nodeName={node}", _request_timeout=self._timeout
                    )
                except Exception:
                    left.append(f"(cannot list pods on {node})")
                    continue
                on_node = {_key(p) for p in resp.items}
                left += sorted(k for k, n in wanted if n == node and k in on_node)
            if not left:
                return
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise EngineError(f"drain incomplete after {timeout}s: {', '.join(left)}")
            self._sleep(min(RESTORE_POLL_SECONDS, remaining))

    def _plan_stop(self, targets: dict[str, Any], fault: NodeStopFault) -> dict[str, VmRef]:
        vm = self._vm
        if vm is None or vm.provider != fault.provider:
            raise NodeGuardError(f"node-stop needs a VM adapter for provider {fault.provider!r}")
        refs: dict[str, VmRef] = {}
        for name, node in targets.items():
            provider_id = getattr(node.spec, "provider_id", None) or ""
            try:
                ref = vm.parse_provider_id(provider_id)
            except ValueError as exc:
                raise NodeGuardError(f"node {name!r}: providerID {exc}") from exc
            try:
                state = vm.describe(ref)
            except EngineError:
                raise
            except Exception as exc:
                raise EngineError(f"describing {ref.instance_id} failed: {exc}") from exc
            if state.auto_scaled:
                raise NodeGuardError(
                    f"instance {ref.instance_id} (node {name!r}) belongs to an Auto Scaling "
                    "group, EKS node group or Karpenter, which would replace it rather than "
                    "let Tremor start it again"
                )
            if state.state != "running":
                raise NodeGuardError(
                    f"instance {ref.instance_id} (node {name!r}) is {state.state}, not running"
                )
            refs[name] = ref
        return refs

    def _stop(self, name: str, ref: VmRef) -> None:
        vm = self._vm
        if vm is None:  # checked in _plan_stop
            raise EngineError("no VM adapter")
        record_undo(
            self._recorder,
            UndoAction(
                kind="start-vm",
                label=f"start {ref.instance_id} (node {name})",
                manual=vm.manual_start(ref),
                params={
                    "provider": ref.provider,
                    "instanceId": ref.instance_id,
                    "region": ref.region,
                    "node": name,
                },
            ),
        )
        self._touched.add(name)
        self._undo.append(
            _Undo(
                label=f"start {ref.instance_id} (node {name})",
                run=lambda: self._start(ref),
                manual=vm.manual_start(ref),
            )
        )
        try:
            vm.stop(ref)
        except Exception as exc:
            raise EngineError(f"stopping {ref.instance_id} failed: {exc}") from exc

    def _start(self, ref: VmRef) -> None:
        vm = self._vm
        if vm is None:
            raise EngineError("no VM adapter")
        state = vm.describe(ref).state
        if state in {"running", "pending"}:
            return
        if state != "stopped":
            raise EngineError(f"instance {ref.instance_id} is {state}; waiting to start it")
        vm.start(ref)

    def _plan_stress(self, targets: dict[str, Any]) -> tuple[dict[str, str], ChaosdClient]:
        return self._chaosd_hosts("host-stress", targets)

    def _chaosd_hosts(
        self, fault_type: str, targets: dict[str, Any]
    ) -> tuple[dict[str, str], ChaosdClient]:
        if self._config.chaosd is None:
            raise NodeGuardError(f"{fault_type} needs a chaosd section in Tremor's tool config")
        if self._chaosd is None:
            raise NodeGuardError(f"{fault_type} needs a chaosd client")
        hosts: dict[str, str] = {}
        for name, node in targets.items():
            address = _addresses(node).get("InternalIP")
            if not address:
                raise NodeGuardError(f"node {name!r} has no InternalIP to reach chaosd on")
            hosts[name] = address
        return hosts, self._chaosd

    def _stress(self, client: ChaosdClient, name: str, host: str, fault: HostStressFault) -> str:
        uid = str(uuid.uuid4())
        body: dict[str, Any] = {"uid": uid, "workers": fault.workers}
        if fault.stressor == "cpu":
            body.update(action="cpu", load=fault.load)
        else:
            body.update(action="mem", size=fault.size, time="0s")

        def recover() -> None:
            try:
                client.recover(host, uid)
            except ChaosdNotFoundError:
                return

        record_undo(
            self._recorder,
            UndoAction(
                kind="recover-chaosd",
                label=f"recover chaosd attack {uid} on node {name}",
                manual=client.manual_recover(host, uid),
                params={"host": host, "uid": uid, "node": name},
            ),
        )
        self._touched.add(name)
        self._undo.append(
            _Undo(
                label=f"recover chaosd attack {uid} on node {name}",
                run=recover,
                manual=client.manual_recover(host, uid),
            )
        )
        try:
            return client.create_stress(host, body)
        except Exception as exc:
            raise EngineError(f"chaosd stress on node {name!r} failed: {exc}") from exc

    def _plan_runtime(
        self, targets: dict[str, Any], fault: RuntimeOutageFault
    ) -> tuple[dict[str, str], ChaosdClient]:
        config = self._config.chaosd
        if config is not None and not (config.cert_file and config.key_file):
            raise NodeGuardError(
                "runtime-outage sends commands that chaosd runs as root, so it needs "
                "chaosd.certFile and chaosd.keyFile, with chaosd started with --CA"
            )
        label = f"{api_group()}/chaos"
        for name, node in targets.items():
            info = node.status.node_info
            if str(info.os_image).startswith("Talos"):
                raise NodeGuardError(
                    f"node {name!r} runs Talos, which has no systemd or shell and whose API "
                    "cannot stop the runtime"
                )
            found = str(info.container_runtime_version)
            if not found.startswith(f"{fault.runtime}://"):
                raise NodeGuardError(
                    f"node {name!r} runs {found!r}, not {fault.runtime} as the experiment says"
                )
            if _labels(node).get(label) != "allowed":
                raise NodeGuardError(
                    f"node {name!r} is not labelled {label}=allowed; label it to allow a "
                    "runtime outage there"
                )
        return self._chaosd_hosts("runtime-outage", targets)

    def _take_down(
        self,
        client: ChaosdClient,
        name: str,
        host: str,
        fault: RuntimeOutageFault,
        restart_after: int,
    ) -> str:
        uid = str(uuid.uuid4())
        body = {
            "uid": uid,
            "attackCmd": runtime.attack_command(fault.runtime, fault.mode, uid, restart_after),
            "recoverCmd": runtime.recover_command(fault.runtime, fault.mode, uid),
        }
        label = f"restart {fault.runtime} on node {name} (chaosd attack {uid})"
        manual = f"{client.manual_recover(host, uid)}  # or {runtime.manual_start(fault.runtime)}"

        def recover() -> None:
            try:
                client.recover(host, uid)
            except (ChaosdNotFoundError, ChaosdAttackFailedError):
                # Nothing for chaosd to undo. The node's timer covers a half-made change,
                # and restore still waits for the node to be Ready.
                return

        record_undo(
            self._recorder,
            UndoAction(
                kind="recover-chaosd",
                label=label,
                manual=manual,
                params={"host": host, "uid": uid, "node": name, "runtime": fault.runtime},
            ),
        )
        self._touched.add(name)
        self._undo.append(_Undo(label=label, run=recover, manual=manual))
        try:
            return client.create_command(host, body)
        except Exception as exc:
            raise EngineError(f"runtime outage on node {name!r} failed: {exc}") from exc

    # --- halt and restore -----------------------------------------------------------

    def halt(self, injection: Injection) -> str:
        if not self._undo:
            return "nothing to halt"
        return "node faults are undone during restore: " + "; ".join(u.label for u in self._undo)

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        timeout = experiment.restore.timeout_seconds
        start = self._clock()
        deadline = start + timeout
        pending = list(reversed(self._undo))
        while pending:
            failed: list[_Undo] = []
            for undo in pending:
                try:
                    undo.run()
                except Exception as exc:
                    undo.last_error = describe_error(exc)
                    failed.append(undo)
            pending = failed
            if not pending or self._clock() >= deadline:
                break
            self._sleep(min(RESTORE_POLL_SECONDS, max(deadline - self._clock(), 0)))
        self._undo = list(reversed(pending))
        if pending:
            waited = self._clock() - start
            undone = "; ".join(f"{u.label} ({u.last_error})" for u in pending)
            return RestoreResult(
                ok=False,
                detail=f"could not undo after {waited:.1f}s (timeout {timeout}s): {undone}",
                waited_seconds=waited,
                manual_actions=[u.manual for u in pending],
            )
        self._cordoned.clear()
        return self._wait_recovered(experiment, before, start, deadline, timeout)

    def _wait_recovered(
        self,
        experiment: Experiment,
        before: TargetSnapshot | None,
        start: float,
        deadline: float,
        timeout: int,
    ) -> RestoreResult:
        names = sorted(self._touched)
        want = max(len(before.ready), 1) if before is not None else 1
        ready = 0
        bad_nodes = names
        last_error = ""
        while True:
            try:
                nodes = self._nodes()
                bad_nodes = [
                    n
                    for n in names
                    if n not in nodes or not _ready(nodes[n]) or nodes[n].spec.unschedulable
                ]
                ready = len(self._pods.snapshot(experiment).ready)
                last_error = ""
            except EngineError as exc:
                last_error = str(exc)
            waited = self._clock() - start
            if not last_error and not bad_nodes and ready >= want:
                return RestoreResult(
                    ok=True,
                    detail=f"nodes back; {ready}/{want} pods ready after {waited:.1f}s",
                    waited_seconds=waited,
                )
            if self._clock() >= deadline:
                detail = f"{ready}/{want} pods ready after {waited:.1f}s (timeout {timeout}s)"
                if bad_nodes:
                    detail += f"; not Ready and schedulable: {', '.join(bad_nodes)}"
                if last_error:
                    detail += f"; last error: {last_error}"
                return RestoreResult(
                    ok=False,
                    detail=detail,
                    waited_seconds=waited,
                    manual_actions=[
                        f"check node {n}: it was not Ready and schedulable after restore"
                        for n in bad_nodes
                    ],
                )
            self._sleep(min(RESTORE_POLL_SECONDS, max(deadline - self._clock(), 0)))


# --- undo from the fault ledger, without the run ------------------------------------

Undo = Callable[[UndoAction], tuple[str, str]]


def uncordon_undoer(core_v1: Any, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT) -> Undo:
    """Uncordon a node, but only if this run's marker is still on it."""

    def undo(action: UndoAction) -> tuple[str, str]:
        name = action.params["node"]
        run_id = action.params.get("runId", "")
        try:
            node = core_v1.read_node(name, _request_timeout=request_timeout)
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return "left-alone", f"node {name} not found; nothing to uncordon"
            raise EngineError(f"reading node {name} failed: {describe_error(exc)}") from exc
        annotations = getattr(node.metadata, "annotations", None) or {}
        marker = annotations.get(RUN_ID_ANNOTATION)
        if run_id and marker == run_id:
            body = {
                "spec": {"unschedulable": False},
                "metadata": {"annotations": {CORDON_ANNOTATION: None, RUN_ID_ANNOTATION: None}},
            }
            try:
                core_v1.patch_node(name, body, _request_timeout=request_timeout)
            except Exception as exc:
                raise EngineError(f"uncordoning {name} failed: {describe_error(exc)}") from exc
            return "undone", f"uncordoned {name}"
        if not getattr(node.spec, "unschedulable", False):
            return "already-undone", f"node {name} is schedulable"
        return (
            "left-alone",
            f"node {name} is cordoned, but not by this run (marker {marker!r}); left as it is",
        )

    return undo


def vm_undoer(adapter_for: Callable[[str], VmAdapter]) -> Undo:
    """Start a stopped VM. A running or starting VM is left as it is."""

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        vm = adapter_for(p["provider"])
        ref = VmRef(provider=p["provider"], instance_id=p["instanceId"], region=p["region"])
        state = vm.describe(ref).state
        if state in {"running", "pending"}:
            return "already-undone", f"instance {ref.instance_id} is {state}"
        if state != "stopped":
            raise EngineError(
                f"instance {ref.instance_id} is {state}; it can be started once it is stopped"
            )
        vm.start(ref)
        return "undone", f"started instance {ref.instance_id}"

    return undo


def chaosd_undoer(client: ChaosdClient) -> Undo:
    """Recover a chaosd attack. An attack chaosd no longer knows is already gone."""

    def undo(action: UndoAction) -> tuple[str, str]:
        host, uid = action.params["host"], action.params["uid"]
        try:
            client.recover(host, uid)
        except ChaosdNotFoundError:
            return "already-undone", f"chaosd on {host} has no attack {uid}"
        except ChaosdAttackFailedError:
            if "runtime" not in action.params:
                raise
            return "already-undone", f"the attack {uid} failed on {host}; its timer covers it"
        return "undone", f"recovered chaosd attack {uid} on {host}"

    return undo
