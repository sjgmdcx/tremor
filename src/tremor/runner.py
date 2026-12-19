"""Run one experiment against one engine and collect the evidence.

Week 1 scope: snapshot, inject, hold for the duration, snapshot again, and
halt on interrupt or error. Probe evaluation and probe-driven abort land in
Week 2; until then probes are listed in the result as ``not-evaluated`` so
the report never implies a check that did not happen.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel

from tremor import __version__
from tremor.engines.base import Engine, EngineError, Injection, TargetSnapshot
from tremor.schema import Experiment

#: Longest single sleep, so an interrupt is noticed promptly.
_TICK_SECONDS = 1.0


class RunStatus(str, Enum):
    COMPLETED = "completed"
    ABORTED = "aborted"
    FAILED = "failed"


class ProbeRecord(BaseModel):
    name: str
    type: str
    outcome: str


class RunResult(BaseModel):
    tremor_version: str
    experiment: Experiment
    engine: str
    status: RunStatus
    dry_run: bool
    started_at: datetime
    finished_at: datetime
    before: TargetSnapshot | None = None
    after: TargetSnapshot | None = None
    injection: Injection | None = None
    probes: list[ProbeRecord]
    halt_note: str | None = None
    error: str | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hold(seconds: int, sleep: Callable[[float], None]) -> None:
    remaining = float(seconds)
    while remaining > 0:
        step = min(_TICK_SECONDS, remaining)
        sleep(step)
        remaining -= step


def _safe_snapshot(engine: Engine, experiment: Experiment) -> TargetSnapshot | None:
    try:
        return engine.snapshot(experiment)
    except EngineError:
        return None


def run_experiment(
    experiment: Experiment,
    engine: Engine,
    *,
    dry_run: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> RunResult:
    started = _now()
    status = RunStatus.COMPLETED
    injection: Injection | None = None
    halt_note: str | None = None
    error: str | None = None
    before: TargetSnapshot | None = None

    try:
        before = engine.snapshot(experiment)
        injection = engine.inject(experiment, dry_run=dry_run)
        if not dry_run:
            _hold(experiment.duration_seconds, sleep)
    except KeyboardInterrupt:
        status = RunStatus.ABORTED
        error = "interrupted by operator"
    except EngineError as exc:
        status = RunStatus.FAILED
        error = str(exc)

    if status is not RunStatus.COMPLETED and injection is not None and not injection.dry_run:
        try:
            halt_note = engine.halt(injection)
        except EngineError as exc:
            halt_note = f"halt failed: {exc}"

    after = _safe_snapshot(engine, experiment)

    return RunResult(
        tremor_version=__version__,
        experiment=experiment,
        engine=engine.name,
        status=status,
        dry_run=dry_run,
        started_at=started,
        finished_at=_now(),
        before=before,
        after=after,
        injection=injection,
        probes=[
            ProbeRecord(name=p.name, type=p.type, outcome="not-evaluated")
            for p in experiment.steady_state.probes
        ],
        halt_note=halt_note,
        error=error,
    )
