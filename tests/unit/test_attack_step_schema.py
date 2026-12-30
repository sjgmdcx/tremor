"""The attack-step fault: built-in steps only, nothing free-form."""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from tremor.schema import AttackStepFault, Fault

ADAPTER: TypeAdapter[Fault] = TypeAdapter(Fault)
STEPS = [
    "check-own-permissions",
    "list-secrets",
    "request-other-token",
    "shell-in-pod",
    "privileged-pod-dry-run",
    "privileged-pod-refused",
    "cluster-admin-binding-dry-run",
    "anonymous-read",
    "fake-server-shell",
    "fake-server-write",
]


def test_each_built_in_step_parses() -> None:
    for step in STEPS:
        fault = ADAPTER.validate_python({"type": "attack-step", "step": step})
        assert isinstance(fault, AttackStepFault)
        assert fault.step == step


def test_unknown_step_is_refused() -> None:
    with pytest.raises(ValidationError):
        ADAPTER.validate_python({"type": "attack-step", "step": "run-my-script"})


@pytest.mark.parametrize("field", ["command", "script", "image", "args"])
def test_free_form_fields_are_refused(field: str) -> None:
    # A step is a name from the built-in list, so nothing a user writes can run.
    with pytest.raises(ValidationError):
        ADAPTER.validate_python({"type": "attack-step", "step": "list-secrets", field: "x"})


def test_engine_is_optional_as_for_other_faults() -> None:
    fault = ADAPTER.validate_python({"type": "attack-step", "step": "list-secrets"})
    assert getattr(fault, "engine", None) is None
