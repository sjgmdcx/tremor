"""tremor request: what a platform's step runs to ask for a run and wait for its verdict."""

from __future__ import annotations

import json
from collections.abc import Callable
from itertools import pairwise
from typing import Any

import pytest

from tremor import cli, request_cli
from tremor.resources import RunRequest

from .fakes import FakeClock

NS = "tremor-system"


class ApiError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class FakeRunner:
    """Answers one request with the statuses in ``script``, each from a time on."""

    def __init__(self, clock: FakeClock, script: list[tuple[float, dict[str, Any]]]) -> None:
        self.clock = clock
        self.script = script
        self.request: dict[str, Any] | None = None
        self.beats: list[tuple[float, str]] = []
        self.cancelled_at: float | None = None
        self.after_cancel: dict[str, Any] | None = None
        self.fail: Callable[[float], int | None] = lambda now: None

    def create(self, namespace: str, body: dict[str, Any]) -> dict[str, Any]:
        self._maybe_fail()
        RunRequest.from_resource(body)
        assert namespace == NS
        self.request = body
        return body

    def patch(self, namespace: str, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        self._maybe_fail()
        assert self.request is not None
        assert name == self.request["metadata"]["name"]
        if "heartbeatAt" in spec:
            self.beats.append((self.clock.now, spec["heartbeatAt"]))
        if spec.get("cancel") and self.cancelled_at is None:
            self.cancelled_at = self.clock.now
        self.request["spec"].update(spec)
        status: dict[str, Any] = {}
        for since, value in self.script:
            if self.clock.now >= since:
                status = value
        if self.cancelled_at is not None and self.clock.now >= self.cancelled_at + 4:
            status = self.after_cancel or status
        return {**self.request, "status": status}

    def _maybe_fail(self) -> None:
        code = self.fail(self.clock.now)
        if code is not None:
            raise ApiError(code)


RUNNING = {"phase": "Running", "approval": "standing", "job": "j"}
HELD = {**RUNNING, "phase": "Completed", "verdict": "held", "passed": True, "message": "ok"}
REFUTED = {**HELD, "verdict": "refuted", "passed": False, "message": "run completed, refuted"}
STOPPED = {**HELD, "verdict": "inconclusive", "passed": False, "message": "cancelled"}
REFUSED = {"phase": "Refused", "passed": False, "message": "nobody has approved 'demo'"}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    return clock


def _use(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, *script: tuple[float, dict[str, Any]]
) -> FakeRunner:
    runner = FakeRunner(clock, list(script))
    monkeypatch.setattr(request_cli, "build_api", lambda context: runner)
    return runner


def _request(*extra: str) -> int:
    return cli.main(["request", "demo", "--namespace", NS, *extra])


@pytest.mark.parametrize(("end", "code"), [(HELD, 0), (REFUTED, 1), (STOPPED, 1), (REFUSED, 2)])
def test_only_held_exits_with_zero(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
    end: dict[str, Any],
    code: int,
) -> None:
    _use(monkeypatch, clock, (5, RUNNING), (40, end))
    assert _request() == code
    assert end["message"] in capsys.readouterr().out


def test_a_pass_needs_the_word_of_the_runner(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    _use(monkeypatch, clock, (5, {"phase": "Completed", "verdict": "held"}))
    assert _request() == 1


def test_it_beats_often_and_every_beat_differs(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING), (60, HELD))
    _request("--heartbeat-seconds", "15", "--requested-by", "harness")
    assert runner.request is not None
    assert runner.request["spec"]["heartbeatSeconds"] == 15
    assert runner.request["spec"]["requestedBy"] == "harness"
    times = [t for t, _ in runner.beats]
    assert max(b - a for a, b in pairwise(times)) <= 5
    values = [v for _, v in runner.beats]
    assert len(set(values)) == len(values)


def test_an_interrupted_step_cancels_and_waits_for_the_restore(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING))
    runner.after_cancel = STOPPED

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.now >= 20 and runner.cancelled_at is None:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_sleep", sleep)
    assert _request() == 1
    assert runner.cancelled_at is not None
    assert "cancelled" in capsys.readouterr().out


def test_an_interrupted_step_does_not_wait_for_ever(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING))

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.now >= 20 and runner.cancelled_at is None:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_sleep", sleep)
    assert _request() == 1
    assert clock.now <= 60
    assert "still stopping" in capsys.readouterr().err


def test_a_short_outage_of_the_api_server_is_ridden_out(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING), (60, HELD))
    runner.fail = lambda now: 503 if 20 <= now < 40 else None
    assert _request() == 0


def test_a_long_outage_is_not_a_pass(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING), (60, HELD))
    runner.fail = lambda now: 503 if now >= 20 else None
    assert _request() == 1
    assert "lost contact" in capsys.readouterr().err


@pytest.mark.parametrize("status", [403, 404, 422])
def test_a_request_that_cannot_be_made_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    _use(monkeypatch, clock).fail = lambda now: status
    assert _request() == 2
    assert str(status) in capsys.readouterr().err


def test_a_deleted_request_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING))
    runner.fail = lambda now: 404 if now >= 20 else None
    assert _request() == 1
    assert "deleted" in capsys.readouterr().err


def test_no_runner_answers(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _use(monkeypatch, clock)
    assert _request() == 2
    assert runner.cancelled_at is not None
    assert clock.now < 240
    assert "no runner" in capsys.readouterr().err


def test_json_prints_the_whole_answer(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, clock, (5, HELD))
    assert _request("--json", "--name", "ask-7") == 0
    assert json.loads(capsys.readouterr().out) == {"request": "ask-7", "namespace": NS, **HELD}


def test_a_bad_name_is_refused_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _use(monkeypatch, clock)
    assert _request("--requested-by", "x\ny") == 2
    assert runner.request is None
