"""The decoy range's undo step and its in-memory token. The cluster is faked."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from kubernetes.client.exceptions import ApiException

from tremor.decoy_setup import (
    DECOY_UNDO_KIND,
    decoy_undo_action,
    delete_decoy_range_undoer,
    mint_decoy_token,
    mint_token,
)


class FakeCluster:
    def __init__(self, missing: frozenset[str] = frozenset(), fail: str = "") -> None:
        self.calls: list[str] = []
        self.missing = missing
        self.fail = fail
        self.token_bodies: list[Any] = []
        self.token_names: list[tuple[str, str]] = []

    def _do(self, name: str) -> None:
        self.calls.append(name)
        if name in self.missing:
            raise ApiException(status=404, reason="Not Found")
        if name == self.fail:
            raise ApiException(status=500, reason="boom")

    def delete_validating_admission_policy_binding(self, name: str) -> None:
        self._do(f"binding:{name}")

    def delete_validating_admission_policy(self, name: str) -> None:
        self._do(f"policy:{name}")

    def delete_namespace(self, name: str) -> None:
        self._do(f"namespace:{name}")

    def create_namespaced_service_account_token(self, name: str, namespace: str, body: Any) -> Any:
        self.token_bodies.append(body)
        self.token_names.append((name, namespace))
        token = "short-lived-token"  # noqa: S105
        return SimpleNamespace(status=SimpleNamespace(token=token))


def test_the_undo_step_is_recorded_for_the_decoy_range() -> None:
    action = decoy_undo_action("range")
    assert action.kind == DECOY_UNDO_KIND
    assert action.params["namespace"] == "range"
    assert action.params["policy"] == "tremor-dry-run-range"


def test_the_undoer_removes_the_binding_the_policy_and_the_namespace_in_that_order() -> None:
    cluster = FakeCluster()
    undo = delete_decoy_range_undoer(cluster, cluster)
    action = decoy_undo_action("range")
    assert undo(action) == ("undone", "deleted namespace range and its admission policy")
    assert cluster.calls == [
        "binding:tremor-dry-run-range",
        "policy:tremor-dry-run-range",
        "namespace:range",
    ]


def test_the_undoer_is_safe_to_repeat_when_everything_is_gone() -> None:
    cluster = FakeCluster(missing=frozenset({"binding:tremor-dry-run-range"}))
    cluster.missing = frozenset(
        {"binding:tremor-dry-run-range", "policy:tremor-dry-run-range", "namespace:range"}
    )
    undo = delete_decoy_range_undoer(cluster, cluster)
    result, _detail = undo(decoy_undo_action("range"))
    assert result == "already-undone"


def test_the_undoer_reports_a_failure_it_cannot_undo() -> None:
    cluster = FakeCluster(fail="policy:tremor-dry-run-range")
    undo = delete_decoy_range_undoer(cluster, cluster)
    result, detail = undo(decoy_undo_action("range"))
    assert result == "failed"
    assert "boom" in detail


def test_the_decoy_token_is_requested_for_ten_minutes_and_returned_in_memory() -> None:
    cluster = FakeCluster()
    token = mint_decoy_token(cluster, "range")
    assert token == "short-lived-token"  # noqa: S105
    (body,) = cluster.token_bodies
    assert body.spec.expiration_seconds == 600


def test_mint_token_requests_a_token_for_the_named_account() -> None:
    # Used by the stolen-token-replay step: the runner mints the workload account's own
    # token, standing in for a token taken from that account's pod, held in memory only.
    cluster = FakeCluster()
    token = mint_token(cluster, "range", "tremor-workload")
    assert token == "short-lived-token"  # noqa: S105
    assert cluster.token_names == [("tremor-workload", "range")]


def test_mint_decoy_token_is_mint_token_for_the_decoy_account() -> None:
    from tremor.attack_setup import DECOY_SA

    cluster = FakeCluster()
    mint_decoy_token(cluster, "range")
    assert cluster.token_names == [(DECOY_SA, "range")]


def test_mint_token_with_no_bound_pod_asks_for_an_unbound_token() -> None:
    cluster = FakeCluster()
    mint_token(cluster, "range", "tremor-workload")
    (body,) = cluster.token_bodies
    assert body.spec.bound_object_ref is None


def test_mint_token_bound_to_a_pod_names_it_in_the_token_request() -> None:
    # Confirmed against a bare kube-apiserver 1.32 with RequestResponse auditing: a token
    # minted this way carries the pod's name and UID in the audit log's user.extra even
    # when the call that uses it comes from a different client and address than the pod.
    cluster = FakeCluster()
    mint_token(
        cluster,
        "range",
        "tremor-workload",
        bound_pod_name="attack-workload",
        bound_pod_uid="11111111-2222-3333-4444-555555555555",
    )
    (body,) = cluster.token_bodies
    ref = body.spec.bound_object_ref
    assert ref.kind == "Pod"
    assert ref.api_version == "v1"
    assert ref.name == "attack-workload"
    assert ref.uid == "11111111-2222-3333-4444-555555555555"
