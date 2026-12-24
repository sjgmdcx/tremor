"""The Helm chart in deploy/helm/tremor: least privilege, Pod Security restricted, fork-friendly."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import crds
from tremor.project import DEFAULT_OWNER
from tremor.resources import api_group
from tremor.toolconfig import MetricsSettings, ToolConfig

from .helm_chart import (
    CHART,
    JOB,
    KUBE_VERSION,
    NAMESPACE,
    ROOT,
    RUNNER,
    Rbac,
    Subject,
    base_values,
    helm,
    named,
    of_kind,
    render,
    render_raw,
)
from .psa import restricted_violations

FAULT_ROLES = {
    "pod-delete",
    "pod-delete-chaos-mesh",
    "node-cordon",
    "node-drain",
    "node-stop",
    "host-stress",
    "runtime-outage",
    "scale-down",
    "rollout-restart",
    "network",
    "pod-stress",
    "envoy-gateway",
    "istio",
    "istio-patch",
    "litmus",
    "toxiproxy",
}


def _deployment(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return named(docs, "Deployment", "tremor-runner")


def _tool_config(docs: list[dict[str, Any]]) -> dict[str, Any]:
    cm = named(docs, "ConfigMap", "tremor-config")
    loaded: dict[str, Any] = yaml.safe_load(cm["data"]["config.yaml"])
    return loaded


# Lint and the shape of a default install


def test_chart_lints_strictly(tmp_path: Path) -> None:
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(base_values()), encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        [
            helm(),
            "lint",
            "--strict",
            str(CHART),
            "-f",
            str(path),
            "--namespace",
            NAMESPACE,
            "--kube-version",
            KUBE_VERSION,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_default_install_renders_crds_runner_and_two_service_accounts(tmp_path: Path) -> None:
    docs = render(tmp_path)
    assert {d["spec"]["names"]["plural"] for d in of_kind(docs, "CustomResourceDefinition")} == {
        "experiments",
        "experimentapprovals",
        "experimentrunrequests",
    }
    assert {d["metadata"]["name"] for d in of_kind(docs, "ServiceAccount")} == {
        "tremor-runner",
        "tremor-job",
    }
    deploy = _deployment(docs)
    assert deploy["metadata"]["namespace"] == NAMESPACE
    assert deploy["spec"]["template"]["spec"]["serviceAccountName"] == "tremor-runner"


def test_crds_can_be_left_to_another_tool(tmp_path: Path) -> None:
    docs = render(tmp_path, {"crds": {"install": False}})
    assert of_kind(docs, "CustomResourceDefinition") == []


def test_crds_survive_uninstall(tmp_path: Path) -> None:
    for crd in of_kind(render(tmp_path), "CustomResourceDefinition"):
        assert crd["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"


def test_an_image_is_required(tmp_path: Path) -> None:
    result = render_raw({}, tmp_path)
    assert result.returncode != 0
    assert "image" in result.stderr


def test_image_is_pinned_by_digest_for_runner_and_jobs(tmp_path: Path) -> None:
    deploy = _deployment(render(tmp_path))
    (container,) = deploy["spec"]["template"]["spec"]["containers"]
    ref = f"ghcr.io/example/tremor-runner@sha256:{'a' * 64}"
    assert container["image"] == ref
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["TREMOR_RUNNER_IMAGE"] == ref


def test_a_tag_is_used_only_without_a_digest(tmp_path: Path) -> None:
    values = {"image": {"repository": "localhost/tremor-runner", "digest": "", "tag": "ci"}}
    deploy = _deployment(render(tmp_path, values))
    assert deploy["spec"]["template"]["spec"]["containers"][0]["image"] == (
        "localhost/tremor-runner:ci"
    )


def test_unknown_values_are_refused(tmp_path: Path) -> None:
    """A typo in a fork's values file is an error, not a silently ignored key."""
    result = render_raw({**base_values(), "faults": {"podDelte": {"namespaces": ["a"]}}}, tmp_path)
    assert result.returncode != 0


def test_control_plane_faults_cannot_be_enabled(tmp_path: Path) -> None:
    """They stop components through docker exec on a kind node, which no pod can do."""
    values = {**base_values(), "faults": {"controlPlaneStop": {"enabled": True}}}
    assert render_raw(values, tmp_path).returncode != 0


# Pod Security restricted


def test_runner_pod_passes_pod_security_restricted(tmp_path: Path) -> None:
    spec = _deployment(render(tmp_path))["spec"]["template"]["spec"]
    assert restricted_violations(spec) == []


def test_runner_has_a_read_only_root_filesystem_and_runs_as_non_root(tmp_path: Path) -> None:
    spec = _deployment(render(tmp_path))["spec"]["template"]["spec"]
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["securityContext"]["runAsUser"] != 0
    for c in spec["containers"]:
        assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert spec["enableServiceLinks"] is False


def test_runner_is_not_a_single_point_of_failure(tmp_path: Path) -> None:
    docs = render(tmp_path)
    deploy = _deployment(docs)
    assert deploy["spec"]["replicas"] >= 2
    assert deploy["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    pdb = named(docs, "PodDisruptionBudget", "tremor-runner")
    assert pdb["spec"]["minAvailable"] == 1


# The API group comes from the code, through the generated CRDs


def test_chart_crds_are_the_generated_ones() -> None:
    # Compared for the group the chart's copy declares, so a fork's own group passes too.
    on_disk = yaml.safe_load((CHART / "files/crds/experiments.yaml").read_text(encoding="utf-8"))
    for filename, crd in crds.all_crds(on_disk["spec"]["group"]).items():
        path = CHART / "files" / "crds" / filename
        assert path.exists(), f"missing {path}; run: uv run tremor manifests"
        assert yaml.safe_load(path.read_text(encoding="utf-8")) == crd, (
            f"{path} is stale; run: uv run tremor manifests"
        )


def test_rbac_uses_the_api_group_from_the_crds(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path))
    assert rbac.can(RUNNER, "list", "experiments", group=api_group(), namespace=NAMESPACE)
    assert rbac.can(
        RUNNER, "patch", "experimentapprovals/status", group=api_group(), namespace=NAMESPACE
    )


def test_no_chart_file_names_the_owner() -> None:
    """Forks reuse the chart as it is: no file in it may name the upstream owner."""
    owner = DEFAULT_OWNER
    for path in CHART.rglob("*"):
        if path.is_file() and not (
            path.parent.name == "crds" and path.parent.parent.name == "files"
        ):
            assert owner not in path.read_text(encoding="utf-8"), path


def test_no_template_or_value_spells_out_the_api_group() -> None:
    """The group comes from the tool config through the CRDs, so a fork edits no template."""
    for path in [*CHART.rglob("*.yaml"), *CHART.rglob("*.tpl"), *CHART.rglob("*.json")]:
        if path.parent.name == "crds" and path.parent.parent.name == "files":
            continue
        assert api_group() not in path.read_text(encoding="utf-8"), path


# Least privilege


def test_no_wildcards_and_no_secrets_anywhere(tmp_path: Path) -> None:
    every = {
        "faults": {
            "podDelete": {"namespaces": ["a"]},
            "podDeleteChaosMesh": {"namespaces": ["b"]},
            "scaleDown": {"namespaces": ["c"]},
            "rolloutRestart": {"namespaces": ["d"]},
            "network": {"namespaces": ["e"]},
            "podStress": {"namespaces": ["f"]},
            "envoyGateway": {"namespaces": ["h"]},
            "istio": {"namespaces": ["i"], "patchExisting": True},
            "litmus": {"namespaces": ["j"], "apiServer": True},
            "toxiproxy": {"namespaces": ["j"]},
            "nodeCordon": {"enabled": True},
            "nodeDrain": {"enabled": True},
            "nodeStop": {"enabled": True},
            "hostStress": {"enabled": True},
            "runtimeOutage": {"enabled": True},
        },
        "probes": {"kubernetes": {"namespaces": ["g"]}},
    }
    docs = render(tmp_path, every)
    for doc in [*of_kind(docs, "Role"), *of_kind(docs, "ClusterRole")]:
        for rule in doc.get("rules") or []:
            name = doc["metadata"]["name"]
            for key in ("verbs", "resources", "apiGroups"):
                assert "*" not in rule.get(key, []), name
            assert "secrets" not in rule.get("resources", []), name
            assert not {"escalate", "bind", "impersonate"} & set(rule["verbs"]), name


def test_default_install_grants_no_fault_and_nothing_outside_its_namespace(tmp_path: Path) -> None:
    docs = render(tmp_path)
    rbac = Rbac(docs)
    (binding,) = of_kind(docs, "ClusterRoleBinding")
    assert binding["metadata"]["name"] == "tremor-cluster-identity"
    assert {b["metadata"]["namespace"] for b in of_kind(docs, "RoleBinding")} == {NAMESPACE}
    for who in (RUNNER, JOB):
        assert not rbac.can(who, "delete", "pods", namespace="tremor-demo")
        assert not rbac.can(who, "delete", "pods", namespace=NAMESPACE)
        assert not rbac.can(who, "patch", "nodes")


def test_run_jobs_may_read_the_cluster_identity_and_no_other_namespace(tmp_path: Path) -> None:
    docs = render(tmp_path)
    role = named(docs, "ClusterRole", "tremor-cluster-identity")
    assert role["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["namespaces"],
            "resourceNames": ["kube-system"],
            "verbs": ["get"],
        }
    ]
    rbac = Rbac(docs)
    assert rbac.can(JOB, "get", "namespaces")
    assert not rbac.has_cluster_binding(RUNNER)


def test_every_fault_role_is_rendered_so_owners_can_read_it(tmp_path: Path) -> None:
    names = {d["metadata"]["name"] for d in of_kind(render(tmp_path), "ClusterRole")}
    assert {f"tremor-fault-{f}" for f in FAULT_ROLES} <= names


def test_runner_reads_and_schedules_but_never_injects(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"podDelete": {"namespaces": ["tremor-demo"]}}}))
    for ns in (NAMESPACE, "tremor-demo"):
        assert not rbac.can(RUNNER, "delete", "pods", namespace=ns)
        assert not rbac.can(RUNNER, "create", "pods", namespace=ns)
    assert rbac.can(RUNNER, "create", "jobs", group="batch", namespace=NAMESPACE)
    assert not rbac.can(RUNNER, "delete", "jobs", group="batch", namespace=NAMESPACE)
    assert not rbac.can(RUNNER, "update", "experiments", group=api_group(), namespace=NAMESPACE)


def test_job_cannot_change_experiments_or_approvals(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path))
    for resource in ("experiments", "experimentapprovals"):
        assert rbac.can(JOB, "get", resource, group=api_group(), namespace=NAMESPACE)
        for verb in ("create", "update", "patch", "delete"):
            assert not rbac.can(JOB, verb, resource, group=api_group(), namespace=NAMESPACE)


def test_pod_delete_is_granted_only_in_listed_namespaces(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"podDelete": {"namespaces": ["shop", "cart"]}}}))
    assert rbac.can(JOB, "delete", "pods", namespace="shop")
    assert rbac.can(JOB, "delete", "pods", namespace="cart")
    assert not rbac.can(JOB, "delete", "pods", namespace="default")
    assert not rbac.can(JOB, "delete", "pods", namespace="kube-system")
    assert not rbac.can(JOB, "delete", "pods")


def test_protected_namespaces_are_refused(tmp_path: Path) -> None:
    for ns in ("kube-system", "kube-public", "kube-node-lease", NAMESPACE):
        for fault in ("podDelete", "scaleDown", "rolloutRestart"):
            values = {**base_values(), "faults": {fault: {"namespaces": [ns]}}}
            result = render_raw(values, tmp_path)
            assert result.returncode != 0, (fault, ns)
            assert ns in result.stderr


def test_chaos_mesh_pod_delete_and_its_recovery(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"podDeleteChaosMesh": {"namespaces": ["shop"]}}}))
    group = "chaos-mesh.org"
    assert rbac.can(JOB, "create", "podchaos", group=group, namespace="shop")
    assert not rbac.can(JOB, "create", "podchaos", group=group, namespace="default")
    assert not rbac.can(JOB, "delete", "pods", namespace="shop")
    # tremor recover runs in the runner, so it may delete a PodChaos a dead Job left.
    assert rbac.can(RUNNER, "delete", "podchaos", group=group, namespace="shop")
    assert not rbac.can(RUNNER, "create", "podchaos", group=group, namespace="shop")


def test_scale_down_writes_only_the_scale_subresource(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"scaleDown": {"namespaces": ["shop"]}}}))
    for kind in ("deployments", "statefulsets"):
        assert rbac.can(JOB, "patch", f"{kind}/scale", group="apps", namespace="shop")
        assert not rbac.can(JOB, "patch", f"{kind}/scale", group="apps", namespace="default")
        assert not rbac.can(JOB, "patch", kind, group="apps", namespace="shop")
        # tremor recover runs in the runner, so it may scale back what a dead Job left.
        assert rbac.can(RUNNER, "patch", f"{kind}/scale", group="apps", namespace="shop")
        assert not rbac.can(RUNNER, "patch", kind, group="apps", namespace="shop")
    assert rbac.can(JOB, "list", "horizontalpodautoscalers", group="autoscaling", namespace="shop")
    assert not rbac.can(JOB, "delete", "pods", namespace="shop")
    # Bound per namespace, never cluster-wide.
    for who in (JOB, RUNNER):
        assert not rbac.can(who, "patch", "deployments/scale", group="apps")


ISTIO = {"group": "networking.istio.io", "namespace": "shop"}


def test_istio_faults_may_create_routing_but_not_change_what_is_there(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"istio": {"namespaces": ["shop"]}}}))
    for verb in ("get", "create", "delete"):
        assert rbac.can(JOB, verb, "virtualservices", **ISTIO)
        assert not rbac.can(JOB, verb, "virtualservices", group=ISTIO["group"], namespace="default")
    # A VirtualService in any namespace can route the same host.
    assert rbac.can(JOB, "list", "virtualservices", group=ISTIO["group"], namespace="default")
    assert rbac.can(JOB, "get", "services", namespace="shop")
    assert rbac.can(JOB, "get", "namespaces", namespace="shop")
    assert rbac.can(JOB, "list", "httproutes", group="gateway.networking.k8s.io", namespace="shop")
    # tremor recover runs in the runner. It undoes, and never injects.
    assert rbac.can(RUNNER, "delete", "virtualservices", **ISTIO)
    assert not rbac.can(RUNNER, "create", "virtualservices", **ISTIO)
    for who in (JOB, RUNNER):
        assert not rbac.can(who, "update", "virtualservices", **ISTIO)
        assert not rbac.can(who, "patch", "virtualservices", **ISTIO)


def test_changing_existing_routing_is_a_separate_right(tmp_path: Path) -> None:
    istio = {"namespaces": ["shop"], "patchExisting": True}
    rbac = Rbac(render(tmp_path, {"faults": {"istio": istio}}))
    for who in (JOB, RUNNER):
        assert rbac.can(who, "update", "virtualservices", **ISTIO)
        assert rbac.can(who, "get", "virtualservices", **ISTIO)
        assert not rbac.can(who, "update", "virtualservices", group=ISTIO["group"])


def test_nothing_about_istio_is_bound_by_default(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path))
    for verb in ("get", "list", "create", "update", "delete"):
        assert not rbac.can(JOB, verb, "virtualservices", **ISTIO)


def test_istio_patching_without_a_namespace_is_a_mistake(tmp_path: Path) -> None:
    values = {**base_values(), "faults": {"istio": {"patchExisting": True}}}
    result = render_raw(values, tmp_path)
    assert result.returncode != 0
    assert "faults.istio.namespaces" in result.stderr


def test_istio_faults_are_refused_in_a_protected_namespace(tmp_path: Path) -> None:
    values = {**base_values(), "faults": {"istio": {"namespaces": ["kube-system"]}}}
    assert "protected" in render_raw(values, tmp_path).stderr


LITMUS_SA = Subject("litmus", "tremor-litmus")


def test_litmus_faults_are_made_in_litmus_namespace_and_only_read_the_targets(
    tmp_path: Path,
) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"litmus": {"namespaces": ["shop"]}}}))
    group = "litmuschaos.io"
    for verb in ("get", "create", "delete"):
        assert rbac.can(JOB, verb, "chaosengines", group=group, namespace="litmus")
        assert not rbac.can(JOB, verb, "chaosengines", group=group, namespace="shop")
    assert rbac.can(JOB, "get", "chaosexperiments", group=group, namespace="litmus")
    assert not rbac.can(JOB, "create", "chaosexperiments", group=group, namespace="litmus")
    assert rbac.can(JOB, "list", "pods", namespace="shop")
    for ns in ("shop", "litmus"):
        for verb in ("create", "delete"):
            assert not rbac.can(JOB, verb, "pods", namespace=ns)
    # tremor recover runs in the runner. It undoes, and never injects.
    for resource in ("chaosengines", "chaosresults"):
        for verb in ("get", "delete"):
            assert rbac.can(RUNNER, verb, resource, group=group, namespace="litmus")
    assert rbac.can(RUNNER, "get", "pods", namespace="shop")
    assert not rbac.can(RUNNER, "create", "chaosengines", group=group, namespace="litmus")


def test_litmus_own_pods_can_only_find_pods_where_faults_are_allowed(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"litmus": {"namespaces": ["shop"]}}}))
    assert rbac.can(LITMUS_SA, "create", "pods", namespace="litmus")
    assert rbac.can(LITMUS_SA, "get", "pods", namespace="shop")
    assert not rbac.can(LITMUS_SA, "get", "pods", namespace="default")
    for verb in ("create", "delete", "patch"):
        assert not rbac.can(LITMUS_SA, verb, "pods", namespace="shop")
    assert not rbac.can(LITMUS_SA, "list", "pods", namespace=None)


def test_the_laptop_manifest_grants_litmus_what_the_chart_does(tmp_path: Path) -> None:
    """The kind tests run Litmus with the manifest, so this carries their proof to the chart."""
    values = {"faults": {"litmus": {"namespaces": ["tremor-demo"]}}}
    chart = Rbac(render(tmp_path, values))
    text = (ROOT / "examples" / "kind" / "litmus" / "account.yaml").read_text("utf-8")
    laptop = Rbac(list(yaml.safe_load_all(text)))
    for namespace in ("litmus", "tremor-demo", "default"):
        granted = chart.rules_for(LITMUS_SA, namespace)
        assert granted == laptop.rules_for(LITMUS_SA, namespace)


def test_the_chart_follows_the_tool_config_to_litmus(tmp_path: Path) -> None:
    text = "litmus: {namespace: chaos, serviceAccount: ours}\n"
    faults = {"litmus": {"namespaces": ["shop"], "createServiceAccount": False}}
    docs = render(tmp_path, {"config": {"toolConfig": text}, "faults": faults})
    assert Rbac(docs).can(JOB, "create", "chaosengines", group="litmuschaos.io", namespace="chaos")
    guard = _expressions(_policy(docs, "litmus-guard"))
    assert "'chaos'" in guard
    assert "'ours'" in guard
    assert "ours" not in {d["metadata"]["name"] for d in of_kind(docs, "ServiceAccount")}


def test_the_chart_and_the_tool_config_agree_where_litmus_is_by_default(tmp_path: Path) -> None:
    litmus = ToolConfig().litmus
    docs = render(tmp_path, {"faults": {"litmus": {"namespaces": ["shop"]}}})
    account = named(docs, "ServiceAccount", litmus.service_account)
    assert account["metadata"]["namespace"] == litmus.namespace


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"faults": {"litmus": {"namespaces": ["kube-system"]}}}, "protected"),
        ({"faults": {"litmus": {"namespaces": ["litmus"]}}}, "could not be undone"),
        ({"faults": {"litmus": {"apiServer": True}}}, "faults.litmus.namespaces"),
        (
            {
                "faults": {"litmus": {"namespaces": ["shop"]}},
                "guardRails": {"enabled": False},
            },
            "guardRails.enabled",
        ),
    ],
)
def test_litmus_values_that_would_be_unsafe_are_refused(
    tmp_path: Path, values: dict[str, Any], message: str
) -> None:
    result = render_raw({**base_values(), **values}, tmp_path)
    assert result.returncode != 0
    assert message in result.stderr


def test_nothing_about_litmus_is_bound_by_default(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path))
    for who in (JOB, RUNNER):
        assert not rbac.can(who, "get", "chaosengines", group="litmuschaos.io", namespace="litmus")


TOXIPROXY = {"faults": {"toxiproxy": {"namespaces": ["shop"]}}}


def test_tcp_faults_may_call_pods_only_in_listed_namespaces(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, TOXIPROXY))
    # A call through the API server needs the verb of its HTTP method.
    for verb in ("get", "create", "delete"):
        assert rbac.can(JOB, verb, "pods/proxy", namespace="shop")
        assert not rbac.can(JOB, verb, "pods/proxy", namespace="default")
        assert not rbac.can(JOB, verb, "pods/proxy", namespace=NAMESPACE)
    assert rbac.can(JOB, "get", "services", namespace="shop")
    assert rbac.can(JOB, "list", "pods", namespace="shop")
    # tremor recover runs in the runner. It undoes, and never injects.
    assert rbac.can(RUNNER, "delete", "pods/proxy", namespace="shop")
    assert not rbac.can(RUNNER, "create", "pods/proxy", namespace="shop")
    for who in (JOB, RUNNER):
        assert not rbac.can(who, "delete", "pods", namespace="shop")


def test_run_jobs_start_the_timer_that_clears_a_tcp_fault(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, TOXIPROXY))
    for verb in ("create", "get", "delete"):
        assert rbac.can(JOB, verb, "jobs", group="batch", namespace=NAMESPACE)
        assert not rbac.can(JOB, verb, "jobs", group="batch", namespace="shop")
    assert rbac.can(RUNNER, "delete", "jobs", group="batch", namespace=NAMESPACE)


def test_nothing_about_toxiproxy_is_bound_by_default(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path))
    for verb in ("get", "create", "delete"):
        assert not rbac.can(JOB, verb, "pods/proxy", namespace="shop")
        assert not rbac.can(JOB, verb, "jobs", group="batch", namespace=NAMESPACE)
    assert not rbac.can(RUNNER, "delete", "jobs", group="batch", namespace=NAMESPACE)


def test_tcp_faults_are_refused_in_a_protected_namespace(tmp_path: Path) -> None:
    values = {**base_values(), "faults": {"toxiproxy": {"namespaces": ["kube-system"]}}}
    assert "protected" in render_raw(values, tmp_path).stderr


def test_rollout_restart_is_granted_only_in_listed_namespaces(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"rolloutRestart": {"namespaces": ["shop"]}}}))
    for kind in ("deployments", "statefulsets"):
        for who in (JOB, RUNNER):
            assert rbac.can(who, "patch", kind, group="apps", namespace="shop")
            assert not rbac.can(who, "patch", kind, group="apps", namespace="default")
            assert not rbac.can(who, "patch", f"{kind}/scale", group="apps", namespace="shop")
            for verb in ("create", "delete", "update"):
                assert not rbac.can(who, verb, kind, group="apps", namespace="shop")
    # Bound per namespace, never cluster-wide.
    for who in (JOB, RUNNER):
        assert not rbac.can(who, "patch", "deployments", group="apps")


def test_kubernetes_probes_may_only_read_and_only_where_listed(tmp_path: Path) -> None:
    docs = render(tmp_path, {"probes": {"kubernetes": {"namespaces": ["shop", "kube-system"]}}})
    role = named(docs, "ClusterRole", "tremor-probe-kubernetes")
    assert {verb for rule in role["rules"] for verb in rule["verbs"]} == {"get", "list"}
    rbac = Rbac(docs)
    for ns in ("shop", "kube-system"):  # reading is not injecting, so any namespace will do
        assert rbac.can(JOB, "get", "deployments", group="apps", namespace=ns)
        assert rbac.can(JOB, "get", "statefulsets", group="apps", namespace=ns)
        assert rbac.can(JOB, "get", "poddisruptionbudgets", group="policy", namespace=ns)
        assert rbac.can(JOB, "list", "pods", namespace=ns)
        assert not rbac.can(RUNNER, "list", "pods", namespace=ns)
    assert not rbac.can(JOB, "get", "deployments", group="apps", namespace="default")


def test_no_probe_right_is_granted_by_default(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path))
    assert not rbac.can(JOB, "list", "pods", namespace="shop")


def test_network_faults_and_their_recovery(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"network": {"namespaces": ["shop"]}}}))
    group = "chaos-mesh.org"
    for verb in ("get", "create", "delete"):
        assert rbac.can(JOB, verb, "networkchaos", group=group, namespace="shop")
        assert not rbac.can(JOB, verb, "networkchaos", group=group, namespace="default")
    assert rbac.can(JOB, "list", "pods", namespace="shop")
    # Being allowed to slow a namespace's traffic does not allow killing its pods.
    assert not rbac.can(JOB, "delete", "pods", namespace="shop")
    assert not rbac.can(JOB, "create", "podchaos", group=group, namespace="shop")
    # tremor recover runs in the runner, so it may delete a NetworkChaos a dead Job left.
    assert rbac.can(RUNNER, "delete", "networkchaos", group=group, namespace="shop")
    assert not rbac.can(RUNNER, "create", "networkchaos", group=group, namespace="shop")


def test_the_api_server_peer_is_a_separate_opt_in(tmp_path: Path) -> None:
    network = {"namespaces": ["shop"]}
    hooks = ("validatingwebhookconfigurations", "mutatingwebhookconfigurations")
    admission, discovery = "admissionregistration.k8s.io", "discovery.k8s.io"

    off = Rbac(render(tmp_path, {"faults": {"network": network}}))
    assert not off.can(JOB, "list", hooks[0], group=admission)
    assert not off.can(JOB, "list", "endpointslices", group=discovery, namespace="default")

    on = Rbac(render(tmp_path, {"faults": {"network": {**network, "apiServer": True}}}))
    for hook in hooks:
        assert on.can(JOB, "list", hook, group=admission)
        assert not on.can(JOB, "patch", hook, group=admission)
        assert not on.can(RUNNER, "list", hook, group=admission)
    # Where the API server is, and nothing about any other Service there.
    assert on.can(JOB, "list", "endpointslices", group=discovery, namespace="default")
    assert on.can(JOB, "get", "services", namespace="default", name="kubernetes")
    assert not on.can(JOB, "get", "services", namespace="default", name="other")
    # Which pods answer for a webhook.
    assert on.can(JOB, "get", "services", namespace="shop", name="hook")
    assert not on.can(JOB, "get", "services", namespace="other", name="hook")


def test_the_api_server_peer_needs_a_namespace(tmp_path: Path) -> None:
    values = {**base_values(), "faults": {"network": {"apiServer": True}}}
    result = render_raw(values, tmp_path)
    assert result.returncode != 0
    assert "faults.network.namespaces" in result.stderr


def test_network_faults_refuse_protected_namespaces(tmp_path: Path) -> None:
    values = {**base_values(), "faults": {"network": {"namespaces": ["kube-system"]}}}
    result = render_raw(values, tmp_path)
    assert result.returncode != 0
    assert "kube-system" in result.stderr


def test_pod_stress_and_its_recovery(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"podStress": {"namespaces": ["shop"]}}}))
    group = "chaos-mesh.org"
    for verb in ("get", "create", "delete"):
        assert rbac.can(JOB, verb, "stresschaos", group=group, namespace="shop")
        assert not rbac.can(JOB, verb, "stresschaos", group=group, namespace="default")
    assert rbac.can(JOB, "list", "pods", namespace="shop")
    # Being allowed to stress a namespace's pods does not allow killing them.
    assert not rbac.can(JOB, "delete", "pods", namespace="shop")
    assert not rbac.can(JOB, "create", "podchaos", group=group, namespace="shop")
    # tremor recover runs in the runner, so it may delete a StressChaos a dead Job left.
    assert rbac.can(RUNNER, "delete", "stresschaos", group=group, namespace="shop")
    assert not rbac.can(RUNNER, "create", "stresschaos", group=group, namespace="shop")


def test_pod_stress_refuses_protected_namespaces(tmp_path: Path) -> None:
    values = {**base_values(), "faults": {"podStress": {"namespaces": ["kube-system"]}}}
    result = render_raw(values, tmp_path)
    assert result.returncode != 0
    assert "kube-system" in result.stderr


def test_node_faults_are_off_until_enabled_one_by_one(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"nodeCordon": {"enabled": True}}}))
    assert rbac.can(JOB, "patch", "nodes")
    assert not rbac.can(JOB, "create", "pods/eviction", namespace="shop")
    # Uncordoning is the only node undo the runner can do.
    assert rbac.can(RUNNER, "patch", "nodes")
    assert not rbac.can(RUNNER, "create", "pods/eviction", namespace="shop")

    rbac = Rbac(render(tmp_path, {"faults": {"nodeDrain": {"enabled": True}}}))
    assert rbac.can(JOB, "create", "pods/eviction", namespace="shop")
    assert rbac.can(JOB, "patch", "nodes")

    rbac = Rbac(render(tmp_path, {"faults": {"nodeStop": {"enabled": True}}}))
    assert rbac.can(JOB, "list", "nodes")
    assert not rbac.can(JOB, "patch", "nodes")
    assert not rbac.can(RUNNER, "patch", "nodes")


def test_service_account_annotations_reach_the_job_account(tmp_path: Path) -> None:
    """node-stop needs cloud credentials, which come from workload identity."""
    note = {"eks.amazonaws.com/role-arn": "arn:aws:iam::111122223333:role/tremor-node-stop"}
    docs = render(tmp_path, {"serviceAccounts": {"job": {"annotations": note}}})
    assert named(docs, "ServiceAccount", "tremor-job")["metadata"]["annotations"] == note


def test_the_tool_config_cannot_be_changed_by_tremor_itself(tmp_path: Path) -> None:
    """Both accounts manage ledger ConfigMaps, so a policy keeps them off the tool config."""
    docs = render(tmp_path)
    policy = named(docs, "ValidatingAdmissionPolicy", f"tremor-{NAMESPACE}-config-guard")
    binding = named(docs, "ValidatingAdmissionPolicyBinding", f"tremor-{NAMESPACE}-config-guard")
    assert binding["spec"]["policyName"] == policy["metadata"]["name"]
    assert binding["spec"]["validationActions"] == ["Deny"]
    text = json.dumps(policy)
    assert "tremor-config" in text
    assert "system:serviceaccount:tremor-system:tremor-runner" in text
    assert "system:serviceaccount:tremor-system:tremor-job" in text


# The tool config


def test_tool_config_from_the_fork_is_kept_and_wired_to_the_chart(tmp_path: Path) -> None:
    fork = {"protectedNamespaces": ["payments"], "approvals": {"approvers": ["alice"]}}
    docs = render(
        tmp_path,
        {
            "config": {"toolConfig": yaml.safe_dump(fork)},
            "credentials": {"existingSecret": "sinks"},
        },
    )
    data = _tool_config(docs)
    config = ToolConfig.model_validate(data)
    assert config.protected_namespaces == ["payments"]
    assert config.runner.job_service_account == "tremor-job"
    assert config.runner.config_map == "tremor-config"
    assert config.runner.credentials_secret == "sinks"  # noqa: S105
    assert config.ledger.namespace == NAMESPACE


def test_default_tool_config_passes_the_schema(tmp_path: Path) -> None:
    ToolConfig.model_validate(_tool_config(render(tmp_path)))


def test_a_fork_config_that_contradicts_the_chart_is_refused(tmp_path: Path) -> None:
    fork = {"runner": {"jobServiceAccount": "someone-else"}}
    values = {**base_values(), "config": {"toolConfig": yaml.safe_dump(fork)}}
    result = render_raw(values, tmp_path)
    assert result.returncode != 0
    assert "jobServiceAccount" in result.stderr


def test_config_changes_restart_the_runner(tmp_path: Path) -> None:
    a = _deployment(render(tmp_path, {"config": {"toolConfig": "protectedNamespaces: [a]\n"}}))
    b = _deployment(render(tmp_path, {"config": {"toolConfig": "protectedNamespaces: [b]\n"}}))
    key = "checksum/config"
    assert (
        a["spec"]["template"]["metadata"]["annotations"][key]
        != b["spec"]["template"]["metadata"]["annotations"][key]
    )


def test_the_example_values_for_forks_render(tmp_path: Path) -> None:
    example = ROOT / "config" / "helm-values.example.yaml"
    values = yaml.safe_load(example.read_text(encoding="utf-8"))
    values["image"]["digest"] = "sha256:" + "b" * 64
    render(tmp_path, values)


# Network policy


def test_network_policies_deny_ingress_and_limit_egress(tmp_path: Path) -> None:
    docs = render(tmp_path)
    policies = {p["metadata"]["name"]: p for p in of_kind(docs, "NetworkPolicy")}
    assert set(policies) == {"tremor-runner", "tremor-job"}
    for policy in policies.values():
        spec = policy["spec"]
        assert sorted(spec["policyTypes"]) == ["Egress", "Ingress"]
        assert spec.get("ingress", []) == []
        ports = {p.get("port") for rule in spec["egress"] for p in rule.get("ports", [])}
        assert {53, 443, 6443} <= ports
    assert policies["tremor-runner"]["spec"]["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "tremor",
        "app.kubernetes.io/component": "runner",
    }
    # The labels the runner puts on every run Job's pod (tremor.controller.MANAGED_BY).
    assert policies["tremor-job"]["spec"]["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "tremor",
        "app.kubernetes.io/component": "run",
    }


def test_job_egress_for_probes_and_sinks_is_added_by_the_fork(tmp_path: Path) -> None:
    rule = {
        "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "shop"}}}],
        "ports": [{"port": 8080, "protocol": "TCP"}],
    }
    docs = render(tmp_path, {"networkPolicy": {"job": {"extraEgress": [rule]}}})
    assert rule in named(docs, "NetworkPolicy", "tremor-job")["spec"]["egress"]
    assert rule not in named(docs, "NetworkPolicy", "tremor-runner")["spec"]["egress"]


def test_the_timer_of_a_tcp_fault_reaches_only_the_listed_namespaces(tmp_path: Path) -> None:
    from tremor.toxic_timer import COMPONENT

    spec = named(render(tmp_path, TOXIPROXY), "NetworkPolicy", "tremor-toxic-timer")["spec"]
    assert spec["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "tremor",
        "app.kubernetes.io/component": COMPONENT,
    }
    assert sorted(spec["policyTypes"]) == ["Egress", "Ingress"]
    assert spec["ingress"] == []
    # No DNS and no Kubernetes API: it is given addresses, and has no credentials.
    (rule,) = spec["egress"]
    assert rule["to"] == [
        {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "shop"}}}
    ]


def test_network_policies_can_be_turned_off(tmp_path: Path) -> None:
    assert of_kind(render(tmp_path, {"networkPolicy": {"enabled": False}}), "NetworkPolicy") == []


# Cluster-enforced guard rails


def _policy(docs: list[dict[str, Any]], name: str) -> dict[str, Any]:
    policy = named(docs, "ValidatingAdmissionPolicy", f"tremor-{NAMESPACE}-{name}")
    binding = named(docs, "ValidatingAdmissionPolicyBinding", f"tremor-{NAMESPACE}-{name}")
    assert binding["spec"]["policyName"] == policy["metadata"]["name"]
    assert binding["spec"]["validationActions"] == ["Deny"]
    assert policy["spec"]["failurePolicy"] == "Fail"
    return policy


def _expressions(policy: dict[str, Any]) -> str:
    return "\n".join(v["expression"] for v in policy["spec"]["validations"])


def test_every_policy_matches_only_tremors_own_accounts(tmp_path: Path) -> None:
    """A guard rail for Tremor must never block anyone else's deletes."""
    policies = of_kind(render(tmp_path), "ValidatingAdmissionPolicy")
    assert len(policies) == 12
    for policy in policies:
        (condition,) = policy["spec"]["matchConditions"]
        assert "request.userInfo.username in" in condition["expression"]
        assert f"system:serviceaccount:{NAMESPACE}:tremor-" in condition["expression"]


def test_deletes_and_evictions_need_a_labelled_namespace(tmp_path: Path) -> None:
    policy = _policy(render(tmp_path), "fault-guard")
    rules = {
        (op, resource)
        for r in policy["spec"]["matchConstraints"]["resourceRules"]
        for op in r["operations"]
        for resource in r["resources"]
    }
    assert rules == {("DELETE", "pods"), ("CREATE", "pods/eviction")}
    assert f"{api_group()}/chaos" in _expressions(policy)
    # A label cannot open the system namespaces or Tremor's own.
    for ns in ("kube-system", "kube-public", "kube-node-lease", NAMESPACE):
        assert ns in _expressions(policy)


@pytest.mark.parametrize(
    ("guard", "resources"),
    [
        ("scale-guard", ["deployments/scale", "statefulsets/scale"]),
        ("restart-guard", ["deployments", "statefulsets"]),
    ],
)
def test_workload_changes_need_a_labelled_namespace(
    tmp_path: Path, guard: str, resources: list[str]
) -> None:
    policy = _policy(render(tmp_path), guard)
    (rule,) = policy["spec"]["matchConstraints"]["resourceRules"]
    assert rule["apiGroups"] == ["apps"]
    assert rule["operations"] == ["UPDATE"]
    assert rule["resources"] == resources
    assert f"{api_group()}/chaos" in _expressions(policy)
    for ns in ("kube-system", "kube-public", "kube-node-lease", NAMESPACE):
        assert ns in _expressions(policy)


def test_the_istio_guard_covers_every_write_to_a_virtual_service(tmp_path: Path) -> None:
    policy = _policy(render(tmp_path), "istio-guard")
    (rule,) = policy["spec"]["matchConstraints"]["resourceRules"]
    assert rule["apiGroups"] == ["networking.istio.io"]
    assert rule["operations"] == ["CREATE", "UPDATE", "DELETE"]
    assert rule["resources"] == ["virtualservices"]
    assert f"{api_group()}/chaos" in _expressions(policy)
    for ns in ("kube-system", "kube-public", "kube-node-lease", NAMESPACE):
        assert ns in _expressions(policy)


def test_the_litmus_guard_lets_through_every_setting_the_engine_uses(
    tmp_path: Path, valid_yaml: str
) -> None:
    from tremor.engines.litmus_faults import destinations, litmus_fault
    from tremor.schema import experiment_from_document

    policy = _policy(render(tmp_path), "litmus-guard")
    variables = {v["name"]: v["expression"] for v in policy["spec"]["variables"]}
    settings = json.loads(variables["settings"])
    data = yaml.safe_load(valid_yaml)
    used = set()
    for fault in (
        {"type": "container-kill", "container": "web"},
        {"type": "pod-stress", "stressor": "cpu", "workers": 1, "load": 5},
        {"type": "pod-stress", "stressor": "memory", "workers": 1, "size": "1MiB"},
        {"type": "network-latency", "latency": "1s", "jitter": "5ms"},
        {"type": "network-loss", "percent": 0.123456789012},
        {"type": "network-bandwidth", "rate": "10gbit"},
    ):
        experiment = experiment_from_document({**data, "fault": fault})
        made = litmus_fault(experiment, container="web", seconds=4000)
        assert f'"{made.experiment}"' in _expressions(policy)
        for name, value in made.env.items():
            assert re.search(settings[name], value), (name, value)
            used.add(name)
    assert used == set(settings)
    ips = destinations(["10.0.0.1", "10.0.0.0/8", "192.0.2.1:6443"])
    assert re.search(settings["DESTINATION_IPS"], ips)


def test_the_toxiproxy_guard_limits_calls_to_toxics(tmp_path: Path) -> None:
    policy = _policy(render(tmp_path), "toxiproxy-guard")
    (rule,) = policy["spec"]["matchConstraints"]["resourceRules"]
    assert rule["apiGroups"] == [""]
    # Every call to a pod is a CONNECT to admission, whatever its HTTP method.
    assert rule["operations"] == ["CONNECT"]
    assert rule["resources"] == ["pods/proxy"]
    text = _expressions(policy)
    assert f"{api_group()}/chaos" in text
    # Whoever may read a proxy by its path could delete it, so only its toxics are open.
    assert "'^/(version|proxies/[A-Za-z0-9][A-Za-z0-9._-]*/toxics)$'" in text
    for ns in ("kube-system", "kube-public", "kube-node-lease", NAMESPACE):
        assert ns in text


def test_the_guards_agree_with_the_toxics_and_the_timer(tmp_path: Path) -> None:
    from tremor.toxic_timer import COMMAND, COMPONENT, TOXIC_PREFIX

    docs = render(tmp_path)
    assert f"/toxics/{TOXIC_PREFIX}" in json.dumps(_policy(docs, "toxiproxy-guard"))
    guard = _policy(docs, "toxic-timer-guard")
    (rule,) = guard["spec"]["matchConstraints"]["resourceRules"]
    assert (rule["operations"], rule["resources"]) == (["CREATE", "UPDATE", "DELETE"], ["jobs"])
    text = _expressions(guard)
    assert f"c.args[0] == '{COMMAND}'" in text
    assert f"'{COMPONENT}'" in text
    image = _deployment(docs)["spec"]["template"]["spec"]["containers"][0]["image"]
    assert image in text


def test_the_restart_guard_and_the_engine_agree_on_the_annotation(tmp_path: Path) -> None:
    from tremor.engines.workloads import RESTART_ANNOTATION

    assert RESTART_ANNOTATION in json.dumps(_policy(render(tmp_path), "restart-guard"))


def test_the_chaos_label_follows_the_owner(tmp_path: Path) -> None:
    text = _expressions(_policy(render(tmp_path, {"owner": "Acme"}), "fault-guard"))
    assert "tremor.acme.github.io/chaos" in text
    assert f"{api_group()}/chaos" not in text


def test_the_fault_guard_covers_every_namespace(tmp_path: Path) -> None:
    binding = named(
        render(tmp_path), "ValidatingAdmissionPolicyBinding", f"tremor-{NAMESPACE}-fault-guard"
    )
    assert "matchResources" not in binding["spec"]


def test_chaos_mesh_objects_are_held_to_the_same_label(tmp_path: Path) -> None:
    """Chaos Mesh does the delete, so the PodChaos is where Tremor can be stopped."""
    policy = _policy(render(tmp_path), "chaos-mesh-guard")
    (rule,) = policy["spec"]["matchConstraints"]["resourceRules"]
    assert rule["apiGroups"] == ["chaos-mesh.org"]
    assert "DELETE" not in rule["operations"]  # undoing a fault is never blocked
    assert f"{api_group()}/chaos" in _expressions(policy)
    assert "object.spec.selector.namespaces" in _expressions(policy)
    # A NetworkChaos also acts on the pods at the other end, so they are held to it too.
    assert "object.spec.target.selector.namespaces" in _expressions(policy)


def test_run_jobs_are_pinned_to_the_charts_image_and_command(tmp_path: Path) -> None:
    docs = render(tmp_path)
    policy = _policy(docs, "job-guard")
    image = _deployment(docs)["spec"]["template"]["spec"]["containers"][0]["image"]
    text = _expressions(policy)
    assert image in text
    assert "run-resource" in text
    assert "tremor-job" in text


def test_the_job_guard_allows_only_the_configured_reports_claim(tmp_path: Path) -> None:
    tool_config = "reports:\n  volume:\n    claim: acme-reports\n"
    docs = render(tmp_path, {"config": {"toolConfig": tool_config}})
    text = _expressions(_policy(docs, "job-guard"))
    assert "v.persistentVolumeClaim.claimName == 'acme-reports'" in text


def test_the_job_guard_allows_no_claim_when_reports_have_no_volume(tmp_path: Path) -> None:
    tool_config = "reports:\n  bucket:\n    name: acme-chaos\n    region: eu-west-1\n"
    for values in ({}, {"config": {"toolConfig": tool_config}}):
        assert "persistentVolumeClaim" not in _expressions(
            _policy(render(tmp_path, values), "job-guard")
        )


def test_the_job_guard_follows_a_job_image_in_the_tool_config(tmp_path: Path) -> None:
    config = "runner: {jobImage: 'registry.example/other@sha256:abc'}"
    docs = render(tmp_path, {"config": {"toolConfig": config}})
    assert "registry.example/other@sha256:abc" in _expressions(_policy(docs, "job-guard"))


def test_tremors_accounts_cannot_touch_the_kill_switch(tmp_path: Path) -> None:
    from tremor.killswitch import KILL_SWITCH_NAME

    text = _expressions(_policy(render(tmp_path), "config-guard"))
    assert KILL_SWITCH_NAME in text
    assert "tremor-config" in text


def test_both_accounts_can_read_the_kill_switch(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path))
    for who in (RUNNER, JOB):
        assert rbac.can(who, "get", "configmaps", namespace=NAMESPACE)


def test_guard_rails_can_be_left_to_another_policy_engine(tmp_path: Path) -> None:
    docs = render(tmp_path, {"guardRails": {"enabled": False}})
    names = {d["metadata"]["name"] for d in of_kind(docs, "ValidatingAdmissionPolicy")}
    assert names == {f"tremor-{NAMESPACE}-config-guard"}


# Owner and API group values


def _env(docs: list[dict[str, Any]]) -> dict[str, str | None]:
    (container,) = _deployment(docs)["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e.get("value") for e in container["env"]}


def _crd_groups(docs: list[dict[str, Any]]) -> set[str]:
    return {d["spec"]["group"] for d in of_kind(docs, "CustomResourceDefinition")}


def test_owner_value_sets_the_group_everywhere(tmp_path: Path) -> None:
    docs = render(tmp_path, {"owner": "Acme-Corp"})
    group = "tremor.acme-corp.github.io"
    assert _crd_groups(docs) == {group}
    for crd in of_kind(docs, "CustomResourceDefinition"):
        assert crd["metadata"]["name"] == f"{crd['spec']['names']['plural']}.{group}"
        assert api_group() not in json.dumps(crd)
    rbac = Rbac(docs)
    assert rbac.can(RUNNER, "list", "experiments", group=group, namespace=NAMESPACE)
    assert not rbac.can(RUNNER, "list", "experiments", group=api_group(), namespace=NAMESPACE)
    env = _env(docs)
    assert env["TREMOR_OWNER"] == "Acme-Corp"
    assert env["TREMOR_API_GROUP"] == group
    config = _tool_config(docs)
    assert config["owner"] == "Acme-Corp"
    assert config["apiGroup"] == group
    labels = {k for d in of_kind(docs, "ClusterRole") for k in (d["metadata"].get("labels") or {})}
    assert f"{group}/fault" in labels


def test_api_group_value_wins_over_owner(tmp_path: Path) -> None:
    docs = render(tmp_path, {"owner": "acme", "apiGroup": "chaos.acme.example"})
    assert _crd_groups(docs) == {"chaos.acme.example"}
    assert _env(docs)["TREMOR_API_GROUP"] == "chaos.acme.example"
    assert _env(docs)["TREMOR_OWNER"] == "acme"


def test_without_values_the_generated_group_is_used(tmp_path: Path) -> None:
    docs = render(tmp_path)
    assert _crd_groups(docs) == {api_group()}
    assert _env(docs)["TREMOR_API_GROUP"] == api_group()
    assert "TREMOR_OWNER" not in _env(docs)


def test_owner_and_group_from_the_fork_tool_config_are_used(tmp_path: Path) -> None:
    fork = yaml.safe_dump({"owner": "acme"})
    docs = render(tmp_path, {"config": {"toolConfig": fork}})
    assert _crd_groups(docs) == {"tremor.acme.github.io"}
    assert _env(docs)["TREMOR_OWNER"] == "acme"
    fork = yaml.safe_dump({"apiGroup": "chaos.acme.example"})
    assert _crd_groups(render(tmp_path, {"config": {"toolConfig": fork}})) == {"chaos.acme.example"}


def test_values_that_contradict_the_tool_config_are_refused(tmp_path: Path) -> None:
    for key, value in (("owner", "other"), ("apiGroup", "chaos.other.example")):
        fork = yaml.safe_dump({key: "acme" if key == "owner" else "chaos.acme.example"})
        values = {**base_values(), key: value, "config": {"toolConfig": fork}}
        result = render_raw(values, tmp_path)
        assert result.returncode != 0, key
        assert key in result.stderr


def test_bad_owner_or_group_is_refused(tmp_path: Path) -> None:
    for values in (
        {"owner": "-acme"},
        {"owner": "a" * 40},
        {"apiGroup": "nodot"},
        {"apiGroup": "Chaos.Acme.Example"},
        {"apiGroup": "tremor.k8s.io"},
        {"apiGroup": "tremor.kubernetes.io"},
    ):
        assert render_raw({**base_values(), **values}, tmp_path).returncode != 0, values


# Telemetry


def _telemetry(**sections: Any) -> dict[str, Any]:
    return {"config": {"toolConfig": yaml.safe_dump({"telemetry": sections})}}


def _runner_container(docs: list[dict[str, Any]]) -> dict[str, Any]:
    deployment = named(docs, "Deployment", "tremor-runner")
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return dict(container)


def test_metrics_are_off_by_default(tmp_path: Path) -> None:
    docs = render(tmp_path)
    assert "ports" not in _runner_container(docs)
    assert named(docs, "NetworkPolicy", "tremor-runner")["spec"].get("ingress", []) == []
    assert of_kind(docs, "PodMonitor") == []


def test_metrics_open_only_their_port_to_named_scrapers(tmp_path: Path) -> None:
    peer = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}}}
    values = {**_telemetry(metrics={"port": 9500}), "metrics": {"scrapeFrom": [peer]}}
    docs = render(tmp_path, values)
    assert _runner_container(docs)["ports"] == [
        {"name": "metrics", "containerPort": 9500, "protocol": "TCP"}
    ]
    policy = named(docs, "NetworkPolicy", "tremor-runner")
    assert policy["spec"]["ingress"] == [
        {"from": [peer], "ports": [{"port": 9500, "protocol": "TCP"}]}
    ]
    assert named(docs, "NetworkPolicy", "tremor-job")["spec"].get("ingress", []) == []


def test_metrics_without_a_scraper_stay_closed(tmp_path: Path) -> None:
    docs = render(tmp_path, _telemetry(metrics={}))
    assert _runner_container(docs)["ports"][0]["containerPort"] == MetricsSettings().port
    assert named(docs, "NetworkPolicy", "tremor-runner")["spec"].get("ingress", []) == []


def test_a_pod_monitor_scrapes_every_replica(tmp_path: Path) -> None:
    monitor = {"enabled": True, "labels": {"release": "prometheus"}, "interval": "30s"}
    values = {**_telemetry(metrics={}), "metrics": {"podMonitor": monitor}}
    (found,) = of_kind(render(tmp_path, values), "PodMonitor")
    assert found["metadata"]["labels"]["release"] == "prometheus"
    assert found["spec"]["selector"]["matchLabels"]["app.kubernetes.io/component"] == "runner"
    assert found["spec"]["podMetricsEndpoints"] == [
        {"port": "metrics", "path": "/metrics", "interval": "30s"}
    ]


def test_a_pod_monitor_needs_metrics_in_the_tool_config(tmp_path: Path) -> None:
    values = {**base_values(), "metrics": {"podMonitor": {"enabled": True}}}
    result = render_raw(values, tmp_path)
    assert result.returncode != 0
    assert "telemetry.metrics" in result.stderr


def test_events_may_be_created_only_where_faults_are(tmp_path: Path) -> None:
    faults = {
        "podDelete": {"namespaces": ["shop"]},
        "podDeleteChaosMesh": {"namespaces": ["cart"]},
        "network": {"namespaces": ["pay"]},
        "podStress": {"namespaces": ["search"]},
        "scaleDown": {"namespaces": ["api"]},
        "rolloutRestart": {"namespaces": ["web"]},
        "envoyGateway": {"namespaces": ["edge"]},
        "istio": {"namespaces": ["mesh"]},
        "litmus": {"namespaces": ["bus"]},
        "toxiproxy": {"namespaces": ["cache"]},
    }
    # A new namespaced fault belongs in this test.
    defaults = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))["faults"]
    assert set(faults) == {name for name, fault in defaults.items() if "namespaces" in fault}
    rbac = Rbac(render(tmp_path, {"faults": faults}))
    for ns in ("shop", "cart", "pay", "search", "api", "web", "edge", "mesh", "bus", "cache"):
        assert rbac.can(JOB, "create", "events", namespace=ns)
        assert not rbac.can(JOB, "patch", "events", namespace=ns)
        assert not rbac.can(RUNNER, "create", "events", namespace=ns)
    assert not rbac.can(JOB, "create", "events", namespace="default")


@pytest.mark.parametrize(
    "fault", ["nodeCordon", "nodeDrain", "nodeStop", "hostStress", "runtimeOutage"]
)
def test_node_events_are_granted_in_the_default_namespace_alone(tmp_path: Path, fault: str) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {fault: {"enabled": True}}}))
    assert rbac.can(JOB, "create", "events", namespace="default")
    assert not rbac.can(JOB, "create", "events", namespace="shop")


def test_events_turned_off_are_not_granted(tmp_path: Path) -> None:
    faults = {"podDelete": {"namespaces": ["shop"]}, "nodeDrain": {"enabled": True}}
    rbac = Rbac(render(tmp_path, {**_telemetry(events=False), "faults": faults}))
    assert not rbac.can(JOB, "create", "events", namespace="shop")
    assert not rbac.can(JOB, "create", "events", namespace="default")


def test_change_windows_survive_the_chart(tmp_path: Path) -> None:
    """Helm rewrites the tool config, and reads times and dates by other rules than Python."""
    text = """
changeWindows:
  timeZone: Europe/Dublin
  allowed: [{name: office, days: [mon, tue], start: "10:00", end: "16:00"}]
  freezes: [{name: year-end, from: 2026-12-18, to: 2027-01-04}]
"""
    docs = render(tmp_path, {"config": {"toolConfig": text}})
    rendered = yaml.safe_load(named(docs, "ConfigMap", "tremor-config")["data"]["config.yaml"])
    config = ToolConfig.model_validate(rendered)
    assert config.change_windows == ToolConfig.model_validate(yaml.safe_load(text)).change_windows


POD_FAULTS = ("podDelete", "podDeleteChaosMesh", "network", "podStress")


def test_envoy_gateway_faults_and_their_recovery(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {"envoyGateway": {"namespaces": ["shop"]}}}))
    policy = {"group": "gateway.envoyproxy.io", "namespace": "shop"}
    for verb in ("get", "list", "create", "delete"):
        assert rbac.can(JOB, verb, "backendtrafficpolicies", **policy)
        elsewhere = {**policy, "namespace": "default"}
        assert not rbac.can(JOB, verb, "backendtrafficpolicies", **elsewhere)
    # A policy somebody else owns is never changed, and neither is a route.
    for verb in ("update", "patch"):
        assert not rbac.can(JOB, verb, "backendtrafficpolicies", **policy)
    routes = {"group": "gateway.networking.k8s.io", "namespace": "shop"}
    for kind in ("httproutes", "grpcroutes"):
        assert rbac.can(JOB, "get", kind, **routes)
        for verb in ("create", "update", "patch", "delete"):
            assert not rbac.can(JOB, verb, kind, **routes)
    assert rbac.can(JOB, "get", "services", namespace="shop")
    assert rbac.can(JOB, "list", "pods", namespace="shop")
    assert rbac.can(JOB, "get", "deployments", group="apps", namespace="shop")
    assert not rbac.can(JOB, "delete", "pods", namespace="shop")
    # tremor recover runs in the runner, so it may delete a policy a dead Job left.
    assert rbac.can(RUNNER, "delete", "backendtrafficpolicies", **policy)
    assert not rbac.can(RUNNER, "create", "backendtrafficpolicies", **policy)


def test_envoy_gateway_faults_refuse_protected_namespaces(tmp_path: Path) -> None:
    values = {**base_values(), "faults": {"envoyGateway": {"namespaces": ["kube-system"]}}}
    result = render_raw(values, tmp_path)
    assert result.returncode != 0
    assert "kube-system" in result.stderr


def test_tremor_may_only_make_policies_that_are_faults(tmp_path: Path) -> None:
    """The right to create one would otherwise be the right to reroute or throttle traffic."""
    policy = _policy(render(tmp_path), "envoy-gateway-guard")
    (rule,) = policy["spec"]["matchConstraints"]["resourceRules"]
    assert rule["apiGroups"] == ["gateway.envoyproxy.io"]
    assert rule["operations"] == ["CREATE", "UPDATE", "DELETE"]
    text = _expressions(policy)
    assert f"{api_group()}/chaos" in text
    assert "faultInjection" in text
    # Deleting is how the fault is undone, so it needs no label on the namespace, but only
    # Tremor's own policies may go.
    assert "app.kubernetes.io/managed-by" in text


@pytest.mark.parametrize("fault", [*POD_FAULTS, "scaleDown", "rolloutRestart"])
def test_pod_faults_can_find_their_pods_and_read_the_budgets(tmp_path: Path, fault: str) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {fault: {"namespaces": ["shop"]}}}))
    for kind in ("deployments", "statefulsets"):
        assert rbac.can(JOB, "get", kind, group="apps", namespace="shop")
        assert not rbac.can(JOB, "get", kind, group="apps", namespace="default")
        if fault in POD_FAULTS:
            assert not rbac.can(JOB, "patch", kind, group="apps", namespace="shop")
    budgets = {"group": "policy", "namespace": "shop"}
    # Stress leaves pods running, so no budget is checked.
    assert rbac.can(JOB, "list", "poddisruptionbudgets", **budgets) == (fault != "podStress")
    for verb in ("create", "patch", "update", "delete"):
        assert not rbac.can(JOB, verb, "poddisruptionbudgets", **budgets)


@pytest.mark.parametrize(
    "fault", ["nodeCordon", "nodeDrain", "nodeStop", "hostStress", "runtimeOutage"]
)
def test_node_faults_can_watch_the_pods_of_a_workload(tmp_path: Path, fault: str) -> None:
    rbac = Rbac(render(tmp_path, {"faults": {fault: {"enabled": True}}}))
    for kind in ("deployments", "statefulsets"):
        assert rbac.can(JOB, "get", kind, group="apps", namespace="shop")
        assert not rbac.can(JOB, "patch", kind, group="apps", namespace="shop")
