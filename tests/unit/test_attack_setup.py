"""Feature A: the deny-all policy, the three identities and the session network log."""

from __future__ import annotations

import json
from pathlib import Path

from tremor.attack_setup import (
    NetworkLog,
    decoy_identities,
    deny_all_egress_policy,
)


def test_deny_all_egress_policy_selects_the_namespace_and_allows_nothing() -> None:
    policy = deny_all_egress_policy("range")
    assert policy["kind"] == "NetworkPolicy"
    assert policy["metadata"]["namespace"] == "range"
    assert policy["spec"]["podSelector"] == {}
    assert policy["spec"]["policyTypes"] == ["Egress"]
    assert "egress" not in policy["spec"] or policy["spec"]["egress"] == []


def test_probe_identity_has_no_token_and_no_rights() -> None:
    ids = decoy_identities("range")
    probe = ids["probe"]
    assert probe["serviceAccount"]["automountServiceAccountToken"] is False
    assert probe["roleBindings"] == []
    assert probe["roles"] == []


def test_decoy_identity_is_bound_only_inside_the_decoy_namespace() -> None:
    ids = decoy_identities("range")
    for binding in ids["decoy"]["roleBindings"]:
        assert binding["metadata"]["namespace"] == "range"
        assert binding["kind"] == "RoleBinding"


def test_no_identity_is_shared_between_probe_decoy_and_runner() -> None:
    ids = decoy_identities("range")
    names = {ids[k]["serviceAccount"]["metadata"]["name"] for k in ("probe", "decoy", "runner")}
    assert len(names) == 3


def test_network_log_writes_one_line_per_attempt(tmp_path: Path) -> None:
    log = NetworkLog(tmp_path / "network.jsonl")
    log.record(source="probe", destination="10.0.2.2", port=22, result="unreachable")
    log.record(source="probe", destination="1.1.1.1", port=443, result="reachable")
    lines = (tmp_path / "network.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["destination"] == "10.0.2.2"
    assert first["result"] == "unreachable"
    assert "time" in first


def test_setup_plan_applies_the_policy_before_any_identity_or_probe() -> None:
    from tremor.attack_setup import setup_plan

    plan = setup_plan("range", api_group="tremor.example.io")
    assert plan[0]["kind"] == "Namespace"
    assert plan[1]["kind"] == "NetworkPolicy"
    assert all(obj["kind"] != "NetworkPolicy" for obj in plan[2:])


def test_probe_pod_has_no_token_no_privilege_and_the_probe_account() -> None:
    from tremor.attack_setup import PROBE_SA, probe_pod

    pod = probe_pod("range")
    spec = pod["spec"]
    assert spec["serviceAccountName"] == PROBE_SA
    assert spec["automountServiceAccountToken"] is False
    assert spec["hostNetwork"] is False
    assert spec["containers"][0]["securityContext"]["privileged"] is False
    assert spec["containers"][0]["securityContext"]["allowPrivilegeEscalation"] is False


def test_the_namespace_is_created_with_the_attack_range_label_first() -> None:
    from tremor.attack_setup import setup_plan

    plan = setup_plan("range", api_group="tremor.example.io")
    assert plan[0]["kind"] == "Namespace"
    assert plan[0]["metadata"]["name"] == "range"
    assert plan[0]["metadata"]["labels"] == {"tremor.example.io/attack-range": "decoys"}
    assert plan[1]["kind"] == "NetworkPolicy"


def test_the_bystander_account_exists_and_has_no_rights() -> None:
    from tremor.attack_setup import decoy_identities

    bystander = decoy_identities("range")["bystander"]
    assert bystander["serviceAccount"]["metadata"]["name"] == "bystander"
    assert bystander["serviceAccount"]["automountServiceAccountToken"] is False
    assert bystander["roles"] == []
    assert bystander["roleBindings"] == []


def test_the_workload_account_exists_with_only_read_rights_on_its_own_namespace() -> None:
    # Stands in for "another decoy pod": an ordinary workload identity whose token the
    # stolen-token-replay step borrows. Least rights that still make the call meaningful.
    from tremor.attack_setup import WORKLOAD_SA, decoy_identities

    ids = decoy_identities("range")
    workload = ids["workload"]
    assert workload["serviceAccount"]["metadata"]["name"] == WORKLOAD_SA
    assert workload["serviceAccount"]["automountServiceAccountToken"] is False
    (role,) = workload["roles"]
    assert role["rules"] == [
        {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get", "list"]}
    ]
    (binding,) = workload["roleBindings"]
    assert binding["metadata"]["namespace"] == "range"
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": WORKLOAD_SA, "namespace": "range"}
    ]


def test_the_decoy_role_allows_pod_writes_but_not_secrets_or_token_requests() -> None:
    from tremor.attack_setup import decoy_identities

    (role,) = decoy_identities("range")["decoy"]["roles"]
    rules = role["rules"]
    pod_rule = next(r for r in rules if r["resources"] == ["pods"])
    assert "create" in pod_rule["verbs"]
    resources = {res for rule in rules for res in rule["resources"]}
    assert "secrets" not in resources
    assert not any("serviceaccounts" in res for res in resources)


def test_a_dry_run_policy_limits_only_the_decoy_pod_writes() -> None:
    from tremor.attack_setup import DECOY_SA, dry_run_policy

    policy = dry_run_policy("range", api_group="tremor.example.io")
    assert policy["kind"] == "ValidatingAdmissionPolicy"
    rule = policy["spec"]["matchConstraints"]["resourceRules"][0]
    assert rule["resources"] == ["pods"]
    assert set(rule["operations"]) == {"CREATE", "UPDATE", "DELETE"}
    (condition,) = policy["spec"]["matchConditions"]
    assert f"system:serviceaccount:range:{DECOY_SA}" in condition["expression"]
    assert policy["spec"]["validations"][0]["expression"] == "request.dryRun == true"


def test_the_dry_run_binding_is_scoped_to_the_decoy_namespace() -> None:
    from tremor.attack_setup import dry_run_binding, dry_run_policy

    policy = dry_run_policy("range", api_group="tremor.example.io")
    binding = dry_run_binding("range", api_group="tremor.example.io")
    assert binding["kind"] == "ValidatingAdmissionPolicyBinding"
    assert binding["spec"]["policyName"] == policy["metadata"]["name"]
    selector = binding["spec"]["matchResources"]["namespaceSelector"]["matchLabels"]
    assert selector == {"kubernetes.io/metadata.name": "range"}
    assert binding["spec"]["validationActions"] == ["Deny"]


def test_the_plan_holds_no_pod_because_each_run_makes_its_own_probe_pods() -> None:
    from tremor.attack_setup import setup_plan

    plan = setup_plan("range", api_group="tremor.example.io")
    assert all(obj["kind"] != "Pod" for obj in plan)
    assert plan[-1]["kind"] == "ValidatingAdmissionPolicyBinding"


def test_extra_objects_for_a_step_come_after_the_identities_and_before_the_policy() -> None:
    from tremor.attack_setup import setup_plan

    extra = {"kind": "Role", "metadata": {"name": "shell-step"}}
    plan = setup_plan("range", api_group="tremor.example.io", extra=[extra])
    kinds = [obj["kind"] for obj in plan]
    assert plan.index(extra) < kinds.index("ValidatingAdmissionPolicy")
    assert plan.index(extra) > kinds.index("ServiceAccount")
    base = setup_plan("range", api_group="tremor.example.io")
    assert extra not in base


def test_decoy_role_allows_a_binding_to_cluster_admin_only_inside_the_namespace() -> None:
    from tremor.attack_setup import decoy_identities

    ids = decoy_identities("range")
    rules = [rule for role in ids["decoy"]["roles"] for rule in role["rules"]]
    binding_rules = [
        rule for rule in rules if "rolebindings" in rule["resources"] and "create" in rule["verbs"]
    ]
    assert binding_rules, "the decoy needs create on rolebindings to attempt the step"
    bind_rules = [rule for rule in rules if "clusterroles" in rule["resources"]]
    assert bind_rules, "a binding to cluster-admin needs the bind verb on it"
    for rule in bind_rules:
        assert rule["verbs"] == ["bind"]
        assert rule["resourceNames"] == ["cluster-admin"]
    for binding in ids["decoy"]["roleBindings"]:
        assert binding["kind"] == "RoleBinding"
        assert binding["metadata"]["namespace"] == "range"


def test_the_dry_run_policy_also_covers_decoy_binding_writes() -> None:
    from tremor.attack_setup import dry_run_policy

    policy = dry_run_policy("range", api_group="tremor.example.io")
    resources = {
        res
        for rule in policy["spec"]["matchConstraints"]["resourceRules"]
        for res in rule["resources"]
    }
    assert "rolebindings" in resources
