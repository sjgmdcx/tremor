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
)


class FakeCluster:
    def __init__(self, missing: frozenset[str] = frozenset(), fail: str = "") -> None:
        self.calls: list[str] = []
        self.missing = missing
        self.fail = fail
        self.token_bodies: list[Any] = []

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
        return SimpleNamespace(status=SimpleNamespace(token="short-lived-token"))


def test_the_undo_step_is_recorded_for_the_decoy_range() -> None:
    action = decoy_undo_action("range", api_group="tremor.example.io")
    assert action.kind == DECOY_UNDO_KIND
    assert action.params["namespace"] == "range"
    assert action.params["policy"] == "tremor-dry-run-range"


def test_the_undoer_removes_the_binding_the_policy_and_the_namespace_in_that_order() -> None:
    cluster = FakeCluster()
    undo = delete_decoy_range_undoer(cluster, cluster)
    action = decoy_undo_action("range", api_group="tremor.example.io")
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
    result, _detail = undo(decoy_undo_action("range", api_group="tremor.example.io"))
    assert result == "already-undone"


def test_the_undoer_reports_a_failure_it_cannot_undo() -> None:
    cluster = FakeCluster(fail="policy:tremor-dry-run-range")
    undo = delete_decoy_range_undoer(cluster, cluster)
    result, detail = undo(decoy_undo_action("range", api_group="tremor.example.io"))
    assert result == "failed"
    assert "boom" in detail


def test_the_decoy_token_is_requested_for_ten_minutes_and_returned_in_memory() -> None:
    cluster = FakeCluster()
    token = mint_decoy_token(cluster, "range")
    assert token == "short-lived-token"
    (body,) = cluster.token_bodies
    assert body.spec.expiration_seconds == 600
