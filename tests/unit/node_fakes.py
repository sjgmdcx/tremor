"""Test doubles for node faults: a node-aware CoreV1Api, a VM adapter and chaosd."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from tremor.engines.cloud import VmRef, VmState

from .fakes import make_pod


class ApiStatusError(Exception):
    """Shaped like kubernetes.client.ApiException: carries an HTTP status."""

    def __init__(self, status: int, reason: str = "") -> None:
        super().__init__(f"({status}) {reason}")
        self.status = status
        self.reason = reason


def make_node(
    name: str,
    *,
    ready: bool = True,
    unschedulable: bool = False,
    control_plane: bool = False,
    taints: list[tuple[str, str]] | None = None,
    internal_ip: str = "",
    provider_id: str = "",
    runtime_version: str = "containerd://2.1.0",
    os_image: str = "Ubuntu 24.04 LTS",
    labels: dict[str, str] | None = None,
) -> SimpleNamespace:
    labels = {"kubernetes.io/hostname": name, **(labels or {})}
    if control_plane:
        labels["node-role.kubernetes.io/control-plane"] = ""
    addresses = [SimpleNamespace(type="Hostname", address=name)]
    if internal_ip:
        addresses.append(SimpleNamespace(type="InternalIP", address=internal_ip))
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels=labels, annotations={}),
        spec=SimpleNamespace(
            unschedulable=unschedulable,
            taints=[SimpleNamespace(key=k, effect=e) for k, e in (taints or [])],
            provider_id=provider_id or None,
        ),
        status=SimpleNamespace(
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")],
            addresses=addresses,
            node_info=SimpleNamespace(container_runtime_version=runtime_version, os_image=os_image),
        ),
    )


def make_node_pod(
    name: str,
    node: str,
    *,
    namespace: str = "tremor-demo",
    owner_kind: str | None = "ReplicaSet",
    mirror: bool = False,
    empty_dir: bool = False,
    phase: str = "Running",
    labels: dict[str, str] | None = None,
) -> SimpleNamespace:
    pod = make_pod(name, phase=phase, labels=labels or {"app": "demo"})
    pod.metadata.namespace = namespace
    pod.metadata.owner_references = (
        [SimpleNamespace(kind=owner_kind, name=f"{name}-owner", controller=True)]
        if owner_kind
        else []
    )
    pod.metadata.annotations = {"kubernetes.io/config.mirror": "x"} if mirror else {}
    pod.spec = SimpleNamespace(
        node_name=node,
        volumes=[SimpleNamespace(name="scratch", empty_dir=SimpleNamespace())] if empty_dir else [],
    )
    return pod


@dataclass
class FakeNodeCoreApi:
    nodes: list[SimpleNamespace]
    pods: list[SimpleNamespace] = field(default_factory=list)
    patches: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    evictions: list[tuple[str, str]] = field(default_factory=list)
    dry_run_evictions: list[tuple[str, str]] = field(default_factory=list)
    #: Namespaces where an admission policy refuses evictions.
    admission_denies: set[str] = field(default_factory=set)
    #: Number of patch calls that fail before patches succeed. -1 fails forever.
    patch_failures: int = 0
    #: Pod name -> number of 429 responses before the eviction is accepted. -1 forever.
    pdb_blocks: dict[str, int] = field(default_factory=dict)
    #: Pod -> where to move it when evicted (None deletes it).
    reschedule_to: str | None = "worker-2"
    #: Pod as returned by read_namespaced_pod, for in-cluster runner detection.
    own_pod: SimpleNamespace | None = None

    # nodes

    def list_node(self, **kw: Any) -> Any:
        return SimpleNamespace(items=list(self.nodes))

    def patch_node(self, name: str, body: dict[str, Any], **kw: Any) -> Any:
        if self.patch_failures != 0:
            if self.patch_failures > 0:
                self.patch_failures -= 1
            raise ApiStatusError(503, "apiserver unavailable")
        self.patches.append((name, body))
        node = self._node(name)
        spec = body.get("spec", {})
        if "unschedulable" in spec:
            node.spec.unschedulable = spec["unschedulable"]
        for key, value in body.get("metadata", {}).get("annotations", {}).items():
            if value is None:
                node.metadata.annotations.pop(key, None)
            else:
                node.metadata.annotations[key] = value
        return node

    def read_node(self, name: str, **kw: Any) -> Any:
        return self._node(name)

    def _node(self, name: str) -> SimpleNamespace:
        for node in self.nodes:
            if node.metadata.name == name:
                return node
        raise ApiStatusError(404, f"node {name} not found")

    # pods

    def list_pod_for_all_namespaces(self, field_selector: str = "", **kw: Any) -> Any:
        node = field_selector.removeprefix("spec.nodeName=")
        return SimpleNamespace(items=[p for p in self.pods if p.spec.node_name == node])

    def list_namespaced_pod(self, namespace: str, label_selector: str = "", **kw: Any) -> Any:
        want = dict(term.split("=", 1) for term in label_selector.split(",") if term)
        items = [
            p
            for p in self.pods
            if p.metadata.namespace == namespace
            and all(p.metadata.labels.get(k) == v for k, v in want.items())
        ]
        return SimpleNamespace(items=items)

    def read_namespaced_pod(self, name: str, namespace: str, **kw: Any) -> Any:
        if self.own_pod is None:
            raise ApiStatusError(404, "no such pod")
        return self.own_pod

    def create_namespaced_pod_eviction(
        self, name: str, namespace: str, body: dict[str, Any], **kw: Any
    ) -> Any:
        if namespace in self.admission_denies:
            raise ApiStatusError(403, "namespace is not labelled for chaos")
        remaining = self.pdb_blocks.get(name, 0)
        if kw.get("dry_run") == "All":
            self.dry_run_evictions.append((namespace, name))
            if remaining != 0:
                raise ApiStatusError(429, "Cannot evict pod")
            return SimpleNamespace(status="Success")
        if remaining != 0:
            if remaining > 0:
                self.pdb_blocks[name] = remaining - 1
            raise ApiStatusError(429, "Cannot evict pod as it would violate the pod's disruption")
        self.evictions.append((namespace, name))
        for pod in self.pods:
            if pod.metadata.name == name and pod.metadata.namespace == namespace:
                if self.reschedule_to is None:
                    self.pods.remove(pod)
                else:
                    pod.spec.node_name = self.reschedule_to
                break
        return SimpleNamespace(status="Success")


@dataclass
class FakeVmAdapter:
    provider: str = "aws"
    states: dict[str, str] = field(default_factory=dict)
    auto_scaled: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)
    #: Number of start calls that fail before starts succeed. -1 fails forever.
    start_failures: int = 0
    #: Node to mark Ready again when its instance starts.
    nodes: dict[str, SimpleNamespace] = field(default_factory=dict)

    def parse_provider_id(self, provider_id: str) -> VmRef:
        from tremor.engines.cloud import parse_aws_provider_id

        return parse_aws_provider_id(provider_id)

    def describe(self, ref: VmRef) -> VmState:
        self.calls.append(f"describe {ref.instance_id}")
        return VmState(
            state=self.states.get(ref.instance_id, "running"),
            auto_scaled=ref.instance_id in self.auto_scaled,
        )

    def stop(self, ref: VmRef) -> None:
        self.calls.append(f"stop {ref.instance_id}")
        self.states[ref.instance_id] = "stopped"
        node = self.nodes.get(ref.instance_id)
        if node is not None:
            node.status.conditions[0].status = "Unknown"

    def start(self, ref: VmRef) -> None:
        self.calls.append(f"start {ref.instance_id}")
        if self.start_failures != 0:
            if self.start_failures > 0:
                self.start_failures -= 1
            raise RuntimeError("UnauthorizedOperation")
        self.states[ref.instance_id] = "running"
        node = self.nodes.get(ref.instance_id)
        if node is not None:
            node.status.conditions[0].status = "True"

    def manual_start(self, ref: VmRef) -> str:
        return f"aws ec2 start-instances --region {ref.region} --instance-ids {ref.instance_id}"


@dataclass
class FakeChaosd:
    created: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    recovered: list[tuple[str, str]] = field(default_factory=list)
    fail_create: bool = False
    #: Number of recover calls that fail before recovers succeed. -1 fails forever.
    recover_failures: int = 0
    recover_not_found: bool = False
    #: chaosd recorded the create as failed, so it refuses to recover it.
    recover_attack_failed: bool = False

    def create_command(self, host: str, body: dict[str, Any]) -> str:
        return self.create_stress(host, body)

    def create_stress(self, host: str, body: dict[str, Any]) -> str:
        if self.fail_create:
            raise RuntimeError("connection refused")
        self.created.append((host, body))
        return str(body["uid"])

    def recover(self, host: str, uid: str) -> None:
        from tremor.engines.chaosd import ChaosdAttackFailedError, ChaosdNotFoundError

        if self.recover_failures != 0:
            if self.recover_failures > 0:
                self.recover_failures -= 1
            raise RuntimeError("connection refused")
        if self.recover_attack_failed:
            raise ChaosdAttackFailedError(uid)
        if self.recover_not_found:
            raise ChaosdNotFoundError(uid)
        self.recovered.append((host, uid))

    def manual_recover(self, host: str, uid: str) -> str:
        return f"curl -X DELETE https://{host}:31768/api/attack/{uid}"
