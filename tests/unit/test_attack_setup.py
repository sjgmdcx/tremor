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

    plan = setup_plan("range")
    assert plan[0]["kind"] == "NetworkPolicy"
    assert all(obj["kind"] != "NetworkPolicy" for obj in plan[1:])


def test_probe_pod_has_no_token_no_privilege_and_the_probe_account() -> None:
    from tremor.attack_setup import PROBE_SA, probe_pod

    pod = probe_pod("range")
    spec = pod["spec"]
    assert spec["serviceAccountName"] == PROBE_SA
    assert spec["automountServiceAccountToken"] is False
    assert spec["hostNetwork"] is False
    assert spec["containers"][0]["securityContext"]["privileged"] is False
    assert spec["containers"][0]["securityContext"]["allowPrivilegeEscalation"] is False


def test_decoy_role_allows_a_binding_to_cluster_admin_only_inside_the_namespace() -> None:
    ids = decoy_identities("range")
    rules = [rule for role in ids["decoy"]["roles"] for rule in role["rules"]]
    binding_rules = [
        rule
        for rule in rules
        if "rolebindings" in rule["resources"] and "create" in rule["verbs"]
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
