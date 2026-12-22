"""Checks that run Tremor against a real cluster, and the guards around them.

Each check works in a namespace it creates, with the fault ledger and kill switch in
that namespace too, and removes it afterwards. A node is touched only if the caller
names it and it carries the label ``<API group>/chaos=allowed``. A drain evicts only
the check's own pods, because every other namespace is listed as protected.

The checks are not tied to a cloud. The live suites run them on EKS, GKE, AKS and
OpenShift, and CI runs the same functions on kind, so a cloud run is not the first
time they execute.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import statistics
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml

from tests.integration import ledger_helpers as lh
from tests.live.gate import LiveConfigError
from tremor import cli
from tremor.apigroup import api_group
from tremor.engines.nodes import CORDON_ANNOTATION, RUN_ID_ANNOTATION
from tremor.kube import api_client
from tremor.ledger import ConfigMapStore

APP = "live"
SERVICE_ACCOUNT = "live-runner"
#: Small, non-root, and runs as any user ID, which OpenShift assigns per namespace.
APP_IMAGE = "registry.k8s.io/pause:3.10"
RUNNER_POD = Path(__file__).parents[2] / "examples" / "runner" / "pod.yaml"
#: OpenShift's default constraint refuses a fixed user ID, and the runner image has one.
OPENSHIFT_SCC_ROLE = "system:openshift:scc:nonroot-v2"

NODE_READY_SECONDS = 600


# --- which platform is this -------------------------------------------------------------


def detect_platform(
    version: str, api_groups: Iterable[str], node_labels: Iterable[dict[str, str]]
) -> str | None:
    """Name the managed platform from what the API server reports, or None."""
    if "config.openshift.io" in set(api_groups):
        return "openshift"
    if "-eks-" in version:
        return "eks"
    if "-gke." in version:
        return "gke"
    if any("kubernetes.azure.com/cluster" in labels for labels in node_labels):
        return "aks"
    return None


def require_platform(wanted: str, found: str | None, context: str) -> None:
    if found != wanted:
        raise LiveConfigError(
            f"context {context!r} was given as {wanted}, but the cluster looks like "
            f"{found or 'none of EKS, GKE, AKS or OpenShift'}"
        )


def platform_of(api: Any) -> str | None:
    from kubernetes import client

    version = client.VersionApi(api).get_code().git_version
    groups = [g.name for g in client.ApisApi(api).get_api_versions().groups]
    core: Any = client.CoreV1Api(api)
    labels = [n.metadata.labels or {} for n in core.list_node().items]
    return detect_platform(version, groups, labels)


# --- what may be touched ----------------------------------------------------------------


def require_allowed_node(core: Any, name: str) -> Any:
    label = f"{api_group()}/chaos"
    node = core.read_node(name)
    if (node.metadata.labels or {}).get(label) != "allowed":
        raise LiveConfigError(
            f"node {name!r} is not labelled {label}=allowed; label it to let the live "
            "suites cordon, drain, stop or stress it"
        )
    return node


def other_namespaces(core: Any, own: str) -> list[str]:
    return sorted(n.metadata.name for n in core.list_namespace().items if n.metadata.name != own)


@dataclass(frozen=True)
class NodeLoad:
    cores: float
    memory: int


def parse_load(summary: str | bytes) -> NodeLoad:
    node = json.loads(summary)["node"]
    return NodeLoad(
        cores=node["cpu"]["usageNanoCores"] / 1e9, memory=int(node["memory"]["workingSetBytes"])
    )


# --- a namespace to work in -------------------------------------------------------------


@dataclass
class LiveCluster:
    context: str
    namespace: str
    api: Any = field(repr=False)
    platform: str | None = None
    node: str | None = None

    @property
    def core(self) -> Any:
        from kubernetes import client

        return client.CoreV1Api(self.api)

    def entries(self) -> list[Any]:
        return ConfigMapStore(self.core, self.namespace).list()

    def env(self, out: Path, **config: Any) -> dict[str, str]:
        """The environment for one run: a tool config that allows this context only."""
        path = out / "tool-config.yaml"
        settings = {
            "apiGroup": api_group(),
            "allowedContexts": [self.context],
            "protectedNamespaces": other_namespaces(self.core, self.namespace),
            **config,
        }
        path.write_text(yaml.safe_dump(settings), encoding="utf-8")
        path.chmod(0o600)
        return {"TREMOR_CONFIG": str(path), "TREMOR_LEDGER_NAMESPACE": self.namespace}

    def experiment(self, out: Path, fault: dict[str, Any], **changes: Any) -> Path:
        data: dict[str, Any] = {
            "apiVersion": "tremor/v1alpha1",
            "kind": "Experiment",
            "metadata": {"name": f"live-{fault['type']}"},
            "hypothesis": "The live check's own workload comes back after the fault.",
            "fault": fault,
            "blastRadius": {"namespace": self.namespace, "labelSelector": f"app={APP}"},
            "duration": "20s",
            "restore": {"timeoutSeconds": 180},
            **changes,
        }
        path = out / "experiment.tremor.yaml"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return path

    def run(self, out: Path, file: Path, *extra: str, **config: Any) -> tuple[int, dict[str, Any]]:
        """``tremor run`` against this cluster. Returns the exit code and the report."""
        reports = out / "reports"
        argv = ["run", str(file), "--context", self.context, "--report-dir", str(reports)]
        with mock.patch.dict(os.environ, self.env(out, **config)):
            code = cli.main([*argv, "--yes", *extra])
        found = list(reports.rglob("report.json"))
        assert len(found) == 1, f"expected one report, got {found} (exit code {code})"
        return code, json.loads(found[0].read_text(encoding="utf-8"))

    def node_load(self) -> NodeLoad:
        # Asked for raw: the client otherwise turns the JSON into a Python repr.
        response = self.core.connect_get_node_proxy_with_path(
            self.node, "stats/summary", _preload_content=False
        )
        return parse_load(response.data)


def _workload(namespace: str, hostname: str | None) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
        "terminationGracePeriodSeconds": 1,
        "containers": [
            {
                "name": "pause",
                "image": APP_IMAGE,
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"]},
                },
                "resources": {
                    "requests": {"cpu": "10m", "memory": "16Mi"},
                    "limits": {"memory": "32Mi"},
                },
            }
        ],
    }
    if hostname is not None:
        # Prefer the chosen node, so a drain has pods to evict, but do not insist on it,
        # so they can start again elsewhere.
        match = {"key": "kubernetes.io/hostname", "operator": "In", "values": [hostname]}
        term = {"weight": 100, "preference": {"matchExpressions": [match]}}
        spec["affinity"] = {
            "nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [term]}
        }
    return {
        "metadata": {"name": APP, "namespace": namespace},
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": {"app": APP}},
            "template": {"metadata": {"labels": {"app": APP}}, "spec": spec},
        },
    }


def _bind(rbac: Any, namespace: str, role: str) -> None:
    rbac.create_namespaced_role_binding(
        namespace,
        {
            "metadata": {"generateName": "live-"},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": role,
            },
            "subjects": [
                {"kind": "ServiceAccount", "name": SERVICE_ACCOUNT, "namespace": namespace}
            ],
        },
    )


@contextlib.contextmanager
def open_cluster(
    context: str, *, platform: str | None = None, node: str | None = None
) -> Iterator[LiveCluster]:
    """A namespace with a small workload in it, removed on the way out.

    ``platform`` refuses a context that is some other kind of cluster. If a fault is
    still open at the end and cannot be recovered, the namespace is kept, because it
    holds the ledger that says how to undo it.
    """
    from kubernetes import client

    api = api_client(context)
    core: Any = client.CoreV1Api(api)
    if platform is not None:
        require_platform(platform, platform_of(api), context)
    hostname = None
    if node is not None:
        labels = require_allowed_node(core, node).metadata.labels
        hostname = labels.get("kubernetes.io/hostname", node)

    namespace = f"tremor-live-{secrets.token_hex(4)}"
    cluster = LiveCluster(context, namespace, api, platform=platform, node=node)
    core.create_namespace(
        {
            "metadata": {
                "name": namespace,
                "labels": {
                    "pod-security.kubernetes.io/enforce": "restricted",
                    f"{api_group()}/chaos": "allowed",
                },
            }
        }
    )
    try:
        core.create_namespaced_service_account(namespace, {"metadata": {"name": SERVICE_ACCOUNT}})
        rbac = client.RbacAuthorizationV1Api(api)
        _bind(rbac, namespace, "edit")
        if platform == "openshift":
            _bind(rbac, namespace, OPENSHIFT_SCC_ROLE)
        apps: Any = client.AppsV1Api(api)
        apps.create_namespaced_deployment(namespace, _workload(namespace, hostname))
        lh.wait(
            lambda: (
                (apps.read_namespaced_deployment(APP, namespace).status.ready_replicas or 0) == 2
            ),
            300,
            f"the workload in {namespace} to be ready",
        )
        yield cluster
    finally:
        close_cluster(cluster)


def close_cluster(cluster: LiveCluster) -> None:
    still_open = [e for e in cluster.entries() if e.entry.state.value == "open"]
    if still_open:
        ids = ", ".join(e.entry.run_id for e in still_open)
        raise RuntimeError(
            f"a fault is still open ({ids}), so namespace {cluster.namespace} was kept. Run: "
            f"tremor recover --context {cluster.context} --ledger-namespace {cluster.namespace} "
            "--stale-seconds 0, then delete the namespace"
        )
    cluster.core.delete_namespace(cluster.namespace)


# --- the checks -------------------------------------------------------------------------


def _assert_held(code: int, data: dict[str, Any]) -> None:
    assert data["status"] == "completed", data.get("abortReason") or data.get("error")
    assert data["restore"]["ok"] is True, data["restore"]
    assert data["restore"]["manualActions"] == []
    assert data["verdict"] == "held"
    assert code == 0


def _assert_refused(code: int, data: dict[str, Any], *reasons: str) -> None:
    assert code == 1
    assert data["status"] == "failed"
    assert any(r in data["error"] for r in reasons), data["error"]


def _named(cluster: LiveCluster) -> dict[str, Any]:
    return {"names": [cluster.node]}


def _assert_schedulable(cluster: LiveCluster) -> None:
    node = cluster.core.read_node(cluster.node)
    assert not node.spec.unschedulable
    left = {CORDON_ANNOTATION, RUN_ID_ANNOTATION} & set(node.metadata.annotations or {})
    assert not left


def check_pod_delete(cluster: LiveCluster, out: Path) -> None:
    code, data = cluster.run(out, cluster.experiment(out, {"type": "pod-delete"}))

    _assert_held(code, data)
    assert len(data["injection"]["targets"]) == 1
    assert cluster.entries() == []


def check_recover_after_kill(cluster: LiveCluster, out: Path) -> None:
    """The ledger survives a killed run, and recover closes it."""
    file = cluster.experiment(out, {"type": "pod-delete"}, duration="120s")
    env = cluster.env(out)
    lh.kill_mid_fault(file, cluster.context, out / "reports", cluster.entries, env=env)

    (report,) = lh.recover(cluster.context, env=env)["results"]
    assert report["decision"] == "recovered"


def check_run_pod_is_admitted(cluster: LiveCluster, out: Path) -> None:
    """The platform's admission accepts the runner's security context.

    A server-side dry run, so nothing starts. It is sent as a service account with no
    more than ``edit``, because an administrator may be allowed what a run Job is not.
    """
    from kubernetes import client

    api = api_client(cluster.context)
    api.set_default_header(
        "Impersonate-User", f"system:serviceaccount:{cluster.namespace}:{SERVICE_ACCOUNT}"
    )
    pod = yaml.safe_load(RUNNER_POD.read_text(encoding="utf-8"))
    pod["metadata"]["namespace"] = cluster.namespace
    pod["spec"]["serviceAccountName"] = SERVICE_ACCOUNT
    deadline = time.monotonic() + 30
    while True:
        try:
            client.CoreV1Api(api).create_namespaced_pod(cluster.namespace, pod, dry_run="All")
            return
        except client.ApiException as exc:
            # A new role binding can take a few seconds to count.
            if exc.status != 403 or time.monotonic() >= deadline:
                pytest.fail(f"the runner pod was refused: {exc.status} {exc.body}")
            time.sleep(3)


def check_control_plane_stop_is_refused(cluster: LiveCluster, out: Path) -> None:
    fault = {"type": "control-plane-stop", "component": "kube-scheduler"}
    code, data = cluster.run(
        out, cluster.experiment(out, fault), "--dry-run", controlPlaneFaults={"enabled": True}
    )

    # OpenShift shows its control-plane nodes unless it is hosted; the others do not.
    _assert_refused(
        code, data, "managed control planes are refused", "only kind clusters are supported"
    )


def check_cordon(cluster: LiveCluster, out: Path) -> None:
    file = cluster.experiment(out, {"type": "node-cordon"}, nodes=_named(cluster))
    code, data = cluster.run(out, file)

    _assert_held(code, data)
    assert data["injection"]["targets"] == [cluster.node]
    _assert_schedulable(cluster)


def check_drain(cluster: LiveCluster, out: Path) -> None:
    file = cluster.experiment(out, {"type": "node-drain"}, nodes=_named(cluster))
    code, data = cluster.run(out, file)

    _assert_held(code, data)
    evicted = data["injection"]["details"]["evictions"]
    assert evicted, f"no pod of the check's workload was on {cluster.node}"
    assert all(e.startswith(f"{cluster.namespace}/") for e in evicted), evicted
    _assert_schedulable(cluster)


def check_node_stop_is_refused(cluster: LiveCluster, out: Path, reason: str) -> None:
    fault = {"type": "node-stop", "provider": "aws"}
    file = cluster.experiment(out, fault, nodes=_named(cluster))
    code, data = cluster.run(out, file, "--dry-run")

    _assert_refused(code, data, reason)


def check_node_stop(cluster: LiveCluster, out: Path) -> None:
    file = cluster.experiment(
        out,
        {"type": "node-stop", "provider": "aws"},
        nodes=_named(cluster),
        duration="60s",
        restore={"timeoutSeconds": NODE_READY_SECONDS},
    )
    code, data = cluster.run(out, file)

    _assert_held(code, data)
    _assert_schedulable(cluster)


#: Fault, the rise it must cause and the reading it shows in. One worker at 80 percent is
#: 0.8 of a core, so half of each fault is enough to tell it from an idle node's noise.
STRESS: dict[str, tuple[dict[str, Any], Callable[[NodeLoad], float], float]] = {
    "cpu": ({"stressor": "cpu", "workers": 1, "load": 80}, lambda load: load.cores, 0.4),
    "memory": (
        {"stressor": "memory", "workers": 1, "size": "256MiB"},
        lambda load: load.memory,
        128 * 1024 * 1024,
    ),
}


def check_host_stress(
    cluster: LiveCluster,
    out: Path,
    stressor: str,
    chaosd: dict[str, Any],
    *,
    sample_seconds: float = 5.0,
) -> None:
    """The node's own kubelet sees the load arrive, and sees it go after restore."""
    fault, reading, rise = STRESS[stressor]

    def sample(count: int) -> list[float]:
        values = []
        for _ in range(count):
            values.append(reading(cluster.node_load()))
            time.sleep(sample_seconds)
        return values

    baseline = statistics.median(sample(5))
    during: list[float] = []
    failures: list[Exception] = []
    done = threading.Event()

    def watch() -> None:
        while not done.is_set():
            try:
                during.append(reading(cluster.node_load()))
            except Exception as exc:
                failures.append(exc)
            done.wait(sample_seconds)

    file = cluster.experiment(
        out, {"type": "host-stress", **fault}, nodes=_named(cluster), duration="60s"
    )
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        code, data = cluster.run(out, file, chaosd=chaosd)
    finally:
        done.set()
        watcher.join(timeout=30)

    _assert_held(code, data)
    assert during, f"the kubelet never answered: {failures[-1:]}"
    assert max(during) - baseline >= rise, f"baseline {baseline}, during {during}"
    # The kubelet reports an average over the last few seconds, so give it time to settle.
    lh.wait(
        lambda: reading(cluster.node_load()) - baseline < rise,
        120,
        f"{stressor} load on {cluster.node} to end after restore (baseline {baseline})",
    )
