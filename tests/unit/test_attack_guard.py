"""Checks that must pass before an attack-step experiment may run."""

from __future__ import annotations

import pytest

from tremor.attack_guard import (
    GuardError,
    check_decoy_namespace,
    check_isolation,
)

GROUP = "tremor.example.github.io"


def test_isolation_passes_when_nothing_is_reachable() -> None:
    result = check_isolation([("this machine (SSH)", False), ("the internet", False)])
    assert result.ok
    assert result.reached == []


def test_isolation_fails_when_any_target_is_reachable() -> None:
    result = check_isolation([("this machine (SSH)", False), ("the internet", True)])
    assert not result.ok
    assert result.reached == ["the internet"]


def test_isolation_refuses_to_pass_with_no_probes() -> None:
    # No evidence of isolation is not isolation.
    result = check_isolation([])
    assert not result.ok


def test_decoy_namespace_passes_when_labelled_for_decoys() -> None:
    labels = {f"{GROUP}/attack-range": "decoys"}
    check_decoy_namespace("range", labels, api_group=GROUP)


@pytest.mark.parametrize("name", ["kube-system", "kube-public", "default", "kube-node-lease"])
def test_decoy_namespace_refuses_protected_names_even_when_labelled(name: str) -> None:
    labels = {f"{GROUP}/attack-range": "decoys"}
    with pytest.raises(GuardError, match="protected"):
        check_decoy_namespace(name, labels, api_group=GROUP)


def test_decoy_namespace_refuses_without_the_label() -> None:
    with pytest.raises(GuardError, match="attack-range"):
        check_decoy_namespace("range", {}, api_group=GROUP)


def test_decoy_namespace_refuses_a_wrong_label_value() -> None:
    labels = {f"{GROUP}/attack-range": "production"}
    with pytest.raises(GuardError, match="attack-range"):
        check_decoy_namespace("range", labels, api_group=GROUP)
