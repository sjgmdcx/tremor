"""Test doubles for control-plane faults: a kind node shell and a matching CoreV1Api.

The fake shell keeps a tiny file system per node container. The fake API derives the
static pods' mirror pods from it, the way the kubelet does: a manifest in
``/etc/kubernetes/manifests`` means a running, Ready mirror pod in ``kube-system``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from tremor.engines.base import EngineError

from .fakes import make_pod
from .node_fakes import ApiStatusError, make_node

MANIFESTS = "/etc/kubernetes/manifests"
COMPONENTS = ("kube-apiserver", "kube-controller-manager", "kube-scheduler", "etcd")


def kind_node(name: str, cluster: str = "tremor", *, control_plane: bool = True) -> Any:
    return make_node(
        name,
        control_plane=control_plane,
        provider_id=f"kind://docker/{cluster}/{name}",
        internal_ip="172.18.0.2",
    )


@dataclass
class FakeNodeShell:
    """Stands in for ``docker inspect`` and ``docker exec`` against kind node containers."""

    #: Container name -> docker labels. A missing name means no such container.
    containers: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Container name -> set of file paths that exist in it.
    files: dict[str, set[str]] = field(default_factory=dict)
    moves: list[tuple[str, str, str]] = field(default_factory=list)
    backstops: list[tuple[str, int, str, str]] = field(default_factory=list)
    #: Number of move calls that fail before moves succeed. -1 fails forever.
    move_failures: int = 0
    fail_backstop: bool = False
    #: Every change, in order, as "move" or "backstop".
    log: list[str] = field(default_factory=list)

    @classmethod
    def kind(cls, node: str = "tremor-control-plane", cluster: str = "tremor") -> FakeNodeShell:
        return cls(
            containers={
                node: {"io.x-k8s.kind.cluster": cluster, "io.x-k8s.kind.role": "control-plane"}
            },
            files={node: {f"{MANIFESTS}/{c}.yaml" for c in COMPONENTS}},
        )

    def _fs(self, container: str) -> set[str]:
        if container not in self.containers:
            raise EngineError(f"no such container: {container}")
        return self.files.setdefault(container, set())

    def labels(self, container: str) -> dict[str, str]:
        if container not in self.containers:
            raise EngineError(f"no such container: {container}")
        return dict(self.containers[container])

    def exists(self, container: str, path: str) -> bool:
        return path in self._fs(container)

    def list_dir(self, container: str, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        return sorted(p[len(prefix) :] for p in self._fs(container) if p.startswith(prefix))

    def move_if_present(self, container: str, src: str, dst: str) -> bool:
        if self.move_failures != 0:
            if self.move_failures > 0:
                self.move_failures -= 1
            raise EngineError("Cannot connect to the Docker daemon")
        fs = self._fs(container)
        if src not in fs:
            return False
        fs.discard(src)
        fs.add(dst)
        self.moves.append((container, src, dst))
        self.log.append("move")
        return True

    def start_backstop(self, container: str, delay_seconds: int, src: str, dst: str) -> None:
        if self.fail_backstop:
            raise EngineError("docker exec -d failed")
        self._fs(container)
        self.backstops.append((container, delay_seconds, src, dst))
        self.log.append("backstop")

    def fire_backstops(self) -> None:
        """What the detached timers do once their delay passes, even if Tremor is dead."""
        for container, _, src, dst in self.backstops:
            fs = self._fs(container)
            if src in fs:
                fs.discard(src)
                fs.add(dst)

    def manual_move(self, container: str, src: str, dst: str) -> str:
        return f"docker exec {container} mv {src} {dst}"


@dataclass
class FakeControlPlaneApi:
    """Nodes, blast radius pods, and mirror pods that follow the shell's manifests."""

    shell: FakeNodeShell
    nodes: list[Any]
    pods: list[Any] = field(default_factory=lambda: [make_pod("demo-a"), make_pod("demo-b")])
    #: Mirror pods that stay present (not yet removed by the kubelet) for this many reads.
    stop_lag_reads: int = 0
    #: Mirror pods that stay not Ready after the manifest is back, for this many reads.
    start_lag_reads: int = 0
    #: When True, every call fails as if the API server were unreachable.
    down: bool = False
    _lag: dict[str, int] = field(default_factory=dict)

    def _check(self) -> None:
        if self.down:
            raise ApiStatusError(503, "apiserver unavailable")

    def list_node(self, **kw: Any) -> Any:
        self._check()
        return SimpleNamespace(items=list(self.nodes))

    def list_namespaced_pod(self, namespace: str, label_selector: str = "", **kw: Any) -> Any:
        self._check()
        return SimpleNamespace(items=list(self.pods))

    def read_namespaced_pod(self, name: str, namespace: str, **kw: Any) -> Any:
        self._check()
        if namespace != "kube-system":
            raise ApiStatusError(404, "not found")
        for node in self.nodes:
            node_name = node.metadata.name
            for component in COMPONENTS:
                if name != f"{component}-{node_name}":
                    continue
                present = self.shell.exists(node_name, f"{MANIFESTS}/{component}.yaml")
                key = f"{name}:{'up' if present else 'down'}"
                if present:
                    left = self._lag.setdefault(key, self.start_lag_reads)
                    self._lag.pop(f"{name}:down", None)
                    if left > 0:
                        self._lag[key] = left - 1
                        return make_pod(name, ready=False)
                    return make_pod(name)
                left = self._lag.setdefault(key, self.stop_lag_reads)
                self._lag.pop(f"{name}:up", None)
                if left > 0:
                    self._lag[key] = left - 1
                    return make_pod(name)
                raise ApiStatusError(404, "not found")
        raise ApiStatusError(404, "not found")
