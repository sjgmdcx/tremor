"""The Helm chart installed on kind: what its accounts may do, and one real run.

Opt-in: set TREMOR_KIND_HELM=1 after `make helm-up` (see deploy/helm/tremor/README.md),
which installs the chart with tests/integration/helm/values-kind.yaml into a
namespace enforcing Pod Security "restricted". Never point this at a cluster you do
not own: the run deletes a demo pod.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.unit import actionkit
from tremor import cli
from tremor.engines.workloads import RESTART_ANNOTATION
from tremor.killswitch import KILL_SWITCH_NAME
from tremor.resources import APPROVAL_PLURAL, api_group, api_version, label_prefix, to_flat

pytestmark = [
    pytest.mark.kind_helm,
    pytest.mark.skipif(
        os.environ.get("TREMOR_KIND_HELM") != "1", reason="TREMOR_KIND_HELM=1 not set"
    ),
]

HERE = Path(__file__).parent / "helm"
KUBERNETES_PROBES = (
    Path(__file__).resolve().parents[2] / "examples" / "kind" / "demo-kubernetes-probes.tremor.yaml"
)
LATENCY = KUBERNETES_PROBES.with_name("network") / "latency.tremor.yaml"
#: Made by `make helm-up`, which lists its public half in the installed tool config.
APPROVER_KEY = Path(__file__).resolve().parents[2] / ".kind" / "approver"
VERDICT_TOKEN = APPROVER_KEY.with_name("verdict-token")
MCP_TOKEN = APPROVER_KEY.with_name("mcp-token")
MCP_CERT = APPROVER_KEY.with_name("mcp.crt")


@pytest.fixture(autouse=True)
def _default_api_group() -> None:
    """Keep the environment make e2e-helm set (TREMOR_OWNER), which tests/conftest.py clears."""


CONTEXT = os.environ.get("TREMOR_KIND_CONTEXT", "kind-tremor")
#: Which runner `make helm-up` installed. Everything here holds for both.
GO_RUNNER = os.environ.get("TREMOR_KIND_RUNNER") == "go"
NS = "tremor-system"
RUNNER = f"system:serviceaccount:{NS}:tremor-runner"
JOB = f"system:serviceaccount:{NS}:tremor-job"
CONSOLE = f"system:serviceaccount:{NS}:tremor-console"
MCP = f"system:serviceaccount:{NS}:tremor-mcp"
#: The shop behind Toxiproxy, from examples/kind/toxiproxy.
TCP = "tremor-tcp"


def kubectl(*args: str, stdin: str | None = None, check: bool = True) -> str:
    result = subprocess.run(  # noqa: S603
        ["kubectl", "--context", CONTEXT, *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"kubectl {' '.join(args)} failed: {result.stderr}")
    return result.stdout + result.stderr


def can_i(who: str, verb: str, resource: str, namespace: str | None = None) -> bool:
    ns = ["--namespace", namespace] if namespace else []
    kind, _, rest = resource.partition("/")
    if rest in ("scale", "proxy"):  # kubectl reads type/name, so name the subresource apart
        resource = kind
        ns.append(f"--subresource={rest}")
    out = kubectl("auth", "can-i", verb, resource, f"--as={who}", *ns, check=False)
    return out.strip().splitlines()[0] == "yes"


def test_runner_is_available_under_pod_security_restricted() -> None:
    labels = json.loads(kubectl("get", "namespace", NS, "-o", "json"))["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
    kubectl("-n", NS, "rollout", "status", "deploy/tremor-runner", "--timeout=180s")


def test_crds_are_in_the_group_the_values_chose() -> None:
    """values-kind.yaml sets an owner, so the group is not upstream's."""
    from tremor.apigroup import DEFAULT_API_GROUP

    assert api_group() != DEFAULT_API_GROUP, "run with TREMOR_OWNER=tremor-ci (make e2e-helm)"
    kubectl("get", "crd", f"experiments.{api_group()}")


@pytest.mark.parametrize(
    ("who", "verb", "resource", "namespace", "allowed"),
    [
        # The Job account may delete pods only where the values bound pod-delete.
        (JOB, "delete", "pods", "tremor-demo", True),
        (JOB, "delete", "pods", "default", False),
        (JOB, "delete", "pods", "kube-system", False),
        (JOB, "delete", "pods", NS, False),
        # Scale-down and rollout restart are bound in the demo namespace only.
        (JOB, "patch", "deployments.apps/scale", "tremor-demo", True),
        (JOB, "patch", "deployments.apps/scale", "default", False),
        (JOB, "patch", "deployments.apps", "tremor-demo", True),
        (JOB, "patch", "deployments.apps", "default", False),
        (JOB, "delete", "deployments.apps", "tremor-demo", False),
        # TCP faults call Toxiproxy's API in its pods, and start a Job here that clears them.
        (JOB, "create", "pods/proxy", TCP, True),
        (JOB, "create", "pods/proxy", "tremor-demo", False),
        (JOB, "create", "pods/proxy", NS, False),
        (RUNNER, "delete", "pods/proxy", TCP, True),
        (RUNNER, "create", "pods/proxy", TCP, False),
        (JOB, "create", "jobs.batch", NS, True),
        (JOB, "create", "jobs.batch", TCP, False),
        # Kubernetes probes may read where the values list them, and nowhere else.
        (JOB, "get", "poddisruptionbudgets.policy", "tremor-demo", True),
        (JOB, "get", "poddisruptionbudgets.policy", "default", False),
        (JOB, "patch", "poddisruptionbudgets.policy", "tremor-demo", False),
        (JOB, "patch", "nodes", None, False),
        (JOB, "get", "secrets", NS, False),
        (JOB, "create", "pods", "tremor-demo", False),
        (JOB, "patch", f"experiments.{api_group()}", NS, False),
        (JOB, "create", "events", "tremor-demo", True),
        (JOB, "create", "events", "default", False),
        (RUNNER, "create", "events", "tremor-demo", False),
        # The runner schedules and reads; it never injects and reads no Secrets.
        (RUNNER, "create", "jobs.batch", NS, True),
        (RUNNER, "create", "jobs.batch", "tremor-demo", False),
        (RUNNER, "list", f"experiments.{api_group()}", NS, True),
        (RUNNER, "delete", "pods", "tremor-demo", False),
        (RUNNER, "delete", "pods", NS, False),
        (RUNNER, "create", "pods", NS, False),
        (RUNNER, "get", "secrets", NS, False),
        (RUNNER, "patch", "nodes", None, False),
        (RUNNER, "list", "pods", "default", False),
        # The console reads its volume and nothing in the cluster.
        (CONSOLE, "get", "configmaps", NS, False),
        (CONSOLE, "get", "secrets", NS, False),
        (CONSOLE, "list", "pods", NS, False),
        (CONSOLE, "list", f"experiments.{api_group()}", NS, False),
        (MCP, "get", "secrets", NS, False),
        (MCP, "list", f"experiments.{api_group()}", NS, False),
    ],
)
def test_accounts_have_only_what_the_chart_grants(
    who: str, verb: str, resource: str, namespace: str | None, allowed: bool
) -> None:
    assert can_i(who, verb, resource, namespace) is allowed


@pytest.mark.parametrize(
    ("who", "verb", "namespace", "allowed"),
    [
        (JOB, "create", "tremor-demo", True),
        (JOB, "create", "default", False),
        # Changing routing that is already there is a separate value, which is not set.
        (JOB, "update", "tremor-demo", False),
        # One in any namespace can route the same host.
        (JOB, "list", "default", True),
        (JOB, "get", "default", False),
        (RUNNER, "delete", "tremor-demo", True),
        (RUNNER, "create", "tremor-demo", False),
    ],
)
def test_istio_rights_are_only_what_the_chart_grants(
    who: str, verb: str, namespace: str, allowed: bool
) -> None:
    """Asked of the API server itself: kubectl auth can-i needs the resource to exist, and
    Istio is not installed here."""
    asked = {"group": "networking.istio.io", "resource": "virtualservices"}
    review = {
        "apiVersion": "authorization.k8s.io/v1",
        "kind": "SubjectAccessReview",
        "spec": {
            "user": who,
            "resourceAttributes": {**asked, "verb": verb, "namespace": namespace},
        },
    }
    out = kubectl("create", "-f", "-", "-o", "json", stdin=json.dumps(review))
    assert json.loads(out)["status"]["allowed"] is allowed


def test_tremor_accounts_cannot_change_the_tool_config() -> None:
    for who in (RUNNER, JOB):
        out = kubectl(
            "-n",
            NS,
            "label",
            "configmap",
            "tremor-config",
            "tampered=yes",
            f"--as={who}",
            "--dry-run=server",
            check=False,
        )
        assert "config-guard" in out or "may not change the tool config" in out, out
        # A ledger ConfigMap is still allowed.
        cm = yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "tremor-guard-check", "namespace": NS},
            }
        )
        kubectl("create", "-f", "-", f"--as={who}", "--dry-run=server", stdin=cm)


# --- cluster-enforced guard rails -----------------------------------------------------

DEMO = "tremor-demo"
UNLABELLED = "tremor-unlabelled"
CHAOS_KINDS = ("PodChaos", "NetworkChaos", "StressChaos")


#: Custom resources the guard policies watch, as plural.group: kind. The chart's kind test
#: installs none of the tools that own them.
CRDS = {
    **{f"{kind.lower()}.chaos-mesh.org": kind for kind in CHAOS_KINDS},
    "backendtrafficpolicies.gateway.envoyproxy.io": "BackendTrafficPolicy",
    "virtualservices.networking.istio.io": "VirtualService",
    "chaosengines.litmuschaos.io": "ChaosEngine",
    "chaosexperiments.litmuschaos.io": "ChaosExperiment",
    "chaosresults.litmuschaos.io": "ChaosResult",
}


def _crd(name: str, kind: str) -> dict[str, Any]:
    plural, group = name.split(".", 1)
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {"name": name},
        "spec": {
            "group": group,
            "scope": "Namespaced",
            "names": {"plural": plural, "singular": kind.lower(), "kind": kind},
            "versions": [
                {
                    "name": "v1" if kind == "VirtualService" else "v1alpha1",
                    "served": True,
                    "storage": True,
                    "schema": {
                        "openAPIV3Schema": {
                            "type": "object",
                            "x-kubernetes-preserve-unknown-fields": True,
                        }
                    },
                }
            ],
        },
    }


def chaos_label(value: str = "=allowed") -> str:
    return f"{label_prefix()}/chaos{value}"


@pytest.fixture
def demo_labelled() -> None:
    kubectl("label", "namespace", DEMO, chaos_label(), "--overwrite")


@pytest.fixture(scope="module")
def widened() -> Iterator[str]:
    """Give the Job account more RBAC than the chart does, so that only the admission
    policies stand in its way. Returns the name of a pod in an unlabelled namespace."""
    role = "tremor-guard-test"
    manifests: list[dict[str, Any]] = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": UNLABELLED}},
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "bystander", "namespace": UNLABELLED},
            "spec": {
                "automountServiceAccountToken": False,
                "containers": [{"name": "c", "image": "localhost/none:none"}],
            },
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRole",
            "metadata": {"name": role},
            "rules": [
                {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "delete"]},
                {"apiGroups": [""], "resources": ["pods/eviction"], "verbs": ["create"]},
                {
                    "apiGroups": ["apps"],
                    "resources": ["deployments", "deployments/scale"],
                    "verbs": ["get", "patch"],
                },
                {
                    "apiGroups": ["chaos-mesh.org"],
                    "resources": ["podchaos", "networkchaos", "stresschaos"],
                    "verbs": ["get", "create", "delete"],
                },
                {
                    "apiGroups": ["gateway.envoyproxy.io"],
                    "resources": ["backendtrafficpolicies"],
                    "verbs": ["get", "create", "delete"],
                },
                {
                    "apiGroups": ["networking.istio.io"],
                    "resources": ["virtualservices"],
                    "verbs": ["get", "create", "update", "patch", "delete"],
                },
                {
                    "apiGroups": ["litmuschaos.io"],
                    "resources": ["*"],
                    "verbs": ["get", "create", "update", "patch", "delete"],
                },
            ],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": role},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": role,
            },
            "subjects": [
                {"kind": "ServiceAccount", "name": name, "namespace": NS}
                for name in ("tremor-job", "tremor-runner")
            ],
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "bystander", "namespace": UNLABELLED},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app": "bystander"}},
                "template": {
                    "metadata": {"labels": {"app": "bystander"}},
                    "spec": {
                        "automountServiceAccountToken": False,
                        "containers": [{"name": "c", "image": "localhost/none:none"}],
                    },
                },
            },
        },
    ]
    installed = kubectl("get", "crd", "-o", "name")
    for name, kind in CRDS.items():
        if name not in installed:
            manifests.append(_crd(name, kind))
    everything = yaml.safe_dump_all(manifests)
    kubectl("apply", "-f", "-", stdin=yaml.safe_dump(manifests[0]))
    _retry(lambda: kubectl("apply", "-f", "-", stdin=everything))
    for name in CRDS:
        kubectl("wait", "--for=condition=Established", f"crd/{name}", "--timeout=60s")
    yield "bystander"
    kubectl("delete", "--ignore-not-found", "--wait=false", "-f", "-", stdin=everything)


def _retry(call: Callable[[], str], seconds: int = 30) -> str:
    """The default service account of a new namespace takes a moment to appear."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return call()
        except AssertionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def _delete_pod(namespace: str, name: str) -> str:
    return kubectl(
        "-n", namespace, "delete", "pod", name, f"--as={JOB}", "--dry-run=server", check=False
    )


def _evict_pod(namespace: str, name: str) -> str:
    body = {
        "apiVersion": "policy/v1",
        "kind": "Eviction",
        "metadata": {"name": name, "namespace": namespace},
    }
    path = f"/api/v1/namespaces/{namespace}/pods/{name}/eviction?dryRun=All"
    return kubectl(
        "create", "--raw", path, "-f", "-", f"--as={JOB}", stdin=json.dumps(body), check=False
    )


def _pods(*namespaces: str) -> dict[str, Any]:
    selector = {"namespaces": list(namespaces), "labelSelectors": {"app": "demo"}}
    return {"mode": "one", "selector": selector}


def _pod_chaos(namespace: str, *selects: str) -> str:
    return _create_chaos("PodChaos", namespace, {"action": "pod-kill", **_pods(*selects)})


def _network_chaos(namespace: str, **target: Any) -> str:
    spec = {"action": "partition", "direction": "both", **_pods(namespace), **target}
    return _create_chaos("NetworkChaos", namespace, spec)


def _stress_chaos(namespace: str, *selects: str) -> str:
    stressors = {"cpu": {"workers": 1, "load": 50}}
    spec = {"stressors": stressors, "containerNames": ["web"], **_pods(*selects)}
    return _create_chaos("StressChaos", namespace, spec)


def _create_chaos(kind: str, namespace: str, spec: dict[str, Any]) -> str:
    body = {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": kind,
        "metadata": {"name": "tremor-guard-check", "namespace": namespace},
        "spec": spec,
    }
    return kubectl(
        "create", "-f", "-", f"--as={JOB}", "--dry-run=server", stdin=json.dumps(body), check=False
    )


def _demo_pod() -> str:
    out = kubectl("-n", DEMO, "get", "pods", "-l", "app=demo", "-o", "json")
    return str(json.loads(out)["items"][0]["metadata"]["name"])


def test_faults_need_the_namespaces_label_even_where_rbac_allows_them(
    widened: str, demo_labelled: None
) -> None:
    for refused in (
        _delete_pod(UNLABELLED, widened),
        _evict_pod(UNLABELLED, widened),
        _pod_chaos(UNLABELLED, UNLABELLED),
    ):
        assert f"is not labelled {chaos_label()}" in refused

    assert "deleted" in _delete_pod(DEMO, _demo_pod())
    assert '"status":"Success"' in _evict_pod(DEMO, _demo_pod())
    assert "created" in _pod_chaos(DEMO, DEMO)


def _patch_deployment(
    namespace: str, name: str, patch: dict[str, Any], *extra: str, who: str = JOB
) -> str:
    return kubectl(
        "-n",
        namespace,
        "patch",
        "deployment",
        name,
        "--type=merge",
        "-p",
        json.dumps(patch),
        f"--as={who}",
        "--dry-run=server",
        *extra,
        check=False,
    )


def _scale(namespace: str, name: str, replicas: int, who: str = JOB) -> str:
    patch = {"spec": {"replicas": replicas}}
    return _patch_deployment(namespace, name, patch, "--subresource=scale", who=who)


def _annotate(value: str | None) -> dict[str, Any]:
    return {"spec": {"template": {"metadata": {"annotations": {RESTART_ANNOTATION: value}}}}}


NOW, LATER, EARLIER = "2026-06-01T00:00:00Z", "2026-06-02T00:00:00Z", "2026-05-01T00:00:00Z"


def test_lowering_replicas_needs_the_label_but_raising_them_never_does(
    widened: str, demo_labelled: None
) -> None:
    """Raising them is the undo, which must work even after consent is withdrawn."""
    assert "is not labelled" in _scale(UNLABELLED, "bystander", 0)
    assert "patched" in _scale(UNLABELLED, "bystander", 2)
    assert "patched" in _scale(DEMO, "demo", 1)
    # The runner only ever undoes.
    assert "only undoes" in _scale(DEMO, "demo", 1, who=RUNNER)
    assert "patched" in _scale(DEMO, "demo", 4, who=RUNNER)


def test_a_restart_needs_the_label_but_undoing_one_never_does(
    widened: str, demo_labelled: None
) -> None:
    assert "is not labelled" in _patch_deployment(UNLABELLED, "bystander", _annotate(NOW))
    assert "patched" in _patch_deployment(DEMO, "demo", _annotate(LATER))
    assert "only undoes" in _patch_deployment(DEMO, "demo", _annotate(LATER), who=RUNNER)
    kubectl("-n", UNLABELLED, "patch", "deployment", "bystander", "-p", json.dumps(_annotate(NOW)))
    try:
        for value in (None, EARLIER):
            for who in (JOB, RUNNER):
                out = _patch_deployment(UNLABELLED, "bystander", _annotate(value), who=who)
                assert "patched" in out, out
        assert "is not labelled" in _patch_deployment(UNLABELLED, "bystander", _annotate(LATER))
    finally:
        patch = json.dumps(_annotate(None))
        kubectl("-n", UNLABELLED, "patch", "deployment", "bystander", "-p", patch)


@pytest.mark.parametrize(
    "patch",
    [
        {"spec": {"replicas": 1}},
        {"spec": {"paused": True}},
        {"spec": {"template": {"metadata": {"labels": {"extra": "yes"}}}}},
        {"spec": {"template": {"metadata": {"annotations": {"extra": "yes"}}}}},
        {"spec": {"template": {"spec": {"serviceAccountName": "other"}}}},
        {"spec": {"template": {"spec": {"hostNetwork": True}}}},
        {"spec": {"strategy": {"type": "Recreate", "rollingUpdate": None}}},
        {"metadata": {"labels": {"extra": "yes"}}},
        {"metadata": {"annotations": {"extra": "yes"}}},
    ],
)
def test_the_right_to_restart_is_not_a_right_to_change_the_workload(
    demo_labelled: None, patch: dict[str, Any]
) -> None:
    for who in (JOB, RUNNER):
        out = _patch_deployment(DEMO, "demo", patch, who=who)
        assert "may change only the restart annotation" in out, out


def test_the_label_must_say_allowed(widened: str) -> None:
    kubectl("label", "namespace", UNLABELLED, chaos_label("=no"), "--overwrite")
    try:
        assert "is not labelled" in _delete_pod(UNLABELLED, widened)
    finally:
        kubectl("label", "namespace", UNLABELLED, chaos_label("-"))


def test_a_label_does_not_open_tremors_own_namespace(widened: str) -> None:
    kubectl("label", "namespace", NS, chaos_label(), "--overwrite")
    try:
        pods = json.loads(kubectl("-n", NS, "get", "pods", "-o", "json"))["items"]
        out = _delete_pod(NS, pods[0]["metadata"]["name"])
        assert "never injects faults in system namespaces" in out
    finally:
        kubectl("label", "namespace", NS, chaos_label("-"))


def test_a_chaos_mesh_object_cannot_reach_another_namespace(
    widened: str, demo_labelled: None
) -> None:
    for selects in ([UNLABELLED], [DEMO, UNLABELLED], []):
        assert "its own namespace only" in _pod_chaos(DEMO, *selects)


def test_pod_stress_is_held_to_its_own_labelled_namespace(
    widened: str, demo_labelled: None
) -> None:
    assert "created" in _stress_chaos(DEMO, DEMO)
    assert "is not labelled" in _stress_chaos(UNLABELLED, UNLABELLED)
    for selects in ([UNLABELLED], [DEMO, UNLABELLED], []):
        assert "its own namespace only" in _stress_chaos(DEMO, *selects)


def test_a_network_fault_cannot_reach_another_namespace_through_its_peer(
    widened: str, demo_labelled: None
) -> None:
    assert "created" in _network_chaos(DEMO)
    assert "created" in _network_chaos(DEMO, target=_pods(DEMO))
    assert "created" in _network_chaos(DEMO, externalTargets=["203.0.113.0/24"])
    assert "is not labelled" in _network_chaos(UNLABELLED)
    for selects in ([UNLABELLED], [DEMO, UNLABELLED], []):
        assert "its own namespace only" in _network_chaos(DEMO, target=_pods(*selects))
    by_name = {"mode": "all", "selector": {"pods": {UNLABELLED: [widened]}}}
    assert "its own namespace only" in _network_chaos(DEMO, target=by_name)


FAULT_ONLY: dict[str, Any] = {
    "targetRefs": [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": "shop"}],
    "mergeType": "StrategicMerge",
    "faultInjection": {"delay": {"fixedDelay": "500ms", "percentage": 100}},
}


def _traffic_policy(
    namespace: str, spec: dict[str, Any], *, owner: str = "tremor", name: str = "tremor-guard-check"
) -> str:
    return yaml.safe_dump(
        {
            "apiVersion": "gateway.envoyproxy.io/v1alpha1",
            "kind": "BackendTrafficPolicy",
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": {"app.kubernetes.io/managed-by": owner},
            },
            "spec": spec,
        }
    )


def test_an_envoy_gateway_policy_may_only_be_a_fault_on_one_route(
    widened: str, demo_labelled: None
) -> None:
    def create(namespace: str, spec: dict[str, Any], **kw: Any) -> str:
        body = _traffic_policy(namespace, spec, **kw)
        return kubectl(
            "create", "-f", "-", f"--as={JOB}", "--dry-run=server", stdin=body, check=False
        )

    (route,) = FAULT_ONLY["targetRefs"]
    assert "created" in create(DEMO, FAULT_ONLY)
    assert "is not labelled" in create(UNLABELLED, FAULT_ONLY)
    assert "labelled as its own" in create(DEMO, FAULT_ONLY, owner="somebody")
    assert "only inject a fault" in create(DEMO, {**FAULT_ONLY, "retry": {"numRetries": 9}})
    two = [route, {**route, "name": "other"}]
    for refs in (two, [{**route, "kind": "Gateway"}]):
        assert "exactly one route" in create(DEMO, {**FAULT_ONLY, "targetRefs": refs})
    unmerged = {k: v for k, v in FAULT_ONLY.items() if k != "mergeType"}
    assert "must be merged" in create(DEMO, unmerged)


def test_tremor_may_delete_its_own_envoy_gateway_policy_and_no_other(widened: str) -> None:
    """Undoing a fault never needs the label, so this runs where there is none."""
    everything = "---\n".join(
        _traffic_policy(UNLABELLED, FAULT_ONLY, owner=owner, name=name)
        for owner, name in (("tremor", "ours"), ("somebody", "theirs"))
    )
    kubectl("apply", "-f", "-", stdin=everything)

    def delete(name: str, who: str) -> str:
        what = f"backendtrafficpolicies.gateway.envoyproxy.io/{name}"
        return kubectl(
            "-n", UNLABELLED, "delete", what, f"--as={who}", "--dry-run=server", check=False
        )

    for who in (JOB, RUNNER):
        assert "deleted" in delete("ours", who)
        assert "labelled as its own" in delete("theirs", who)


VS = "virtualservices.networking.istio.io"
HTTP_FAULT = {"delay": {"fixedDelay": "500ms", "percentage": {"value": 50}}}


def _to(host: str, **more: Any) -> dict[str, Any]:
    return {"route": [{"destination": {"host": host}}], **more}


def _virtual_service(
    namespace: str, spec: dict[str, Any], *, name: str = "tremor-guard-check", owner: str = "tremor"
) -> str:
    return json.dumps(
        {
            "apiVersion": "networking.istio.io/v1",
            "kind": "VirtualService",
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": {"app.kubernetes.io/managed-by": owner},
            },
            "spec": spec,
        }
    )


def _create_virtual_service(
    namespace: str, spec: dict[str, Any], *, who: str = JOB, owner: str = "tremor"
) -> str:
    body = _virtual_service(namespace, spec, owner=owner)
    return kubectl("create", "-f", "-", f"--as={who}", "--dry-run=server", stdin=body, check=False)


def test_a_new_virtual_service_sends_one_service_to_itself(
    widened: str, demo_labelled: None
) -> None:
    ours: dict[str, Any] = {"hosts": ["demo"], "http": [_to("demo", fault=HTTP_FAULT)]}
    assert "created" in _create_virtual_service(DEMO, ours)
    assert "is not labelled" in _create_virtual_service(UNLABELLED, ours)
    assert "only undoes" in _create_virtual_service(DEMO, ours, who=RUNNER)
    assert "labelled as its own" in _create_virtual_service(DEMO, ours, owner="somebody")
    route = ours["http"][0]
    for change in (
        {"http": [_to("elsewhere", fault=HTTP_FAULT)]},
        {"http": [{**route, "mirror": {"host": "elsewhere"}}]},
        {"http": [route, route]},
        {"http": [{"fault": HTTP_FAULT, "redirect": {"uri": "/"}}]},
        {"hosts": ["demo", "elsewhere"]},
        {"hosts": ["*"]},
        {"hosts": ["elsewhere"]},
        {"hosts": ["demo.other.svc.cluster.local"]},
        {"gateways": ["edge"]},
        {"tcp": [{"route": [{"destination": {"host": "elsewhere"}}]}]},
    ):
        out = _create_virtual_service(DEMO, {**ours, **change})
        assert "send one Service's requests to that Service" in out, (change, out)


@pytest.fixture
def teams_routing(widened: str) -> Iterator[dict[str, Any]]:
    """Somebody else's VirtualService in both namespaces, big enough to test the policy's
    cost limit. Yields its spec."""
    spec = {
        "hosts": ["demo"],
        "http": [
            {"match": [{"uri": {"prefix": f"/{n}"}}], "timeout": "3s", **_to("demo")}
            for n in range(40)
        ],
    }
    for ns in (DEMO, UNLABELLED):
        body = _virtual_service(ns, spec, name="team", owner="flux")
        kubectl("apply", "-f", "-", stdin=body)
    yield spec
    for ns in (DEMO, UNLABELLED):
        kubectl("-n", ns, "delete", VS, "team", "--ignore-not-found")


def _change_routing(namespace: str, patch: Any, *, who: str = JOB) -> str:
    kind = "json" if isinstance(patch, list) else "merge"
    args = ["-n", namespace, "patch", VS, "team", f"--type={kind}", "-p", json.dumps(patch)]
    return kubectl(*args, f"--as={who}", "--dry-run=server", check=False)


def test_only_the_faults_of_existing_routing_may_change(
    teams_routing: dict[str, Any], demo_labelled: None
) -> None:
    routes = teams_routing["http"]
    faulted = {"spec": {"http": [{**r, "fault": HTTP_FAULT} for r in routes]}}
    out = _change_routing(DEMO, faulted)
    assert "patched" in out, out
    assert "is not labelled" in _change_routing(UNLABELLED, faulted)
    assert "only undoes" in _change_routing(DEMO, faulted, who=RUNNER)
    first = "/spec/http/0"
    for patch in (
        {"spec": {"http": routes[:-1]}},
        {"spec": {"http": [routes[1], routes[0], *routes[2:]]}},
        {"spec": {"http": None}},
        {"spec": {"hosts": ["elsewhere"]}},
        {"spec": {"gateways": ["edge"]}},
        [{"op": "replace", "path": f"{first}/timeout", "value": "30s"}],
        [{"op": "remove", "path": f"{first}/timeout"}],
        [{"op": "add", "path": f"{first}/retries", "value": {"attempts": 9}}],
        [{"op": "replace", "path": f"{first}/route/0/destination/host", "value": "elsewhere"}],
        {"metadata": {"labels": {"app.kubernetes.io/managed-by": "tremor"}}},
        {"metadata": {"annotations": {"extra": "yes"}}},
    ):
        for who in (JOB, RUNNER):
            out = _change_routing(DEMO, patch, who=who)
            assert "may change only the faults" in out, (patch, out)


def test_taking_a_fault_out_never_needs_the_label(teams_routing: dict[str, Any]) -> None:
    """It is the undo, which must work even after consent is withdrawn."""
    routes = teams_routing["http"]
    faulted = [{**r, "fault": HTTP_FAULT} for r in routes]
    patch = json.dumps({"spec": {"http": faulted}})
    kubectl("-n", UNLABELLED, "patch", VS, "team", "--type=merge", "-p", patch)
    for back in (routes, [*routes[:20], *faulted[20:]]):
        for who in (JOB, RUNNER):
            out = _change_routing(UNLABELLED, {"spec": {"http": back}}, who=who)
            assert "patched" in out, out
    stronger = [{**r, "fault": {"abort": {"httpStatus": 503}}} for r in routes]
    assert "is not labelled" in _change_routing(UNLABELLED, {"spec": {"http": stronger}})


def test_tremor_may_delete_its_own_virtual_service_and_no_other(
    teams_routing: dict[str, Any],
) -> None:
    body = _virtual_service(UNLABELLED, teams_routing, name="ours")
    kubectl("apply", "-f", "-", stdin=body)

    def delete(name: str, who: str) -> str:
        args = ["-n", UNLABELLED, "delete", VS, name, f"--as={who}", "--dry-run=server"]
        return kubectl(*args, check=False)

    try:
        for who in (JOB, RUNNER):
            assert "deletes only the VirtualServices it created" in delete("team", who)
            assert "deleted" in delete("ours", who)
    finally:
        kubectl("-n", UNLABELLED, "delete", VS, "ours")


LITMUS_NS = "litmus"


def _litmus_body(spec: dict[str, Any], **metadata: Any) -> str:
    owner = {"app.kubernetes.io/managed-by": "tremor"}
    meta = {"name": "tremor-guard-check", "namespace": LITMUS_NS, "labels": owner, **metadata}
    body = {"apiVersion": "litmuschaos.io/v1alpha1", "kind": "ChaosEngine", "metadata": meta}
    return json.dumps({**body, "spec": spec})


def _litmus_spec() -> dict[str, Any]:
    """What the engine asks for, taken from the engine itself."""
    from tremor.engines.litmus_faults import destinations, litmus_fault
    from tremor.schema import experiment_from_document

    experiment = experiment_from_document(to_flat(yaml.safe_load(LATENCY.read_text("utf-8"))))
    fault = litmus_fault(experiment, container="web", seconds=900)
    env = {**fault.env, "DESTINATION_IPS": destinations(["10.0.0.0/8", "192.0.2.1:6443"])}
    settings = [{"name": name, "value": value} for name, value in env.items()]
    return {
        "engineState": "active",
        "chaosServiceAccount": "tremor-litmus",
        "terminationGracePeriodSeconds": 30,
        "jobCleanUpPolicy": "delete",
        "defaultHealthCheck": False,
        "selectors": {"pods": [{"namespace": DEMO, "names": "demo-1,demo-2"}]},
        "experiments": [{"name": fault.experiment, "spec": {"components": {"env": settings}}}],
    }


def _create_litmus(spec: dict[str, Any], *, who: str = JOB, **metadata: Any) -> str:
    args = ["create", "-f", "-", f"--as={who}", "--dry-run=server"]
    return kubectl(*args, stdin=_litmus_body(spec, **metadata), check=False)


def test_a_chaos_engine_may_only_be_a_known_fault_on_named_pods(
    widened: str, demo_labelled: None
) -> None:
    ours = _litmus_spec()
    out = _create_litmus(ours)
    assert "created" in out, out
    assert "only undoes" in _create_litmus(ours, who=RUNNER)
    assert "labelled as its own" in _create_litmus(ours, labels={"team": "shop"})
    assert "the tool config names" in _create_litmus(ours, namespace=DEMO)

    (experiment,) = ours["experiments"]
    components = experiment["spec"]["components"]

    def setting(name: str, value: Any, key: str = "value") -> dict[str, Any]:
        env = [e for e in components["env"] if e["name"] != name] + [{"name": name, key: value}]
        return {"experiments": [{**experiment, "spec": {"components": {"env": env}}}]}

    pods = ours["selectors"]["pods"]
    workload = {"namespace": DEMO, "kind": "deployment", "names": "demo"}
    secret = {"secretKeyRef": {"name": "s", "key": "k"}}
    for change, message in (
        ({"selectors": {"pods": [{"namespace": UNLABELLED, "names": "x"}]}}, "must name its pods"),
        ({"selectors": {"pods": [{"namespace": DEMO, "names": ""}]}}, "must name its pods"),
        ({"selectors": {"pods": [*pods, *pods]}}, "must name its pods"),
        ({"selectors": {"workloads": [workload]}}, "must name its pods"),
        ({"selectors": None}, "must name its pods"),
        ({"appinfo": {"appns": UNLABELLED}}, "may only name an experiment"),
        ({"components": {"runner": {"image": "evil"}}}, "may only name an experiment"),
        ({"chaosServiceAccount": "default"}, "must use the service account"),
        ({"terminationGracePeriodSeconds": None}, "time to revert"),
        ({"experiments": [experiment, experiment]}, "one experiment it knows"),
        ({"experiments": [{**experiment, "name": "node-drain"}]}, "one experiment it knows"),
        (
            {
                "experiments": [
                    {
                        **experiment,
                        "spec": {"components": {**components, "experimentImage": "evil"}},
                    }
                ]
            },
            "one experiment it knows",
        ),
        (setting("LIB_IMAGE", "evil"), "unknown or does not look like one"),
        (setting("NETWORK_LATENCY", "1; reboot"), "unknown or does not look like one"),
        (setting("NETWORK_LATENCY", "1\nreboot"), "unknown or does not look like one"),
        (setting("DESTINATION_IPS", "$(reboot)"), "unknown or does not look like one"),
        (setting("DESTINATION_HOSTS", "example.com"), "unknown or does not look like one"),
        (setting("NODE_LABEL", "a=b"), "unknown or does not look like one"),
        (setting("TARGET_CONTAINER", secret, "valueFrom"), "unknown or does not look like one"),
    ):
        spec = {k: v for k, v in {**ours, **change}.items() if v is not None}
        out = _create_litmus(spec)
        assert message in out, (change, out)


def test_a_chaos_engine_needs_the_label_of_the_namespace_it_hits(widened: str) -> None:
    kubectl("label", "namespace", DEMO, f"{label_prefix()}/chaos-", "--overwrite")
    try:
        # The policy sees the namespace through a watch, a moment later.
        def refused() -> str:
            out = _create_litmus(_litmus_spec())
            assert f"is not labelled {chaos_label()}" in out, out
            return out

        _retry(refused)
    finally:
        kubectl("label", "namespace", DEMO, chaos_label(), "--overwrite")

    def allowed() -> str:
        out = _create_litmus(_litmus_spec())
        assert "created" in out, out
        return out

    _retry(allowed)


def test_tremor_may_delete_its_own_chaos_engine_and_change_none(widened: str) -> None:
    ours, theirs = "tremor-guard-ours", "team"
    kubectl("create", "-f", "-", stdin=_litmus_body(_litmus_spec(), name=ours))
    kubectl("create", "-f", "-", stdin=_litmus_body(_litmus_spec(), name=theirs, labels={}))
    result = {"apiVersion": "litmuschaos.io/v1alpha1", "kind": "ChaosResult", "spec": {}}
    for name in (ours, theirs):
        meta = {"name": f"{name}-pod-cpu-hog", "namespace": LITMUS_NS}
        kubectl("create", "-f", "-", stdin=json.dumps({**result, "metadata": meta}))

    def as_tremor(who: str, *args: str) -> str:
        return kubectl("-n", LITMUS_NS, *args, f"--as={who}", "--dry-run=server", check=False)

    engines, results = "chaosengines.litmuschaos.io", "chaosresults.litmuschaos.io"
    try:
        for who in (JOB, RUNNER):
            assert "deleted" in as_tremor(who, "delete", engines, ours)
            assert "deleted" in as_tremor(who, "delete", results, f"{ours}-pod-cpu-hog")
            assert "labelled as its own" in as_tremor(who, "delete", engines, theirs)
            assert "labelled as its own" in as_tremor(
                who, "delete", results, f"{theirs}-pod-cpu-hog"
            )
            patch = ["--type=merge", "-p", '{"spec":{"engineState":"stop"}}']
            out = as_tremor(who, "patch", engines, ours, *patch)
            assert "only creates and deletes" in out, out
    finally:
        kubectl("-n", LITMUS_NS, "delete", engines, ours, theirs)
        names = [f"{name}-pod-cpu-hog" for name in (ours, theirs)]
        kubectl("-n", LITMUS_NS, "delete", results, *names)


@pytest.fixture
def tcp_unlabelled() -> Iterator[None]:
    kubectl("label", "namespace", TCP, chaos_label("-"))
    yield
    kubectl("label", "namespace", TCP, chaos_label("-"))


def _toxiproxy(method: str, path: str, *, who: str = JOB, port: int = 8474) -> str:
    """Call Toxiproxy's API as one of Tremor's accounts. The label must not be cached."""
    pods = ["get", "pods", "-l", "app=toxiproxy", "-o", "jsonpath={.items[0].metadata.name}"]
    raw = f"/api/v1/namespaces/{TCP}/pods/{kubectl('-n', TCP, *pods)}:{port}/proxy{path}"
    body = ["-f", "-"] if method == "create" else []
    return kubectl(method, "--raw", raw, *body, f"--as={who}", stdin="{}", check=False)


def test_tremor_uses_only_its_part_of_toxiproxys_api(tcp_unlabelled: None) -> None:
    unlabelled = f"is not labelled {chaos_label()}"
    assert unlabelled in _toxiproxy("get", "/version")
    assert unlabelled in _toxiproxy("create", "/proxies/shop/toxics")
    # The undo never needs the label. There is no such toxic, so it gets as far as a 404.
    own = "/proxies/shop/toxics/tremor-guard-check"
    for who in (JOB, RUNNER):
        assert "NotFound" in _toxiproxy("delete", own, who=who)

    kubectl("label", "namespace", TCP, chaos_label())
    version = _retry(lambda: _allowed(_toxiproxy("get", "/version")))
    assert "2.13" in version
    assert _toxiproxy("get", "/proxies/shop/toxics").strip() == "[]"
    refused = "only to list and add toxics and to delete its own"
    for method, path in (
        ("create", "/reset"),
        ("get", "/proxies"),
        ("create", "/proxies/shop"),
        ("delete", "/proxies/shop"),
        ("delete", "/proxies/shop/toxics/theirs"),
        ("get", ""),
        ("get", "/metrics"),
    ):
        assert refused in _toxiproxy(method, path), (method, path)


def _allowed(out: str) -> str:
    assert "denied request" not in out, out
    return out


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"automountServiceAccountToken": True}, "mounts no token"),
        ({"serviceAccountName": "tremor-runner"}, "uses the Job service account"),
        ({"volumes": [{"name": "s", "secret": {"secretName": "s"}}]}, "no values, Secrets"),
        ({"containers": {"args": ["run-resource", "x"]}}, "runs tremor toxic-timer"),
        ({"initContainers": {"args": ["run-resource", "x"]}}, "runs tremor toxic-timer"),
        ({"containers": {"command": ["python"]}}, "runs tremor toxic-timer"),
        ({"containers": {"image": "example.test/other:1"}}, "uses the image"),
        ({"containers": {"envFrom": [{"secretRef": {"name": "s"}}]}}, "no values, Secrets"),
    ],
)
def test_a_run_can_start_its_timer_and_no_other_job(change: dict[str, Any], message: str) -> None:
    from tremor.toxic_timer import timer_job

    now = datetime.now(timezone.utc)
    body = timer_job(
        name="tremor-guard-check",
        namespace=NS,
        image="localhost/tremor-runner:ci",
        service_account="tremor-job",
        labels={},
        seconds=60,
        until=now + timedelta(seconds=60),
        proxy="shop",
        toxic="tremor-guard-check",
        apis=["http://10.0.0.1:8474"],
    )
    assert "created" in _create_job(body, who=JOB)
    assert "denied request" in _create_job(body, who=RUNNER)
    pod = body["spec"]["template"]["spec"]
    for key, value in change.items():
        if key in ("containers", "initContainers"):
            pod[key][0].update(value)
        else:
            pod[key] = value
    assert message in _create_job(body, who=JOB)


def test_other_users_are_not_affected(widened: str) -> None:
    out = kubectl("-n", UNLABELLED, "delete", "pod", widened, "--dry-run=server")
    assert "deleted" in out


def _run_job(**pod: Any) -> dict[str, Any]:
    """A run Job as the runner builds it, for this install, with ``pod`` merged in."""
    from tremor.controller import RunnerContext, build_job
    from tremor.schema import experiment_from_document
    from tremor.toolconfig import ToolConfig

    experiment = yaml.safe_load((HERE / "demo-in-cluster.yaml").read_text(encoding="utf-8"))
    experiment["apiVersion"] = api_version()
    experiment["metadata"]["uid"] = "00000000-0000-0000-0000-000000000000"
    config = yaml.safe_load(
        json.loads(kubectl("-n", NS, "get", "configmap", "tremor-config", "-o", "json"))["data"][
            "config.yaml"
        ]
    )
    deploy = json.loads(kubectl("-n", NS, "get", "deploy", "tremor-runner", "-o", "json"))
    env = deploy["spec"]["template"]["spec"]["containers"][0]["env"]
    image = next(e["value"] for e in env if e["name"] == "TREMOR_RUNNER_IMAGE")
    body = build_job(
        experiment,
        experiment_from_document(experiment),
        {"metadata": {"name": "guard-check"}},
        RunnerContext(namespace=NS, config=ToolConfig.model_validate(config), holder="test"),
        job_name="tremor-guard-check",
        image=image,
        key="test",
    )
    container = pod.pop("container", {})
    body["spec"]["template"]["spec"].update(pod)
    body["spec"]["template"]["spec"]["containers"][0].update(container)
    return body


def _create_job(body: dict[str, Any], *, who: str = RUNNER) -> str:
    return kubectl(
        "create",
        "-f",
        "-",
        f"--as={who}",
        "--dry-run=server",
        stdin=json.dumps(body),
        check=False,
    )


SCRATCH = {"name": "tmp", "emptyDir": {}}
REPORTS = {"name": "reports", "persistentVolumeClaim": {"claimName": "tremor-reports"}}


def test_the_runner_can_create_the_job_it_builds() -> None:
    """With the reports volume the values configure, as the controller adds it."""
    volumes = _run_job()["spec"]["template"]["spec"]["volumes"]
    assert REPORTS in volumes
    assert "created" in _create_job(_run_job())


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"container": {"image": "docker.io/library/busybox"}}, "uses the image"),
        ({"container": {"command": ["sh"]}}, "runs tremor run-resource"),
        ({"container": {"args": ["recover"]}}, "runs tremor run-resource"),
        ({"container": {"args": []}}, "runs tremor run-resource"),
        ({"serviceAccountName": "default"}, "Job service account"),
        (
            {"volumes": [{"name": "config", "secret": {"secretName": "other"}}, SCRATCH, REPORTS]},
            "mounts only the tool config",
        ),
        (
            {"volumes": [{"name": "config", "configMap": {"name": "forged"}}, SCRATCH, REPORTS]},
            "mounts only the tool config",
        ),
        (
            {
                "volumes": [
                    {"name": "config", "configMap": {"name": "tremor-config"}},
                    SCRATCH,
                    {"name": "reports", "persistentVolumeClaim": {"claimName": "someone-elses"}},
                ]
            },
            "mounts only the tool config",
        ),
        (
            {"container": {"env": [{"name": "TREMOR_CONFIG", "value": "/etc/forged.yaml"}]}},
            "reads the mounted tool config",
        ),
        (
            {
                "container": {
                    "env": [
                        {
                            "name": "X",
                            "valueFrom": {"secretKeyRef": {"name": "other", "key": "k"}},
                        }
                    ]
                }
            },
            "reads the mounted tool config",
        ),
        (
            {"container": {"envFrom": [{"secretRef": {"name": "other"}}]}},
            "only the configured credentials",
        ),
        (
            {"initContainers": [{"name": "i", "image": "docker.io/library/busybox"}]},
            "exactly one container",
        ),
    ],
)
def test_the_runner_cannot_create_any_other_job(change: dict[str, Any], message: str) -> None:
    out = _create_job(_run_job(**change))
    assert "job-guard" in out, out
    assert message in out, out


def _recovery_job(**pod: Any) -> dict[str, Any]:
    """The Job in which the Go runner has left-over faults undone."""
    args = ["recover", "--ledger-namespace", NS, "--by", "tremor-runner"]
    container = {"args": args, **pod.pop("container", {})}
    volumes = [{"name": "config", "configMap": {"name": "tremor-config"}}, SCRATCH]
    mounts = _run_job()["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    container.setdefault("volumeMounts", [m for m in mounts if m["name"] != "reports"])
    return _run_job(
        **{"serviceAccountName": "tremor-runner", "volumes": volumes, "container": container, **pod}
    )


def test_only_the_go_runner_may_create_a_recovery_job() -> None:
    out = _create_job(_recovery_job())
    assert ("created" in out) is GO_RUNNER, out


@pytest.mark.skipif(not GO_RUNNER, reason="the Python runner recovers by itself")
@pytest.mark.parametrize(
    ("change", "message"),
    [
        # The runner's account may undo faults, so it runs nothing but this.
        ({"container": {"args": ["recover", "--force", "--run-id", "x"]}}, "runs tremor recover"),
        ({"container": {"args": ["run-resource", "demo"]}}, "runs tremor recover"),
        ({"container": {"image": "docker.io/library/busybox"}}, "uses the image"),
        ({"container": {"envFrom": [{"secretRef": {"name": "any"}}]}}, "Secret"),
        # The Job account may inject faults, and has nothing to recover.
        ({"serviceAccountName": "tremor-job"}, "runs tremor run-resource"),
    ],
)
def test_a_recovery_job_can_be_nothing_else(change: dict[str, Any], message: str) -> None:
    out = _create_job(_recovery_job(**change))
    assert "job-guard" in out, out
    assert message in out, out


def test_a_fault_that_a_dead_run_left_is_undone() -> None:
    """The runner finds it when it starts to lead: here, after its pods were replaced."""
    from tremor.engines.base import UndoAction
    from tremor.ledger import LedgerEntry

    def deployment() -> dict[str, Any]:
        found: dict[str, Any] = json.loads(kubectl("-n", DEMO, "get", "deploy/demo", "-o", "json"))
        return found

    before = deployment()
    replicas = before["spec"]["replicas"]
    assert replicas > 1
    died = datetime.now(timezone.utc) - timedelta(minutes=10)
    entry = LedgerEntry(
        run_id="deadrun",
        experiment="gone",
        engine="kubernetes",
        fault_type="scale-down",
        holder="pod/gone",
        opened_at=died,
        expires_at=died + timedelta(minutes=5),
        actions=[
            UndoAction(
                kind="restore-replicas",
                label=f"scale deployment/demo back to {replicas} replicas",
                manual=f"kubectl -n {DEMO} scale deployment/demo --replicas={replicas}",
                params={
                    "namespace": DEMO,
                    "kind": "Deployment",
                    "name": "demo",
                    "uid": before["metadata"]["uid"],
                    "replicas": str(replicas),
                    "replicasDuring": "1",
                },
            )
        ],
    )
    store = cli.build_ledger_store(CONTEXT, NS)
    store.create(entry)
    try:
        kubectl("-n", DEMO, "scale", "deploy/demo", "--replicas=1")
        store.heartbeat(entry.run_id, died)
        kubectl("-n", NS, "rollout", "restart", "deploy/tremor-runner")
        deadline = time.monotonic() + 180
        while deployment()["spec"]["replicas"] != replicas:
            state = kubectl("-n", NS, "get", "jobs,pods,configmaps", "-o", "wide")
            assert time.monotonic() < deadline, f"{state}\n{_runner_logs()}"
            time.sleep(2)
    finally:
        kubectl("-n", DEMO, "scale", "deploy/demo", f"--replicas={replicas}")
        kubectl("-n", NS, "rollout", "status", "deploy/tremor-runner", "--timeout=180s")
    # The runner carries on once the fault is out of the way.
    while "tremor-fault-deadrun" in _open_entries():
        assert time.monotonic() < deadline, _runner_logs()
        time.sleep(2)
    jobs = kubectl("-n", NS, "get", "jobs", "-l", "app.kubernetes.io/component=recover", "-o=name")
    assert ("tremor-recover-" in jobs) is GO_RUNNER
    kubectl("-n", DEMO, "rollout", "status", "deploy/demo", "--timeout=120s")


def _open_entries() -> str:
    return "\n".join(
        f"tremor-fault-{s.entry.run_id}"
        for s in cli.build_ledger_store(CONTEXT, NS).list()
        if s.entry.state.value != "recovered"
    )


def _runner_logs() -> str:
    runner = "app.kubernetes.io/component in (runner,recover)"
    return kubectl("-n", NS, "logs", "-l", runner, "--tail=100", "--prefix", check=False)


def test_tremor_accounts_cannot_change_the_kill_switch() -> None:
    cm = yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": KILL_SWITCH_NAME, "namespace": NS},
        }
    )
    for who in (RUNNER, JOB):
        out = kubectl("create", "-f", "-", f"--as={who}", "--dry-run=server", stdin=cm, check=False)
        assert "may not change the kill switch" in out, out
    kubectl("create", "-f", "-", stdin=cm)
    try:
        for who in (RUNNER, JOB):
            assert can_i(who, "get", f"configmaps/{KILL_SWITCH_NAME}", NS)
            out = kubectl(
                "-n",
                NS,
                "delete",
                "configmap",
                KILL_SWITCH_NAME,
                f"--as={who}",
                "--dry-run=server",
                check=False,
            )
            assert "may not change the kill switch" in out, out
    finally:
        kubectl("-n", NS, "delete", "configmap", KILL_SWITCH_NAME)


# --- real runs ------------------------------------------------------------------------


def _approval_status(name: str) -> dict[str, Any]:
    out = kubectl("-n", NS, "get", f"{APPROVAL_PLURAL}.{api_group()}", name, "-o", "json")
    status: dict[str, Any] = json.loads(out).get("status") or {}
    return status


@pytest.fixture
def reports_reader() -> dict[str, Any]:
    """A pod that can read the volume that `make helm-up` made the claim for."""
    return dict(yaml.safe_load((HERE / "reports.yaml").read_text(encoding="utf-8")))


def _read_stored_report(location: str, reader: dict[str, Any]) -> dict[str, Any]:
    """Read ``report.json`` from the volume in a pod of its own, not the Job's."""
    path = location.removeprefix("pvc/tremor-reports/")
    reader["spec"]["containers"][0]["args"].append(f"/reports/{path}/report.json")
    kubectl("-n", NS, "delete", "pod", "reports-reader", "--ignore-not-found")
    kubectl("-n", NS, "apply", "-f", "-", stdin=yaml.safe_dump(reader))
    kubectl(
        "-n",
        NS,
        "wait",
        "pod/reports-reader",
        "--for=jsonpath={.status.phase}=Succeeded",
        "--timeout=120s",
    )
    report: dict[str, Any] = json.loads(kubectl("-n", NS, "logs", "reports-reader"))
    return report


@contextlib.contextmanager
def _port_forward(target: str = "deploy/tremor-console", port: int = 8765) -> Iterator[str]:
    """The only way in to the console, as a user takes it. Yields its address."""
    command = ["kubectl", "--context", CONTEXT, "-n", NS, "port-forward"]
    with subprocess.Popen(  # noqa: S603
        [*command, target, f":{port}"], stdout=subprocess.PIPE, text=True
    ) as forward:
        try:
            assert forward.stdout is not None
            line = forward.stdout.readline()  # Forwarding from 127.0.0.1:41234 -> 8765
            assert "Forwarding from" in line, line
            yield f"http://{line.split()[2]}"
        finally:
            forward.terminate()


def _check_mcp(run: str) -> None:
    """An incident tool's view: over TLS that it verifies, with the token, reports only."""
    kubectl("-n", NS, "rollout", "status", "deploy/tremor-mcp", "--timeout=120s")
    name = f"tremor-mcp.{NS}.svc"
    context = ssl.create_default_context(cafile=str(MCP_CERT))

    with _port_forward("service/tremor-mcp", 443) as base:
        address = ("127.0.0.1", int(base.rsplit(":", 1)[1]))

        def post(
            message: dict[str, Any], session: str | None = None, token: str | None = None
        ) -> tuple[int, str | None, Any]:
            bearer = token or MCP_TOKEN.read_text(encoding="utf-8").strip()
            headers = {
                "Authorization": f"Bearer {bearer}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if session:
                headers["Mcp-Session-Id"] = session
            connection = http.client.HTTPSConnection(name, timeout=30, context=context)
            plain = socket.create_connection(address, timeout=30)
            connection.sock = context.wrap_socket(plain, server_hostname=name)
            with contextlib.closing(connection):
                body = json.dumps({"jsonrpc": "2.0", "id": 1, **message})
                connection.request("POST", "/mcp", body, headers)
                answer = connection.getresponse()
                return answer.status, answer.getheader("Mcp-Session-Id"), json.load(answer)

        hello = {"method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        assert post(hello, token="x" * 32)[0] == 401
        status, session, _ = post(hello)
        assert status == 200
        tools = post({"method": "tools/list"}, session)[2]["result"]["tools"]
        assert {t["name"] for t in tools} == {"list_runs", "list_findings", "get_report"}

        experiment, stored = run.split("/")
        call = {"name": "list_runs", "arguments": {"experiment": experiment, "outcome": "held"}}
        deadline = time.monotonic() + 60
        while True:
            result = post({"method": "tools/call", "params": call}, session)[2]["result"]
            text = result["content"][0]["text"]
            assert result["isError"] is False, text
            if stored in {r["run"] for r in json.loads(text)["runs"]}:
                break
            assert time.monotonic() < deadline, text
            time.sleep(2)


def _check_console(run: str, report: dict[str, Any]) -> None:
    """The console pod serves the page, the run and its PDF, from the image's own files."""
    kubectl("-n", NS, "rollout", "status", "deploy/tremor-console", "--timeout=120s")

    def read(url: str) -> bytes:
        with urllib.request.urlopen(url, timeout=30) as answer:  # noqa: S310
            return bytes(answer.read())

    with _port_forward() as base:
        page = read(f"{base}/").decode()
        assert "Tremor console" in page
        (script,) = re.findall(r'src="\./(assets/[^"]+\.js)"', page)
        assert len(read(f"{base}/{script}")) > 100_000

        # The list is read again after a short while, so allow for one old answer.
        deadline = time.monotonic() + 60
        while run not in {r["id"] for r in json.loads(read(f"{base}/api/v1/runs"))["runs"]}:
            assert time.monotonic() < deadline, f"{run} is not listed"
            time.sleep(2)
        detail = json.loads(read(f"{base}/api/v1/runs/{run}"))
        assert detail["report"] == report
        assert detail["summary"]["outcome"] == "held"
        assert read(f"{base}/api/v1/runs/{run}/report.pdf").startswith(b"%PDF-")


def _start(tmp_path: Path, duration: str | None = None, *, signed: bool = True, **spec: Any) -> str:
    """Apply the demo experiment and approve it. Returns the approval's name."""
    experiment = yaml.safe_load((HERE / "demo-in-cluster.yaml").read_text(encoding="utf-8"))
    experiment["apiVersion"] = api_version()
    if duration is not None:
        experiment["spec"]["duration"] = duration
    experiment["spec"].update(spec)
    experiment["spec"] = {k: v for k, v in experiment["spec"].items() if v is not None}
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(experiment), encoding="utf-8")
    kubectl("apply", "-f", str(path))
    return _approve(path, signed=signed)


def _approve(path: Path, *extra: str, signed: bool = True) -> str:
    name = f"demo-in-cluster-ci-{time.time_ns()}"
    args = ["approve", str(path), "--as-resource", "--by", "ci", *extra]
    if signed:
        args += ["--sign-with", str(APPROVER_KEY)]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main([*args, "--approval-name", name, "--namespace", NS])
    assert code == 0
    kubectl("apply", "-f", "-", stdin=buf.getvalue())
    return name


def _wait_for(name: str, phases: set[str], seconds: int = 300) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status = _approval_status(name)
        if status.get("phase") in phases:
            return status
        time.sleep(2)
    raise AssertionError(f"{name} never reached {phases}: {status}\n{_logs(status.get('job'))}")


def _logs(job: str | None) -> str:
    return kubectl("-n", NS, "logs", f"job/{job}", "--tail=80", check=False) if job else ""


FINISHED = {"Completed", "Failed", "Refused"}


def _poll_verdict(query: str = "", *, token: bool = True, by: str = "fragile") -> tuple[int, str]:
    """Poll the endpoint from another namespace, through its Service and network policy.

    Returns the status code and the verdict, or an empty verdict where there is none.
    """
    url = f"http://tremor-verdict.{NS}.svc.cluster.local/verdict/demo-in-cluster{query}"
    bearer = VERDICT_TOKEN.read_text(encoding="utf-8").strip()
    # BusyBox wget prints the headers with -S, and no body for an error status.
    command = ["wget", "-S", "-T", "5", "-O", "-"]
    if token:
        command += ["--header", f"Authorization: Bearer {bearer}"]
    out = kubectl("-n", DEMO, "exec", f"deploy/{by}", "--", *command, url, check=False)
    code = re.search(r"HTTP/1\.[01] (\d{3})", out)
    assert code is not None, out.replace(bearer, "TOKEN")
    verdict = re.search(r'"verdict": "([a-z]+)"', out)
    return int(code[1]), verdict[1] if verdict else ""


def _run_events(run_id: str, namespace: str = DEMO) -> dict[str, dict[str, Any]]:
    """The Events a run wrote in its target's namespace, by reason."""
    out = kubectl(
        "-n", namespace, "get", "events", "--field-selector", "source=tremor", "-o", "json"
    )
    return {e["reason"]: e for e in json.loads(out)["items"] if run_id in e["message"]}


def _runner_metrics() -> str:
    """Every replica's metrics, through a port-forward, which no NetworkPolicy blocks."""
    selector = "app.kubernetes.io/name=tremor,app.kubernetes.io/component=runner"
    pods = kubectl("-n", NS, "get", "pods", "-l", selector, "-o", "name").split()
    assert pods
    text = ""
    for pod in pods:
        forward = subprocess.Popen(  # noqa: S603
            ["kubectl", "--context", CONTEXT, "-n", NS, "port-forward", pod, ":metrics"],  # noqa: S607
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert forward.stdout is not None
            line = forward.stdout.readline()  # Forwarding from 127.0.0.1:PORT -> 9464
            port = line.split("127.0.0.1:")[1].split()[0]
            url = f"http://127.0.0.1:{port}/metrics"
            with urllib.request.urlopen(url, timeout=10) as resp:
                text += resp.read().decode("utf-8")
        finally:
            forward.terminate()
            forward.wait()
    return text


def test_a_run_in_an_unlabelled_namespace_changes_nothing(
    tmp_path: Path, reports_reader: dict[str, Any]
) -> None:
    kubectl("label", "namespace", DEMO, chaos_label("-"))
    before = kubectl("-n", DEMO, "get", "pods", "-l", "app=demo", "-o", "name")
    name = _start(tmp_path)
    status = _wait_for(name, FINISHED)
    assert status.get("runStatus") == "failed", f"{status}\n{_logs(status.get('job'))}"
    assert "is not labelled" in status["message"]
    assert kubectl("-n", DEMO, "get", "pods", "-l", "app=demo", "-o", "name") == before


def test_an_approval_nobody_signed_is_refused(tmp_path: Path, demo_labelled: None) -> None:
    """A name alone is a claim that anyone who can create the resource could make."""
    status = _wait_for(_start(tmp_path, signed=False), FINISHED)
    assert status["phase"] == "Refused", status
    assert "job" not in status, status


def test_a_basic_run_with_only_the_charts_permissions(
    tmp_path: Path, demo_labelled: None, reports_reader: dict[str, Any]
) -> None:
    """Experiment and approval in, Job out, the demo pod deleted and the run held.

    The full report is still readable from the volume once the Job and its pod are gone.
    """
    demo = yaml.safe_load((HERE / "demo-in-cluster.yaml").read_text(encoding="utf-8"))
    steady = demo["spec"]["steadyState"]
    example = yaml.safe_load(KUBERNETES_PROBES.read_text(encoding="utf-8"))
    steady["probes"] += example["spec"]["steadyState"]["probes"]
    name = _start(tmp_path, steadyState=steady)
    assert _poll_verdict(token=False) == (401, "")
    polled = set()
    while _approval_status(name).get("phase") not in FINISHED:
        polled.add(_poll_verdict(f"?approval={name}"))
        time.sleep(1)
    status = _wait_for(name, FINISHED)
    job = status.get("job")
    detail = f"{status}\n{polled}\n{_logs(job)}"
    # An error until the Job watches, then a pass.
    assert (200, "running") in polled, detail
    assert {v for code, v in polled if code == 200} <= {"running", "held"}, detail
    assert _poll_verdict(f"?approval={name}&require=held") == (200, "held"), detail
    assert _poll_verdict() == (200, "held"), detail
    assert status.get("phase") == "Completed", detail
    assert status.get("verdict") == "held", detail
    assert status.get("restoreOk") is True, detail

    # The fault ran as the Job account, and the ledger entry was closed.
    pod = json.loads(kubectl("-n", NS, "get", "pods", "-l", f"job-name={job}", "-o", "json"))
    (job_pod,) = pod["items"]
    assert job_pod["spec"]["serviceAccountName"] == "tremor-job"

    # The deleted pod says who deleted it, and the leader counted the run.
    events = _run_events(status["runId"])
    assert set(events) == {"ChaosInjected", "ChaosRestored"}, detail
    assert events["ChaosInjected"]["involvedObject"]["kind"] == "Pod"
    assert events["ChaosInjected"]["involvedObject"]["uid"]
    # Counted just after the status is written.
    time.sleep(5)
    metrics = _runner_metrics()
    counted = r'tremor_verdicts_total\{experiment="demo-in-cluster",verdict="held"\} [1-9]'
    assert re.search(counted, metrics), metrics
    assert "tremor_orphaned_faults 0" in metrics
    assert "tremor_ledger_readable 1" in metrics

    (stored,) = status["reports"]
    assert stored["delivered"] is True, stored
    kubectl("-n", NS, "delete", "job", str(job), "--cascade=foreground", "--wait")
    report = _read_stored_report(stored["location"], reports_reader)
    assert report["runId"] == status["runId"]
    assert report["verdict"] == "held"
    assert report["approvedBy"] == "ci"
    (signature,) = report["approvalSignatures"]
    assert (signature["approver"], signature["method"]) == ("ci", "ssh")
    stored_as = stored["location"].removeprefix("pvc/tremor-reports/")
    _check_console(stored_as, report)
    _check_mcp(stored_as)
    # Read with the Job account's own permission.
    uid = kubectl("get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}")
    assert report["clusterUid"] == uid


@pytest.mark.parametrize(
    "fault",
    [
        # The demo app's PodDisruptionBudget lets one pod go.
        pytest.param({"type": "scale-down", "replicas": 2}, id="scale-down"),
        pytest.param({"type": "rollout-restart"}, id="rollout-restart"),
    ],
)
def test_workload_faults_run_with_only_the_charts_permissions(
    tmp_path: Path, demo_labelled: None, reports_reader: dict[str, Any], fault: dict[str, Any]
) -> None:
    name = _start(
        tmp_path,
        fault={**fault, "workload": {"kind": "Deployment", "name": "demo"}},
        blastRadius={
            "namespace": DEMO,
            "workloadRef": {"kind": "Deployment", "name": "demo"},
            "maxPods": 3,
        },
    )
    status = _wait_for(name, FINISHED)
    detail = f"{status}\n{_logs(status.get('job'))}"
    assert status.get("phase") == "Completed", detail
    assert status.get("verdict") == "held", detail
    assert status.get("restoreOk") is True, detail
    demo = json.loads(kubectl("-n", DEMO, "get", "deployment", "demo", "-o", "json"))
    assert demo["spec"]["replicas"] == demo["status"]["readyReplicas"] == 3
    # The workload says who changed it.
    events = _run_events(status["runId"])
    assert set(events) == {"ChaosInjected", "ChaosRestored"}, detail
    involved = events["ChaosInjected"]["involvedObject"]
    assert (involved["kind"], involved["name"]) == ("Deployment", "demo")
    assert involved["uid"] == demo["metadata"]["uid"]


def test_a_tcp_fault_runs_with_only_the_charts_permissions(
    tmp_path: Path, tcp_unlabelled: None
) -> None:
    """The run Job starts its timer, which gets past the network policy to both Toxiproxies."""
    kubectl("label", "namespace", TCP, chaos_label())
    host = f"toxiproxy.{TCP}.svc.cluster.local"
    probe = {"name": "demo-responds", "type": "http", "url": f"http://{host}/"}
    name = _start(
        tmp_path,
        steadyState={"allowedHosts": [host], "intervalSeconds": 2, "probes": [probe]},
        fault={
            "type": "tcp-latency",
            "engine": "toxiproxy",
            "latency": "200ms",
            "percent": 100,
            "proxy": {"service": "toxiproxy", "name": "shop"},
        },
        blastRadius={"namespace": TCP, "labelSelector": "app=shop"},
    )
    status = _wait_for(name, FINISHED)
    detail = f"{status}\n{_logs(status.get('job'))}"
    assert status.get("phase") == "Completed", detail
    assert status.get("verdict") == "held", detail
    assert status.get("restoreOk") is True, detail
    events = _run_events(status["runId"], TCP)
    assert set(events) == {"ChaosInjected", "ChaosRestored"}, detail
    involved = events["ChaosInjected"]["involvedObject"]
    assert (involved["kind"], involved["name"]) == ("Service", "toxiproxy")
    label = "app.kubernetes.io/component=toxic-timer"
    assert kubectl("-n", NS, "get", "jobs", "-l", label, "-o", "name").split() == []


def test_a_refutation_is_served_before_the_run_is_over(tmp_path: Path, demo_labelled: None) -> None:
    """What lets another tool stop its own fault at once. The fragile app has one pod.

    The first check comes as soon as the pod is deleted. If that one refuted the run, no poll
    might ever see it pass. Three failures take two seconds, and the pod is gone for five.
    """
    host = "fragile.tremor-demo.svc.cluster.local"
    probe = {"name": "fragile-responds", "type": "http", "url": f"http://{host}/"}
    name = _start(
        tmp_path,
        steadyState={
            "allowedHosts": [host],
            "intervalSeconds": 1,
            "probes": [{**probe, "expectStatus": 200, "timeoutSeconds": 1, "toleratedFailures": 2}],
        },
        blastRadius={"namespace": DEMO, "labelSelector": "app=fragile", "maxPods": 1},
        abortConditions=[{"probe": "fragile-responds", "consecutiveFailures": 3}],
    )
    deadline = time.monotonic() + 120
    seen: list[tuple[int, str]] = []
    # Wait for the run to pass, and then for it to stop passing.
    while (200, "running") not in seen or seen[-1][0] == 200:
        assert time.monotonic() < deadline, f"{seen}\n{_approval_status(name)}"
        seen.append(_poll_verdict(f"?approval={name}", by="demo"))
    assert seen[-1][0] == 503
    early = _approval_status(name)
    # The runner looks only every few seconds, so it may not have seen the Job start.
    assert early["phase"] in {"Starting", "Running"}, early
    status = _wait_for(name, FINISHED)
    assert status.get("verdict") == "refuted", f"{status}\n{_logs(status.get('job'))}"
    assert status.get("restoreOk") is True, status
    assert _poll_verdict(f"?approval={name}", by="demo")[0] == 503


def test_another_tools_fault_is_watched_and_the_tool_told_to_stop(tmp_path: Path) -> None:
    """What Gremlin's Health Check sees. Here kubectl plays Gremlin and scales the app away.

    Tremor injects nothing, so the namespace needs no chaos label.
    """
    host = "fragile.tremor-demo.svc.cluster.local"
    probe = {"name": "fragile-responds", "type": "http", "url": f"http://{host}/"}
    name = _start(
        tmp_path,
        duration="90s",
        steadyState={
            "allowedHosts": [host],
            "intervalSeconds": 1,
            "probes": [{**probe, "expectStatus": 200, "timeoutSeconds": 1}],
        },
        fault={"type": "external", "tool": "kubectl", "description": "scale fragile to 0"},
        blastRadius={"namespace": DEMO, "labelSelector": "app=fragile"},
        abortConditions=[{"probe": "fragile-responds", "consecutiveFailures": 1}],
        restore=None,
    )
    check = f"?approval={name}&require=running"
    steady = f"?approval={name}&require=steady"

    def wait_until(passes: bool, query: str = check) -> None:
        deadline = time.monotonic() + 120
        while ((polled := _poll_verdict(query, by="demo"))[0] == 200) is not passes:
            assert time.monotonic() < deadline, f"{polled}\n{_approval_status(name)}"
            time.sleep(1)

    wait_until(True)
    wait_until(True, steady)
    try:
        kubectl("-n", DEMO, "scale", "deploy/fragile", "--replicas=0")
        wait_until(False)
        wait_until(False, steady)
        # wget shows no body with an error status, so read what the Job published.
        published = "jsonpath={.data.verdict}"
        live = kubectl(
            "-n", NS, "get", "configmap", "tremor-verdict-demo-in-cluster", "-o", published
        )
        assert live == "refuted"
        assert _approval_status(name)["phase"] in {"Starting", "Running"}
    finally:
        kubectl("-n", DEMO, "scale", "deploy/fragile", "--replicas=1")
        kubectl("-n", DEMO, "rollout", "status", "deploy/fragile", "--timeout=120s")
    # What Krkn-AI polls: the app is well again, though this run stays refuted.
    wait_until(True, steady)
    assert _poll_verdict(check, by="demo")[0] == 503
    status = _wait_for(name, FINISHED)
    detail = f"{status}\n{_logs(status.get('job'))}"
    # The service came back during the watch, and the refutation still stands.
    assert (status["phase"], status.get("runStatus")) == ("Completed", "completed"), detail
    assert status.get("verdict") == "refuted", detail
    assert "restoreOk" not in status, detail
    assert _poll_verdict(check, by="demo")[0] == 503
    assert _poll_verdict(steady, by="demo")[0] == 503  # nobody is watching any more


def test_a_random_schedule_kills_one_opted_in_pod_inside_its_window(
    tmp_path: Path, demo_labelled: None, reports_reader: dict[str, Any]
) -> None:
    """The runner picks a time in the next few minutes, waits for it and goes back to waiting."""
    now = datetime.now(timezone.utc)
    # A zone where it is about noon, so that the window never crosses midnight.
    offset = 12 - now.hour
    clock = now + timedelta(hours=offset)
    opens = clock + timedelta(minutes=2)
    window = {
        "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
        "start": f"{opens:%H:%M}",
        "end": f"{opens + timedelta(minutes=2):%H:%M}",
    }
    name = _start(
        tmp_path,
        blastRadius={"namespace": DEMO, "labelSelector": "app=demo", "optInLabel": "app=demo"},
        schedule={"timeZone": f"Etc/GMT{-offset:+d}", "random": window},
    )
    try:
        status = _wait_for(name, {"Scheduled"}, seconds=60)
        planned = status["schedule"]["nextRunAt"]
        due = datetime.fromisoformat(planned.replace("Z", "+00:00")) + timedelta(hours=offset)
        first = opens.replace(second=0, microsecond=0)
        assert first <= due < first + timedelta(minutes=2)
        deadline = time.monotonic() + 480
        while not (status := _approval_status(name)).get("runs"):
            assert time.monotonic() < deadline, f"{status}\n{_logs(status.get('job'))}"
            time.sleep(3)
        (run,) = status["runs"]
        detail = f"{status}\n{_logs(run.get('job'))}"
        assert (run["phase"], run.get("verdict")) == ("Completed", "held"), detail
        assert run["scheduledAt"] == planned
        assert status["phase"] == "Scheduled"
        report = _read_stored_report(run["reports"][0]["location"], reports_reader)
        (kill,) = report["injection"]["details"]["kills"]
        assert [kill["pod"]] == report["injection"]["targets"]
    finally:
        kubectl("-n", NS, "delete", f"{APPROVAL_PLURAL}.{api_group()}", name, "--wait=true")


def test_the_kill_switch_stops_a_run_and_holds_the_next(
    tmp_path: Path, demo_labelled: None, reports_reader: dict[str, Any]
) -> None:
    """A two-minute fault window is cut short, restored, and nothing starts until resume."""
    where = ["--context", CONTEXT, "--ledger-namespace", NS]
    first = _start(tmp_path, duration="120s")
    job = _wait_for(first, {"Running", *FINISHED})["job"]
    deadline = time.monotonic() + 120
    # The entry is written just before the fault, so this run is past its first checks.
    while "tremor-fault-" not in kubectl("-n", NS, "get", "configmaps", "-o", "name"):
        assert time.monotonic() < deadline, _logs(job)
        time.sleep(1)

    halted_at = datetime.now(timezone.utc)
    assert cli.main(["halt", "--reason", "ci drill", "--by", "ci", *where]) == 0
    try:
        status = _wait_for(first, FINISHED, seconds=100)
        detail = f"{status}\n{_logs(job)}"
        assert status.get("runStatus") == "aborted", detail
        assert status.get("verdict") == "inconclusive", detail
        assert status.get("restoreOk") is True, detail
        assert "ci drill" in status["message"], detail
        # The evidence of a halted run reaches the volume like any other.
        assert status["reports"][0]["delivered"] is True, detail
        (pod,) = json.loads(
            kubectl("-n", NS, "get", "pods", "-l", f"job-name={job}", "-o", "json")
        )["items"]
        ended = pod["status"]["containerStatuses"][0]["state"]["terminated"]["finishedAt"]
        took = datetime.fromisoformat(ended.replace("Z", "+00:00")) - halted_at
        # One 2s interval, then the restore: far short of the 120s window.
        assert took.total_seconds() < 45, detail

        second = _approve(tmp_path / "experiment.yaml")
        waiting = _wait_for(second, {"Waiting", *FINISHED}, seconds=60)
        assert waiting["phase"] == "Waiting"
        assert "kill switch is on" in waiting["message"]
        assert "job" not in waiting
        kubectl("-n", NS, "delete", f"{APPROVAL_PLURAL}.{api_group()}", second, "--wait=true")
    finally:
        assert cli.main(["resume", *where]) == 0


# --- runs that another tool asks for ----------------------------------------------------

STEP = "system:serviceaccount:tremor-demo:chaos-step"


@pytest.fixture
def step_kubeconfig(tmp_path: Path) -> Path:
    """Credentials of the account in runRequests.requesters, and of nothing else."""
    account = {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": "chaos-step", "namespace": "tremor-demo"},
    }
    kubectl("apply", "-f", "-", stdin=yaml.safe_dump(account))
    token = kubectl("-n", "tremor-demo", "create", "token", "chaos-step").strip()
    config = json.loads(kubectl("config", "view", "--minify", "--flatten", "--raw", "-o", "json"))
    config["users"] = [{"name": config["users"][0]["name"], "user": {"token": token}}]
    path = tmp_path / "step.kubeconfig"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    path.chmod(0o600)
    return path


def _ask(kubeconfig: Path, *extra: str) -> subprocess.Popen[str]:
    command = [sys.executable, "-m", "tremor.cli", "request", "demo-in-cluster"]
    command += ["--namespace", NS, "--requested-by", "ci step", "--json", *extra]
    return subprocess.Popen(  # noqa: S603
        command,
        env={**os.environ, "KUBECONFIG": str(kubeconfig)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _on_demand(tmp_path: Path, runs: int, duration: str = "20s") -> str:
    """The only approval of the demo experiment that waits to be asked."""
    # The runner uses the oldest that fits, and an earlier test may have left one with runs.
    plural = f"{APPROVAL_PLURAL}.{api_group()}"
    for approval in json.loads(kubectl("-n", NS, "get", plural, "-o", "json"))["items"]:
        if "onDemand" in approval["spec"]:
            kubectl("-n", NS, "delete", plural, approval["metadata"]["name"])
    first = _start(tmp_path, duration=duration, signed=False)
    kubectl("-n", NS, "delete", f"{APPROVAL_PLURAL}.{api_group()}", first)
    until = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
    limits = ("--on-demand-runs", str(runs), "--until", until)
    name = _approve(tmp_path / "experiment.yaml", *limits)
    status = _wait_for(name, {"Ready", *FINISHED}, seconds=60)
    assert status["phase"] == "Ready", status
    assert "job" not in status
    return name


def test_a_step_may_ask_and_nothing_else(step_kubeconfig: Path) -> None:
    requests = f"experimentrunrequests.{api_group()}"
    assert can_i(STEP, "create", requests, NS)
    assert not can_i(STEP, "create", f"{APPROVAL_PLURAL}.{api_group()}", NS)
    assert not can_i(STEP, "patch", f"experiments.{api_group()}", NS)
    assert not can_i(STEP, "delete", "pods", "tremor-demo")
    assert not can_i(RUNNER, "create", requests, NS)
    assert not can_i(JOB, "patch", requests, NS)


def test_another_tool_gets_the_runs_that_were_approved_and_no_more(
    tmp_path: Path, demo_labelled: None, step_kubeconfig: Path
) -> None:
    approval = _on_demand(tmp_path, runs=1)
    step = _ask(step_kubeconfig)
    out, err = step.communicate(timeout=300)
    status = _approval_status(approval)
    assert step.returncode == 0, f"{out}\n{err}\n{status}"
    answer = json.loads(out)
    assert answer["verdict"] == "held"
    assert answer["passed"] is True
    assert answer["approval"] == approval
    assert status["phase"] == "Completed"
    assert status["runs"][0]["request"]["requestedBy"] == "ci step"

    step = _ask(step_kubeconfig)
    out, err = step.communicate(timeout=120)
    assert step.returncode == 2, f"{out}\n{err}"
    assert "the only run" in json.loads(out)["message"]


def test_a_step_that_is_killed_leaves_no_fault_behind(
    tmp_path: Path, demo_labelled: None, step_kubeconfig: Path
) -> None:
    """No signal, no goodbye: the run notices the silence, restores and stops."""
    approval = _on_demand(tmp_path, runs=2, duration="180s")
    step = _ask(step_kubeconfig, "--heartbeat-seconds", "15")
    job = _wait_for(approval, {"Running", *FINISHED}, seconds=120)["job"]
    deadline = time.monotonic() + 120
    while "tremor-fault-" not in kubectl("-n", NS, "get", "configmaps", "-o", "name"):
        assert time.monotonic() < deadline, _logs(job)
        time.sleep(1)
    killed_at = time.monotonic()
    step.kill()
    step.communicate()

    status = _wait_for(approval, {"Ready", *FINISHED}, seconds=120)
    detail = f"{status}\n{_logs(job)}"
    assert time.monotonic() - killed_at < 90, detail
    assert status["phase"] == "Ready", detail
    run = status["runs"][0]
    assert run["runStatus"] == "aborted", detail
    assert run["restoreOk"] is True, detail
    assert "no heartbeat" in run["message"], detail


# --- runs that Steadybit asks for -------------------------------------------------------

STEADYBIT = f"system:serviceaccount:{NS}:tremor-steadybit"


@contextlib.contextmanager
def _steadybit() -> Iterator[Callable[..., subprocess.Popen[str]]]:
    """Calls the extension as the agent would: over mutual TLS, with Steadybit's own client."""
    kubectl("-n", NS, "rollout", "status", "deploy/tremor-steadybit", "--timeout=120s")
    kind = MCP_CERT.parent
    env = {
        "EXTENSION_CA": str(kind / "steadybit.crt"),
        "EXTENSION_NAME": f"tremor-steadybit.{NS}.svc.cluster.local",
        "CLIENT_CERT": str(kind / "steadybit-agent.crt"),
        "CLIENT_KEY": str(kind / "steadybit-agent.key"),
    }
    with _port_forward("service/tremor-steadybit", 443) as base:
        url = base.replace("http://", "https://")
        yield lambda *args: actionkit.start(url, *args, env=env)


def test_the_steadybit_extension_may_ask_and_nothing_else() -> None:
    requests = f"experimentrunrequests.{api_group()}"
    assert can_i(STEADYBIT, "create", requests, NS)
    assert can_i(STEADYBIT, "list", f"experiments.{api_group()}", NS)
    assert not can_i(STEADYBIT, "patch", f"experiments.{api_group()}", NS)
    assert not can_i(STEADYBIT, "create", f"{APPROVAL_PLURAL}.{api_group()}", NS)
    assert not can_i(STEADYBIT, "get", "secrets", NS)
    assert not can_i(STEADYBIT, "delete", "pods", "tremor-demo")


def test_a_steadybit_step_runs_what_was_approved(tmp_path: Path, demo_labelled: None) -> None:
    approval = _on_demand(tmp_path, runs=1)
    with _steadybit() as call:
        deadline = time.monotonic() + 60
        while "demo-in-cluster" not in (offer := actionkit.finish(call("check"))).get(
            "targets", {}
        ):
            assert offer["passed"], offer
            assert time.monotonic() < deadline, offer
            time.sleep(2)
        assert offer["targets"]["demo-in-cluster"]["k8s.namespace"] == ["tremor-demo"]

        result = actionkit.finish(call("run", "demo-in-cluster"))
    status = _approval_status(approval)
    assert result["passed"], f"{result}\n{status}"
    assert status["runs"][0]["request"]["requestedBy"] == "steadybit ADM-1/7"
    assert status["runs"][0]["verdict"] == "held"


def test_a_cancelled_steadybit_step_restores_the_target(
    tmp_path: Path, demo_labelled: None
) -> None:
    approval = _on_demand(tmp_path, runs=2, duration="180s")
    with _steadybit() as call:
        step = call("run", "demo-in-cluster", "15m", "60s")
        result = actionkit.finish(step)
    # The restore may outlast the one stop call this client makes. The agent makes several.
    assert result["passed"] or "still stopping" in result["error"], result
    status = _wait_for(approval, {"Ready", *FINISHED}, seconds=120)
    run = status["runs"][0]
    assert run["runStatus"] == "aborted", status
    assert run["restoreOk"] is True, status
    assert "cancelled" in run["message"], status
