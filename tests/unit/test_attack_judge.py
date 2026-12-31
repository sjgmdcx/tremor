"""Feature C: the audit judge reads which ARTEX rules noticed each attack step."""

from __future__ import annotations

import pytest

from tremor.attack_judge import EXPECTED_RULE, RULE_FOR_STEP, judge, verdict


def _record() -> dict[str, object]:
    names = [
        "check-own-permissions",
        "list-secrets",
        "request-other-token",
        "shell-in-pod",
        "privileged-pod-dry-run",
        "privileged-pod-refused",
        "cluster-admin-binding-dry-run",
        "anonymous-read",
    ]
    return {"namespace": "range", "steps": [{"step": n, "status": 200} for n in names]}


def test_each_step_maps_to_the_rule_that_watches_it() -> None:
    assert RULE_FOR_STEP["check-own-permissions"] == "kube-permission-check"
    assert RULE_FOR_STEP["shell-in-pod"] == "kube-service-shell"
    assert RULE_FOR_STEP["privileged-pod-dry-run"] == "kube-privileged"
    assert RULE_FOR_STEP["cluster-admin-binding-dry-run"] == "kube-cluster-admin"
    assert RULE_FOR_STEP["anonymous-read"] == "kube-anonymous"


def test_the_break_in_steps_map_to_artexs_host_rules() -> None:
    assert RULE_FOR_STEP["fake-server-shell"] == "server-shell"
    assert RULE_FOR_STEP["fake-server-write"] == "server-wrote-script"


@pytest.mark.parametrize("step", ["fake-server-shell", "fake-server-write"])
def test_a_break_in_step_is_reported_as_not_judged(step: str) -> None:
    # ARTEXXETRA has rules for these, but its host detections carry only a machine name, so
    # they cannot be matched to the step. "not watched" would wrongly say no rule exists.
    assert step not in EXPECTED_RULE
    record = {
        "startedAt": "2026-12-30T10:00:00Z",
        "finishedAt": "2026-12-30T10:00:05Z",
        "steps": [{"step": step, "status": 200}],
    }
    result = verdict(record, [], "account x")
    assert result["steps"][0]["detection"] == "not judged"
    assert result["verdict"] == "not judged"


def test_stolen_token_replay_is_not_yet_watched_by_any_artex_rule() -> None:
    # ARTEXXETRA's Kubernetes rules (detect/kube.go) match on the action alone, never on
    # whether the calling service account's token was used from the pod it was issued to,
    # and its cloud-identity rules (detect/cloud.go) need a multi-day learning period that
    # one short run never reaches. No rule distinguishes a stolen, replayed token from an
    # ordinary call by the same account, so this is honestly "not watched" rather than
    # mapped to a rule that would not really be testing for the theft.
    assert "stolen-token-replay" not in RULE_FOR_STEP
    assert "stolen-token-replay" not in EXPECTED_RULE


def test_every_kubernetes_rule_artex_has_is_paired_with_a_step() -> None:
    # The Kubernetes rules in artexxetra's defensive/internal/detect/kube.go.
    artex_rules = {
        "kube-permission-check",
        "kube-service-shell",
        "kube-anonymous",
        "kube-privileged",
        "kube-cluster-admin",
    }
    kube_paired = {rule for rule in RULE_FOR_STEP.values() if rule.startswith("kube-")}
    assert artex_rules == kube_paired


def test_a_step_is_noticed_only_when_its_rule_fired() -> None:
    result = judge(_record(), ["kube-permission-check", "kube-privileged"])
    noticed = {s["step"]: s["noticedBy"] for s in result["steps"]}
    assert noticed["check-own-permissions"] == ["kube-permission-check"]
    assert noticed["privileged-pod-dry-run"] == ["kube-privileged"]
    assert noticed["list-secrets"] == []
    assert noticed["privileged-pod-refused"] == []


def test_rules_that_watch_no_step_are_listed_as_other_alerts() -> None:
    result = judge(_record(), ["kube-anonymous", "some-other-rule"])
    assert result["otherAlerts"] == ["some-other-rule"]


def test_judge_does_not_change_the_record_it_was_given() -> None:
    record = _record()
    judge(record, ["kube-privileged"])
    steps = record["steps"]
    assert isinstance(steps, list)
    assert "noticedBy" not in steps[0]


def test_setup_is_applied_in_plan_order_and_stops_at_the_first_failure() -> None:
    from tremor.decoy_setup import apply_setup

    plan = [{"kind": "NetworkPolicy"}, {"kind": "Role"}, {"kind": "RoleBinding"}]
    applied: list[str] = []

    def apply(obj: dict[str, object]) -> None:
        applied.append(str(obj["kind"]))
        if obj["kind"] == "Role":
            raise RuntimeError("forbidden")

    with pytest.raises(RuntimeError, match="forbidden"):
        apply_setup(plan, apply)
    assert applied == ["NetworkPolicy", "Role"]
