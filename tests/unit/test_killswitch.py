"""The kill switch: one ConfigMap that stops every run in a cluster."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest

from tremor.killswitch import (
    KILL_SWITCH_NAME,
    MAX_CHECK_SECONDS,
    ConfigMapSwitch,
    HaltFlag,
    HaltWatch,
    KillSwitchEngaged,
    KillSwitchError,
)

from .fakes import FakeClock
from .ledger_fakes import FakeConfigMapApi

NS = "tremor-system"
AT = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
FLAG = HaltFlag(reason="checkout is down", by="alice", at=AT)


@dataclass
class ScriptedSwitch:
    """Returns each scripted value in turn, then the last one for ever."""

    script: list[HaltFlag | Exception | None]
    location: str = "ConfigMap test/tremor-halt"
    reads: int = 0
    at: list[float] = field(default_factory=list)
    clock: FakeClock | None = None

    def read(self) -> HaltFlag | None:
        value = self.script[min(self.reads, len(self.script) - 1)]
        self.reads += 1
        if self.clock is not None:
            self.at.append(self.clock())
        if isinstance(value, Exception):
            raise value
        return value


# --- the ConfigMap ------------------------------------------------------------------


def test_off_when_the_config_map_is_missing() -> None:
    assert ConfigMapSwitch(FakeConfigMapApi(), NS).read() is None


def test_engage_then_read_then_clear() -> None:
    api = FakeConfigMapApi()
    switch = ConfigMapSwitch(api, NS)
    assert switch.engage(FLAG) is None
    assert (NS, KILL_SWITCH_NAME) in api.objects
    assert switch.read() == FLAG
    assert switch.clear() is True
    assert switch.read() is None
    assert switch.clear() is False


def test_engaging_twice_keeps_the_first_record() -> None:
    switch = ConfigMapSwitch(FakeConfigMapApi(), NS)
    switch.engage(FLAG)
    assert switch.engage(HaltFlag(reason="other", by="bob", at=AT)) == FLAG
    assert switch.read() == FLAG


def test_a_bare_config_map_made_with_kubectl_is_enough() -> None:
    """Whatever it holds: an emergency stop must not depend on getting a value right."""
    api = FakeConfigMapApi()
    api.create_namespaced_config_map(NS, {"metadata": {"name": KILL_SWITCH_NAME}})
    flag = ConfigMapSwitch(api, NS).read()
    assert flag == HaltFlag()
    assert flag.describe() == "no reason given"


def test_a_read_failure_is_an_error_not_off() -> None:
    class Broken(FakeConfigMapApi):
        def read_namespaced_config_map(self, name: str, namespace: str, **_: object) -> object:
            raise TimeoutError("timed out")

    with pytest.raises(KillSwitchError, match="timed out"):
        ConfigMapSwitch(Broken(), NS).read()


def test_description_names_who_when_and_why() -> None:
    assert FLAG.describe() == "checkout is down (by alice, 2026-12-21T12:00:00+00:00)"


# --- the watch ----------------------------------------------------------------------


def _watch(switch: ScriptedSwitch, clock: FakeClock, interval: float = 5) -> HaltWatch:
    return HaltWatch(switch, interval_seconds=interval, sleep=clock.sleep, clock=clock)


def test_poll_reads_only_once_per_interval() -> None:
    clock = FakeClock()
    switch = ScriptedSwitch([None], clock=clock)
    watch = _watch(switch, clock)
    for _ in range(11):
        watch.poll()
        clock.sleep(1)
    assert switch.at == [0, 5, 10]


def test_a_long_probe_interval_does_not_slow_the_watch() -> None:
    clock = FakeClock()
    switch = ScriptedSwitch([None], clock=clock)
    watch = _watch(switch, clock, interval=300)
    for _ in range(int(MAX_CHECK_SECONDS) + 1):
        watch.poll()
        clock.sleep(1)
    assert switch.at == [0, MAX_CHECK_SECONDS]


def test_an_engaged_switch_raises_with_the_reason() -> None:
    clock = FakeClock()
    with pytest.raises(KillSwitchEngaged, match="checkout is down"):
        _watch(ScriptedSwitch([FLAG]), clock).check()


def test_one_failed_read_is_retried() -> None:
    clock = FakeClock()
    switch = ScriptedSwitch([KillSwitchError("blip"), None])
    _watch(switch, clock).check()
    assert switch.reads == 2


def test_a_switch_that_cannot_be_read_stops_the_run() -> None:
    clock = FakeClock()
    with pytest.raises(KillSwitchEngaged, match=r"cannot be read.*blip"):
        _watch(ScriptedSwitch([KillSwitchError("blip")]), clock).check()
    assert clock.now <= 5
