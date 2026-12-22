from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from tremor import cli

from .killswitch_fakes import MemorySwitch
from .ledger_fakes import MemoryStore


@pytest.fixture(autouse=True)
def memory_ledger(monkeypatch: pytest.MonkeyPatch) -> MemoryStore:
    """Unit tests never reach a cluster for the fault ledger."""
    store = MemoryStore()
    monkeypatch.setattr(cli, "build_ledger_store", lambda context, namespace: store)
    monkeypatch.setattr(cli, "_heartbeat_seconds", 0.0)
    return store


@pytest.fixture(autouse=True)
def memory_switch(monkeypatch: pytest.MonkeyPatch) -> MemorySwitch:
    """Unit tests never reach a cluster for the kill switch. It starts off."""
    switch = MemorySwitch()
    monkeypatch.setattr(cli, "build_kill_switch", lambda context, namespace: switch)
    return switch


@pytest.fixture(autouse=True)
def no_event_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests never reach a cluster to write Events."""
    monkeypatch.setattr(cli, "build_event_api", lambda context: MagicMock())
