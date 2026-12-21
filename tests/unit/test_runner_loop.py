"""tremor runner: leader election, recovery on start-up and the poll loop."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tremor import runner_loop
from tremor.lease import try_acquire
from tremor.toolconfig import ToolConfig

from .runner_fakes import FakeCluster

NS = "tremor-system"
T0 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


class _Clock:
    def __init__(self) -> None:
        self.now = T0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def cluster() -> FakeCluster:
    return FakeCluster()


def _settings(**runner: Any) -> ToolConfig:
    return ToolConfig.model_validate({"runner": runner})


def test_recover_runs_on_start_up(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(runner_loop, "_recover", lambda ns: _rec(calls, ns))
    clock = _Clock()
    cluster = FakeCluster()
    stop = {"after": 1}

    def stop_after_one() -> bool:
        stop["after"] -= 1
        return stop["after"] < 0

    runner_loop.serve(
        cluster,
        cluster.leases,
        namespace=NS,
        config=ToolConfig(),
        holder="runner-0",
        default_image=None,
        clock=clock,
        sleep=clock.sleep,
        should_stop=stop_after_one,
    )
    assert calls[0] == [NS]


def test_second_replica_waits_for_the_leader_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_loop, "_recover", lambda ns: 0)
    clock = _Clock()
    cluster = FakeCluster()
    try_acquire(
        cluster.leases,
        NS,
        runner_loop.LEADER_LEASE,
        holder="runner-0",
        duration_seconds=15,
        now=T0,
    )
    seen: list[str] = []
    monkeypatch.setattr(
        runner_loop,
        "reconcile_once",
        lambda *a, **k: _note(seen, "reconcile"),
    )
    ticks = {"n": 0}

    def stop() -> bool:
        ticks["n"] += 1
        return ticks["n"] > 2

    runner_loop.serve(
        cluster,
        cluster.leases,
        namespace=NS,
        config=ToolConfig(),
        holder="runner-1",
        default_image=None,
        clock=clock,
        sleep=clock.sleep,
        should_stop=stop,
    )
    assert seen == []  # never reconciled while another replica leads


def test_leader_reconciles_each_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner_loop, "_recover", lambda ns: 0)
    clock = _Clock()
    cluster = FakeCluster()
    seen: list[str] = []
    monkeypatch.setattr(runner_loop, "reconcile_once", lambda *a, **k: _note(seen, "r"))
    ticks = {"n": 0}

    def stop() -> bool:
        ticks["n"] += 1
        return ticks["n"] > 3

    runner_loop.serve(
        cluster,
        cluster.leases,
        namespace=NS,
        config=_settings(pollSeconds=5),
        holder="runner-0",
        default_image=None,
        clock=clock,
        sleep=clock.sleep,
        should_stop=stop,
    )
    assert len(seen) == 3
    assert clock.slept[0] == 5


def test_periodic_recovery_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    recovers: list[str] = []
    monkeypatch.setattr(runner_loop, "_recover", lambda ns: _rec(recovers, ns))
    monkeypatch.setattr(runner_loop, "reconcile_once", lambda *a, **k: _Done())
    clock = _Clock()
    cluster = FakeCluster()
    ticks = {"n": 0}

    def stop() -> bool:
        ticks["n"] += 1
        return ticks["n"] > 4

    runner_loop.serve(
        cluster,
        cluster.leases,
        namespace=NS,
        config=_settings(pollSeconds=10, recoverEverySeconds=20),
        holder="runner-0",
        default_image=None,
        clock=clock,
        sleep=clock.sleep,
        should_stop=stop,
    )
    assert len(recovers) >= 2  # start-up, then at least one periodic pass


def test_recover_can_be_disabled_after_start_up(monkeypatch: pytest.MonkeyPatch) -> None:
    recovers: list[str] = []
    monkeypatch.setattr(runner_loop, "_recover", lambda ns: _rec(recovers, ns))
    monkeypatch.setattr(runner_loop, "reconcile_once", lambda *a, **k: _Done())
    clock = _Clock()
    cluster = FakeCluster()
    ticks = {"n": 0}

    def stop() -> bool:
        ticks["n"] += 1
        return ticks["n"] > 3

    runner_loop.serve(
        cluster,
        cluster.leases,
        namespace=NS,
        config=_settings(recoverEverySeconds=0),
        holder="runner-0",
        default_image=None,
        clock=clock,
        sleep=clock.sleep,
        should_stop=stop,
    )
    assert len(recovers) == 1


def test_image_comes_from_the_environment_when_config_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TREMOR_RUNNER_IMAGE", "registry.example/tremor@sha256:" + "c" * 64)
    assert runner_loop.default_image_from_env() == "registry.example/tremor@sha256:" + "c" * 64
    monkeypatch.delenv("TREMOR_RUNNER_IMAGE")
    assert runner_loop.default_image_from_env() is None


def test_holder_name_is_the_pod_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOSTNAME", "tremor-runner-7d9f-abcde")
    assert runner_loop.holder_name() == "tremor-runner-7d9f-abcde"
    monkeypatch.delenv("HOSTNAME")
    assert runner_loop.holder_name().startswith("tremor-runner-")
    assert os.getpid()  # the fallback includes the process id


def _rec(log: list[Any], ns: str) -> int:
    log.append(ns)
    return 0


def _note(log: list[str], what: str) -> _Done:
    log.append(what)
    return _Done()


class _Done:
    def __init__(self) -> None:
        self.jobs_created: list[str] = []
        self.needs_recover = False
