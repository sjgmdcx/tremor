from __future__ import annotations

import pytest

from tremor import cli

from .ledger_fakes import MemoryStore


@pytest.fixture(autouse=True)
def _memory_ledger(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    """Unit tests never reach a cluster for the fault ledger."""
    store = MemoryStore()
    monkeypatch.setattr(cli, "build_ledger_store", lambda context, namespace: store)
    monkeypatch.setattr(cli, "_heartbeat_seconds", 0.0)
    return store
