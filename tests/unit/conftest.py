from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from tremor import cli

# First, because it swaps functions that the test modules import.
from . import go_runner as go_runner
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
    monkeypatch.setattr(cli, "build_event_apis", lambda context: (MagicMock(), MagicMock()))


@pytest.fixture(autouse=True)
def cluster_uid(monkeypatch: pytest.MonkeyPatch) -> str:
    """Unit tests never reach a cluster for its identity."""
    uid = "00000000-0000-4000-8000-000000000000"
    monkeypatch.setattr(cli, "read_cluster_uid", lambda context: uid)
    return uid
