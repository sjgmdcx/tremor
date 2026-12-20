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

import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from types import FrameType

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tremor import __version__
from tremor.engines.base import (
    Engine,
    EngineError,
    Injection,
    PlansRestore,
    RestoreResult,
    TargetSnapshot,
)
from tremor.lifecycle import LifecycleState
from tremor.platforms import PlatformDelivery
from tremor.probes import ProbeEvaluator, ProbeOutcome, Prober
from tremor.schema import Experiment, HttpProbe, PrometheusProbe
from tremor.sensitivity import CONDITIONAL, INTERNAL, PUBLIC, level
from tremor.sink import SinkDelivery
from tremor.symptoms import RESTORE_SLOW_FRACTION, Symptom

#: Longest single sleep, so an interrupt is noticed promptly.
_TICK_SECONDS = 1.0


class RunStatus(str, Enum):
    #: Only in a record written before injection. A final record never has it, so a
    #: record still in this state means Tremor stopped before it could finish.
    IN_PROGRESS = "in-progress"
    COMPLETED = "completed"
    ABORTED = "aborted"
    FAILED = "failed"
    NOT_STEADY = "not-steady"


class Verdict(str, Enum):
    HELD = "held"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


class ProbeResult(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    name: str = level(PUBLIC)
    type: str = level(PUBLIC)
    phase: str = level(PUBLIC)
    ok: bool = level(PUBLIC)
    detail: str = level(INTERNAL)
    symptom: Symptom | None = level(PUBLIC, default=None)
    at: datetime = level(PUBLIC)
    elapsed_seconds: float = level(PUBLIC)


#: Version of the ``report.json`` layout. Bump it on any incompatible change.
RUN_RECORD_SCHEMA_VERSION = 1


class RunResult(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    schema_version: int = level(PUBLIC, default=RUN_RECORD_SCHEMA_VERSION)
    tremor_version: str = level(PUBLIC)
    experiment: Experiment = level(PUBLIC)
    engine: str = level(PUBLIC)
    context: str | None = level(CONDITIONAL, default=None)
    expect: str = level(PUBLIC, default="held")
    started_by: str | None = level(PUBLIC, default=None)
    file_hash: str | None = level(PUBLIC, default=None)
    approved_by: str | None = level(PUBLIC, default=None)
    status: RunStatus = level(PUBLIC)
    verdict: Verdict = level(PUBLIC)
    symptoms: list[Symptom] = level(PUBLIC, default_factory=list)
    dry_run: bool = level(PUBLIC)
    started_at: datetime = level(PUBLIC)
    finished_at: datetime = level(PUBLIC)
    before: TargetSnapshot | None = level(PUBLIC, default=None)
    after: TargetSnapshot | None = level(PUBLIC, default=None)
    injection: Injection | None = level(PUBLIC, default=None)
    probe_results: list[ProbeResult] = level(PUBLIC)
    abort_reason: str | None = level(INTERNAL, default=None)
    halt_note: str | None = level(INTERNAL, default=None)
    restore: RestoreResult | None = level(PUBLIC, default=None)
    error: str | None = level(INTERNAL, default=None)
    sink: SinkDelivery | None = level(PUBLIC, default=None)
    platform_sinks: list[PlatformDelivery] = level(PUBLIC, default_factory=list)
    blast_radius_enforced: bool = level(PUBLIC, default=True)
    #: The experiment file's contract state after this run; see :mod:`tremor.lifecycle`.
    lifecycle_state: LifecycleState | None = level(PUBLIC, default=None)


class _Aborted(Exception):
    pass


class _Terminated(KeyboardInterrupt):
    """Raised by the SIGTERM handler so a termination takes the same path as Ctrl-C."""


_cleanup_active = False


@contextmanager
def handle_sigterm() -> Iterator[None]:
    """Treat SIGTERM like Ctrl-C: abort, halt, restore and write the report.

    A Kubernetes Job is stopped with SIGTERM, so without this the blast radius could be
    left damaged. The handler only interrupts the hold phase. A signal that arrives while
    the runner is halting or restoring is ignored so that cleanup always finishes.
    Must be used from the main thread.
    """

    def _handler(signum: int, frame: FrameType | None) -> None:
        if not _cleanup_active:
            raise _Terminated

    previous = signal.signal(signal.SIGTERM, _handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


class _Session:
    def __init__(
        self,
        experiment: Experiment,
        prober: ProbeEvaluator,
        clock: Callable[[], float],
        *,
        enforce_aborts: bool = True,
        on_result: Callable[[ProbeResult], None] | None = None,
    ) -> None:
        self.experiment = experiment
        self.prober = prober
        self.clock = clock
        self.enforce_aborts = enforce_aborts
        self.on_result = on_result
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
            symptom=outcome.symptom,
            at=datetime.now(timezone.utc),
            elapsed_seconds=round(self.clock() - self.t0, 3),
        )
        self.results.append(result)
        if self.on_result is not None:
            self.on_result(result)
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
        if tripped and self.enforce_aborts:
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


def _tolerance_exceeded(experiment: Experiment, results: list[ProbeResult]) -> bool:
    """True if any probe failed during the fault more often than it tolerates."""
    for probe in experiment.steady_state.probes:
        failures = sum(
            1 for r in results if r.name == probe.name and r.phase == "during" and not r.ok
        )
        if failures > probe.tolerated_failures:
            return True
    return False


def _verdict(
    status: RunStatus,
    dry_run: bool,
    interrupted: bool,
    restore: RestoreResult | None,
    final_ok: bool,
    tolerance_exceeded: bool,
    *,
    observe: bool = False,
) -> Verdict:
    if dry_run or interrupted or status in {RunStatus.NOT_STEADY, RunStatus.FAILED}:
        return Verdict.INCONCLUSIVE
    if observe:
        # Nothing was restored by Tremor, so restore does not enter the rule.
        return Verdict.HELD if final_ok and not tolerance_exceeded else Verdict.REFUTED
    if status is RunStatus.ABORTED:
        return Verdict.REFUTED
    if restore is not None and restore.ok and final_ok and not tolerance_exceeded:
        return Verdict.HELD
    return Verdict.REFUTED


def _symptoms(
    *,
    status: RunStatus,
    tripped: bool,
    probe_results: list[ProbeResult],
    before: TargetSnapshot | None,
    restore: RestoreResult | None,
    restore_timeout: int,
) -> list[Symptom]:
    """What the run observed, in order of first occurrence, without duplicates."""
    found: list[Symptom] = []

    def add(tag: Symptom) -> None:
        if tag not in found:
            found.append(tag)

    if status is RunStatus.NOT_STEADY:
        add(Symptom.NOT_STEADY)
    for result in probe_results:
        if not result.ok and result.symptom is not None:
            add(result.symptom)
    if tripped:
        add(Symptom.ABORT_TRIPPED)
    if before is not None and len(before.ready) == 1:
        add(Symptom.SINGLE_REPLICA)
    if restore is not None:
        if not restore.ok:
            add(Symptom.RESTORE_FAILED)
        elif restore.waited_seconds >= RESTORE_SLOW_FRACTION * restore_timeout:
            add(Symptom.RESTORE_SLOW)
    return found


EXTERNAL_ENGINE = "external"


def run_experiment(
    experiment: Experiment,
    engine: Engine | None,
    *,
    prober: ProbeEvaluator | None = None,
    dry_run: bool = False,
    observe: bool = False,
    on_result: Callable[[ProbeResult], None] | None = None,
    context: str | None = None,
    expect: str = "held",
    started_by: str | None = None,
    file_hash: str | None = None,
    approved_by: str | None = None,
    checkpoint: Callable[[RunResult], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> RunResult:
    """Run the experiment and return its record.

    ``checkpoint``, if given, is called with an ``in-progress`` record just before a
    real injection, carrying the engine's manual undo steps when it offers them. If
    the checkpoint raises, nothing is injected and the run fails.
    """
    global _cleanup_active
    started = datetime.now(timezone.utc)

    def _provisional(manual: list[str]) -> RunResult:
        return RunResult(
            tremor_version=__version__,
            experiment=experiment,
            engine=engine.name if engine is not None else EXTERNAL_ENGINE,
            context=context,
            expect=expect,
            started_by=started_by,
            file_hash=file_hash,
            approved_by=approved_by,
            status=RunStatus.IN_PROGRESS,
            verdict=Verdict.INCONCLUSIVE,
            dry_run=False,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            before=before,
            probe_results=list(session.results),
            restore=RestoreResult(
                ok=False,
                detail=(
                    "run in progress; if this record is still here, Tremor stopped before "
                    "it could restore"
                ),
                waited_seconds=0.0,
                manual_actions=manual,
            ),
        )

    if engine is None and not observe:
        raise ValueError("an engine is required unless observe is set")
    session = _Session(
        experiment,
        prober or Prober(),
        clock,
        enforce_aborts=not observe,
        on_result=on_result,
    )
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
    tripped = False

    try:
        if engine is not None and not observe:
            before = engine.snapshot(experiment)
        if not session.check_all("before"):
            status = RunStatus.NOT_STEADY
            error = "steady state not met before injection; no fault injected"
        elif observe:
            # An external tool injects the fault. Tremor only watches.
            _hold(
                session,
                experiment.duration_seconds,
                experiment.steady_state.interval_seconds,
                sleep,
                clock,
            )
        else:
            if engine is None:
                raise RuntimeError("engine is required for a push run")
            if checkpoint is not None and not dry_run:
                manual = (
                    engine.planned_restore(experiment) if isinstance(engine, PlansRestore) else []
                )
                try:
                    checkpoint(_provisional(manual))
                except Exception as exc:
                    raise EngineError(
                        f"could not write the report before injection, so nothing was "
                        f"injected: {exc}"
                    ) from exc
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
        tripped = True
    except KeyboardInterrupt as exc:
        status = RunStatus.ABORTED
        abort_reason = (
            "terminated by SIGTERM" if isinstance(exc, _Terminated) else "interrupted by operator"
        )
        interrupted = True
    except EngineError as exc:
        status = RunStatus.FAILED
        error = str(exc)

    _cleanup_active = True
    try:
        if (
            engine is not None
            and status is not RunStatus.COMPLETED
            and injection is not None
            and not injection.dry_run
        ):
            try:
                halt_note = engine.halt(injection)
            except EngineError as exc:
                halt_note = f"halt failed: {exc}"

        if injected:
            # Also runs after an engine error mid-injection: pods may already be gone.
            if engine is None:
                raise RuntimeError("engine is required to restore")
            restore = engine.restore(experiment, before)
        if (injected or observe) and not interrupted:
            final_ok = session.check_all("after")

        after = _safe_snapshot(engine, experiment) if engine is not None else None
    finally:
        _cleanup_active = False

    return RunResult(
        tremor_version=__version__,
        experiment=experiment,
        engine=engine.name if engine is not None else EXTERNAL_ENGINE,
        context=context,
        expect=expect,
        started_by=started_by,
        file_hash=file_hash,
        approved_by=approved_by,
        status=status,
        verdict=_verdict(
            status,
            dry_run,
            interrupted,
            restore,
            final_ok,
            _tolerance_exceeded(experiment, session.results),
            observe=observe,
        ),
        symptoms=_symptoms(
            status=status,
            tripped=tripped,
            probe_results=session.results,
            before=before,
            restore=restore,
            restore_timeout=experiment.restore.timeout_seconds,
        ),
        dry_run=dry_run,
        blast_radius_enforced=not observe,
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
