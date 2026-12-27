"""Until the executor exists, an attack-step experiment is refused, not run."""

from __future__ import annotations

import pytest

from tremor.engines.base import EngineError
from tremor.engines.builtin import KUBERNETES
from tremor.engines.registry import FaultSupport


def test_native_engine_declares_attack_step_with_only_known_fields() -> None:
    support = KUBERNETES.faults["attack-step"]
    assert isinstance(support, FaultSupport)
    assert "fault.step" in support.fields


def test_native_engine_refuses_attack_step_until_executor_is_built() -> None:
    from types import SimpleNamespace

    from tremor.engines.builtin import _native

    request = SimpleNamespace(
        experiment=SimpleNamespace(fault=SimpleNamespace(type="attack-step")),
        context=None,
        config=None,
    )
    with pytest.raises(EngineError, match="not built yet"):
        _native(request)  # type: ignore[arg-type]
