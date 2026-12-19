"""Run one experiment against one engine and collect the evidence.

Sequence:

1. Snapshot the blast radius and check steady state. If any probe fails,
   stop without injecting (``not-steady``).
2. Inject the fault.
3. Hold for the duration, running every probe each ``intervalSeconds``.
   When a probe named in an abort condition fails that many times in a row,
   abort: halt the fault and move straight to restore.
4. Restore: ask the engine to bring the blast radius back to its baseline.
5. Check steady state again and snapshot.

The verdict is ``held`` only if the run completed, restore succeeded and
every final probe passed. A probe-driven abort, a failed final probe or a
failed restore is ``refuted``. Anything that stops the experiment from
testing the hypothesis (not steady, engine error, operator interrupt, dry
run) is ``inconclusive``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel

from tremor import __version__
from tremor.engines.base import Engine, EngineError, Injection, RestoreResult, TargetSnapshot
from tremor.probes import ProbeEvaluator, ProbeOutcome, Prober
from tremor.schema import Experiment, HttpProbe, PrometheusProbe

#: Longest single sleep, so an interrupt is noticed promptly.
_TICK_SECONDS = 1.0


class RunStatus(str, Enum):
    COMPLETED = "completed"
    ABORTED = "aborted"
    FAILED = "failed"
    NOT_STEADY = "not-steady"


class Verdict(str, Enum):
    HELD = "held"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


class ProbeResult(BaseModel):
    name: str
    type: str
    phase: str
    ok: bool
    detail: str
    at: datetime
    elapsed_seconds: float


class RunResult(BaseModel):
    tremor_version: str
    experiment: Experiment
    engine: str
    status: RunStatus
    verdict: Verdict
    dry_run: bool
    started_at: datetime
    finished_at: datetime
    before: TargetSnapshot | None = None
    after: TargetSnapshot | None = None
    injection: Injection | None = None
    probe_results: list[ProbeResult]
    abort_reason: str | None = None
    halt_note: str | None = None
    restore: RestoreResult | None = None
    error: str | None = None


class _Aborted(Exception):
    pass


class _Session:
    def __init__(
        self,
        experiment: Experiment,
        prober: ProbeEvaluator,
        clock: Callable[[], float],
    ) -> None:
        self.experiment = experiment
        self.prober = prober
        self.clock = clock
        self.t0 = clock()
        self.results: list[ProbeResult] = []
        self._streaks: dict[str, int] = {}
        self._limits = {c.probe: c.consecutive_failures for c in experiment.abort_conditions}

    def _one(self, probe: HttpProbe | PrometheusProbe, phase: str) -> ProbeResult:
        try:
            outcome = self.prober.evaluate(probe)
        except Exception as exc:  # a bug in a probe must not stop the restore path
            outcome = ProbeOutcome(ok=False, detail=f"probe raised {type(exc).__name__}: {exc}")
        result = ProbeResult(
            name=probe.name,
            type=probe.type,
            phase=phase,
            ok=outcome.ok,
            detail=outcome.detail,
            at=datetime.now(timezone.utc),
            elapsed_seconds=round(self.clock() - self.t0, 3),
        )
        self.results.append(result)
        return result

    def check_all(self, phase: str) -> bool:
        return all([self._one(p, phase).ok for p in self.experiment.steady_state.probes])

    def check_during(self) -> None:
        """Run all probes once; raise :class:`_Aborted` if an abort condition trips."""
        tripped: str | None = None
        for probe in self.experiment.steady_state.probes:
            result = self._one(probe, "during")
            streak = 0 if result.ok else self._streaks.get(probe.name, 0) + 1
            self._streaks[probe.name] = streak
            limit = self._limits.get(probe.name)
            if tripped is None and limit is not None and streak >= limit:
                tripped = (
                    f"probe {probe.name!r} failed {streak} consecutive time(s) "
                    f"(limit {limit}): {result.detail}"
                )
        if tripped:
            raise _Aborted(tripped)


def _hold(
    session: _Session,
    seconds: int,
    interval: int,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    start = clock()
    deadline = start + seconds
    next_check = start
    while (now := clock()) < deadline:
        if now >= next_check:
            session.check_during()
            next_check += interval
            continue
        sleep(min(_TICK_SECONDS, next_check - now, deadline - now))


def _safe_snapshot(engine: Engine, experiment: Experiment) -> TargetSnapshot | None:
    try:
        return engine.snapshot(experiment)
    except EngineError:
        return None


def _verdict(
    status: RunStatus,
    dry_run: bool,
    interrupted: bool,
    restore: RestoreResult | None,
    final_ok: bool,
) -> Verdict:
    if dry_run or interrupted or status in {RunStatus.NOT_STEADY, RunStatus.FAILED}:
        return Verdict.INCONCLUSIVE
    if status is RunStatus.ABORTED:
        return Verdict.REFUTED
    if restore is not None and restore.ok and final_ok:
        return Verdict.HELD
    return Verdict.REFUTED


def run_experiment(
    experiment: Experiment,
    engine: Engine,
    *,
    prober: ProbeEvaluator | None = None,
    dry_run: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> RunResult:
    started = datetime.now(timezone.utc)
    session = _Session(experiment, prober or Prober(), clock)
    status = RunStatus.COMPLETED
    injection: Injection | None = None
    injected = False
    before: TargetSnapshot | None = None
    abort_reason: str | None = None
    halt_note: str | None = None
    error: str | None = None
    restore: RestoreResult | None = None
    final_ok = False
    interrupted = False

    try:
        before = engine.snapshot(experiment)
        if not session.check_all("before"):
            status = RunStatus.NOT_STEADY
            error = "steady state not met before injection; no fault injected"
        else:
            injected = not dry_run
            injection = engine.inject(experiment, dry_run=dry_run)
            if not dry_run:
                _hold(
                    session,
                    experiment.duration_seconds,
                    experiment.steady_state.interval_seconds,
                    sleep,
                    clock,
                )
    except _Aborted as exc:
        status = RunStatus.ABORTED
        abort_reason = str(exc)
    except KeyboardInterrupt:
        status = RunStatus.ABORTED
        abort_reason = "interrupted by operator"
        interrupted = True
    except EngineError as exc:
        status = RunStatus.FAILED
        error = str(exc)

    if status is not RunStatus.COMPLETED and injection is not None and not injection.dry_run:
        try:
            halt_note = engine.halt(injection)
        except EngineError as exc:
            halt_note = f"halt failed: {exc}"

    if injected:
        # Also runs after an engine error mid-injection: pods may already be gone.
        restore = engine.restore(experiment, before)
        if not interrupted:
            final_ok = session.check_all("after")

    after = _safe_snapshot(engine, experiment)

    return RunResult(
        tremor_version=__version__,
        experiment=experiment,
        engine=engine.name,
        status=status,
        verdict=_verdict(status, dry_run, interrupted, restore, final_ok),
        dry_run=dry_run,
        started_at=started,
        finished_at=datetime.now(timezone.utc),
        before=before,
        after=after,
        injection=injection,
        probe_results=session.results,
        abort_reason=abort_reason,
        halt_note=halt_note,
        restore=restore,
        error=error,
    )
