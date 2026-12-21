"""The runner manifests in deploy/runner: least privilege, Pod Security restricted, valid config."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from tremor.toolconfig import ToolConfig

from .psa import restricted_violations

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy" / "runner"


def _docs(name: str) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all((DEPLOY / name).read_text(encoding="utf-8")) if d]


def _kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d.get("kind") == kind]


def test_runner_pod_passes_pod_security_restricted() -> None:
    (deploy,) = _kind(_docs("runner.yaml"), "Deployment")
    assert restricted_violations(deploy["spec"]["template"]["spec"]) == []


def test_runner_is_not_a_single_point_of_failure() -> None:
    (deploy,) = _kind(_docs("runner.yaml"), "Deployment")
    assert deploy["spec"]["replicas"] >= 2
    assert deploy["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0


def test_no_wildcards_in_rbac() -> None:
    for doc in _kind(_docs("rbac.yaml"), "Role"):
        for rule in doc["rules"]:
            assert "*" not in rule.get("verbs", []), doc["metadata"]["name"]
            assert "*" not in rule.get("resources", []), doc["metadata"]["name"]
            assert "*" not in rule.get("apiGroups", []), doc["metadata"]["name"]


def test_runner_cannot_delete_pods_or_create_pods() -> None:
    (role,) = [
        d for d in _kind(_docs("rbac.yaml"), "Role") if d["metadata"]["name"] == "tremor-runner"
    ]
    for rule in role["rules"]:
        if "" in rule["apiGroups"] and "pods" in rule["resources"]:
            assert "delete" not in rule["verbs"]
            assert "create" not in rule["verbs"]


def test_job_service_account_is_separate_from_runner() -> None:
    sas = {d["metadata"]["name"] for d in _kind(_docs("rbac.yaml"), "ServiceAccount")}
    assert {"tremor-runner", "tremor-job"} <= sas
    deploy = _kind(_docs("runner.yaml"), "Deployment")[0]
    assert deploy["spec"]["template"]["spec"]["serviceAccountName"] == "tremor-runner"


def test_job_pod_rights_are_namespace_scoped_examples() -> None:
    roles = _kind(_docs("rbac.yaml") + _docs("job-target-rbac.example.yaml"), "Role")
    pod_roles = [r for r in roles if any("pods" in rule["resources"] for rule in r["rules"])]
    assert {r["metadata"]["namespace"] for r in pod_roles} <= {"tremor-system", "tremor-demo"}
    assert all(r["metadata"]["namespace"] != "kube-system" for r in pod_roles)


def test_shipped_config_passes_the_tool_config_schema() -> None:
    cm = _kind(_docs("tremor-config.yaml"), "ConfigMap")[0]
    config = ToolConfig.model_validate(yaml.safe_load(cm["data"]["config.yaml"]))
    assert config.runner.job_service_account == "tremor-job"
    assert config.allowed_contexts == ["in-cluster"]
