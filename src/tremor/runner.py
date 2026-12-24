"""Run one experiment against one engine and collect the evidence.

Sequence:

1. Snapshot the blast radius and check steady state. If any probe fails,
   stop without injecting (``not-steady``).
2. Inject the fault.
3. Hold for the duration, running every probe each ``intervalSeconds``, all at once.
   When a probe named in an abort condition fails that many times in a row,
   abort: halt the fault and move straight to restore. The cluster's kill switch
   (:mod:`tremor.killswitch`) is read before injection and at least as often as
   the probes, and aborts the run the same way.
4. Restore: ask the engine to bring the blast radius back to its baseline.
5. Check steady state again and snapshot.

The verdict is ``held`` only if the run completed, restore succeeded and
every final probe passed. A probe-driven abort, a failed final probe or a
failed restore is ``refuted``. Anything that stops the experiment from
testing the hypothesis (not steady, engine error, operator interrupt, kill
switch, dry run) is ``inconclusive``.

With ``observe`` another tool injects the fault, and steps 2 and 4 are left out. A
tripped abort condition refutes the hypothesis there too, but Tremor has nothing to halt,
so it watches to the end and records whether the service came back. The exception is a
tool whose run Tremor can follow and stop (:mod:`tremor.external`). There Tremor waits for the
fault to start, and an abort halts it as in step 3.
"""

from __future__ import annotations

import queue
import signal
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from enum import Enum
from types import FrameType
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tremor import __version__
from tremor.engines.base import (
    ChecksFault,
    Engine,
    EngineError,
    Injection,
    NothingOptedIn,
    PlansRestore,
    RecordsUndo,
    ReportsPartial,
    RestoreResult,
    StopsEarly,
    TargetSnapshot,
    UndoAction,
)
from tremor.external import ExternalRun, Watched
from tremor.killswitch import HaltWatch, KillSwitch, KillSwitchEngaged
from tremor.ledger import Ledger, OpenFault, entry_name
from tremor.lifecycle import LifecycleState
from tremor.platforms import PlatformDelivery
from tremor.probes import ProbeEvaluator, ProbeOutcome, Prober
from tremor.run_request import RequestEnded, RequestWatch
from tremor.schema import Experiment, KubernetesProbe, Probe, is_external_fault
from tremor.sensitivity import CONDITIONAL, INTERNAL, PUBLIC, level
from tremor.signed_approval import Proof
from tremor.sink import SinkDelivery
from tremor.symptoms import RESTORE_SLOW_FRACTION, Symptom

#: Longest single sleep, so an interrupt is noticed promptly.
_TICK_SECONDS = 1.0
#: How many of a round's probes run at the same time. The rest wait for a free place.
MAX_CONCURRENT_PROBES = 16
#: How long a round that has to abort waits for the probes that have not answered yet.
_ABORT_GRACE_SECONDS = 1.0
#: How long the final check gives a workload's or budget's status to catch up. Kubernetes
#: updates it a moment after the pods the restore waited for are ready.
CONTROLLER_LAG_SECONDS = 5.0
_LAG_POLL_SECONDS = 0.5


class RunStatus(str, Enum):
    #: Only in a record written before injection. A final record never has it, so a
    #: record still in this state means Tremor stopped before it could finish.
    IN_PROGRESS = "in-progress"
    COMPLETED = "completed"
    ABORTED = "aborted"
    FAILED = "failed"
    NOT_STEADY = "not-steady"
    #: Refused by the tool config's change windows before the cluster was touched.
    REFUSED = "refused"


class Verdict(str, Enum):
    HELD = "held"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


#: What stopped a run early: an abort condition, the kill switch, whoever requested the run
#: cancelling it or going silent, or Ctrl-C or SIGTERM.
AbortCause = Literal["probe", "kill-switch", "cancelled", "interrupted"]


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


class LedgerNote(BaseModel):
    """What happened to this run's fault ledger entry."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    #: Where the entry lives, such as ``ConfigMaps in namespace default``.
    location: str = level(CONDITIONAL)
    entry: str = level(PUBLIC)
    #: ``closed`` after a full restore, ``open`` if ``tremor recover`` has work left,
    #: ``not-written`` if the entry could not be written (and so nothing was injected).
    state: Literal["closed", "open", "not-written"] = level(PUBLIC)
    detail: str | None = level(INTERNAL, default=None)


class ObservedScenario(BaseModel):
    """One of the faults another tool injected during a watch; see :mod:`tremor.krkn_ai`."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    tool: str = level(PUBLIC)
    #: The tool's own name for its run, and for the scenario in it.
    run: str = level(PUBLIC)
    generation: int = level(PUBLIC)
    id: str = level(PUBLIC)
    name: str = level(PUBLIC)
    return_code: int = level(PUBLIC)
    #: The run whose checks this record is cut from. Null if none covered the scenario.
    watch_run_id: str | None = level(PUBLIC, default=None)
    #: What the tool aimed at. Free-form, so it can name anything.
    parameters: dict[str, str] = level(INTERNAL, default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.tool} scenario {self.id} ({self.name})"


#: Version of the ``report.json`` layout. Bump it on any incompatible change.
RUN_RECORD_SCHEMA_VERSION = 1


class RunResult(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    schema_version: int = level(PUBLIC, default=RUN_RECORD_SCHEMA_VERSION)
    tremor_version: str = level(PUBLIC)
    #: Names this run in the fault ledger and in markers left on changed objects.
    run_id: str | None = level(PUBLIC, default=None)
    experiment: Experiment = level(PUBLIC)
    engine: str = level(PUBLIC)
    #: The setting that chose the engine, such as ``fault.engine`` or ``--engine``.
    engine_chosen_by: str | None = level(PUBLIC, default=None)
    context: str | None = level(CONDITIONAL, default=None)
    #: UID of the cluster's kube-system namespace; see :mod:`tremor.cluster`.
    cluster_uid: str | None = level(CONDITIONAL, default=None)
    expect: str = level(PUBLIC, default="held")
    started_by: str | None = level(PUBLIC, default=None)
    file_hash: str | None = level(PUBLIC, default=None)
    approved_by: str | None = level(PUBLIC, default=None)
    #: How each approver was authenticated. Empty when ``approved_by`` is only a claim.
    approval_signatures: list[Proof] = level(PUBLIC, default_factory=list)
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
    abort_cause: AbortCause | None = level(PUBLIC, default=None)
    halt_note: str | None = level(INTERNAL, default=None)
    restore: RestoreResult | None = level(PUBLIC, default=None)
    error: str | None = level(INTERNAL, default=None)
    sink: SinkDelivery | None = level(PUBLIC, default=None)
    platform_sinks: list[PlatformDelivery] = level(PUBLIC, default_factory=list)
    blast_radius_enforced: bool = level(PUBLIC, default=True)
    #: Set when this record covers one scenario of another tool's run, not a whole watch.
    scenario: ObservedScenario | None = level(PUBLIC, default=None)
    #: The experiment file's contract state after this run; see :mod:`tremor.lifecycle`.
    lifecycle_state: LifecycleState | None = level(PUBLIC, default=None)
    ledger: LedgerNote | None = level(PUBLIC, default=None)
    #: The other tool's own run, when it injected the fault and Tremor could follow it.
    external_run: ExternalRun | None = level(PUBLIC, default=None)


class RunObserver(Protocol):
    """Told what a run is doing as it does it. It must return at once."""

    def phase(self, name: str) -> None:
        """A phase starts, and the one before it is over. In order: ``steady-state``,
        ``inject``, ``hold``, ``halt`` (only if stopped early), ``restore``, ``verify``."""
        ...

    def injected(self, injection: Injection) -> None:
        """The engine has injected the fault, or in a dry run picked its targets."""
        ...


class _Observers:
    """Passes everything on to each observer. One that raises never disturbs the run."""

    def __init__(self, observers: Sequence[RunObserver]) -> None:
        self._observers = observers

    def phase(self, name: str) -> None:
        for o in self._observers:
            with suppress(Exception):
                o.phase(name)

    def injected(self, injection: Injection) -> None:
        for o in self._observers:
            with suppress(Exception):
                o.injected(injection)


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


def _lags(probe: Probe) -> bool:
    """Whether a controller writes the number, some time after the pods have changed."""
    return isinstance(probe, KubernetesProbe) and probe.check != "restart-count"


#: A probe's place in the experiment file, and its result.
_Answer = tuple[int, ProbeResult]


class _Session:
    def __init__(
        self,
        experiment: Experiment,
        prober: ProbeEvaluator,
        clock: Callable[[], float],
        *,
        sleep: Callable[[float], None] = time.sleep,
        enforce_aborts: bool = True,
        on_result: Callable[[ProbeResult], None] | None = None,
    ) -> None:
        self.experiment = experiment
        self.prober = prober
        self.clock = clock
        self.sleep = sleep
        self.enforce_aborts = enforce_aborts
        self.on_result = on_result
        #: Called while probes run during the fault, so slow ones cannot delay a stop.
        self.poll_stop: Callable[[], None] | None = None
        self.t0 = clock()
        self.results: list[ProbeResult] = []
        self._streaks: dict[str, int] = {}
        self._limits = {c.probe: c.consecutive_failures for c in experiment.abort_conditions}

    def _one(self, probe: Probe, phase: str) -> ProbeResult:
        try:
            outcome = self.prober.evaluate(probe)
            if phase == "after" and _lags(probe):
                deadline = self.clock() + CONTROLLER_LAG_SECONDS
                while not outcome.ok and self.clock() < deadline:
                    self.sleep(_LAG_POLL_SECONDS)
                    outcome = self.prober.evaluate(probe)
        except Exception as exc:  # a bug in a probe must not stop the restore path
            outcome = ProbeOutcome(ok=False, detail=f"probe raised {type(exc).__name__}: {exc}")
        return ProbeResult(
            name=probe.name,
            type=probe.type,
            phase=phase,
            ok=outcome.ok,
            detail=outcome.detail,
            symptom=outcome.symptom,
            at=datetime.now(timezone.utc),
            elapsed_seconds=round(self.clock() - self.t0, 3),
        )

    def _start(self, phase: str, stop: threading.Event) -> queue.SimpleQueue[_Answer]:
        """Run every probe once on daemon threads, and return where the answers arrive.

        Daemon threads, because a probe that hangs must not keep the process alive. After
        ``stop`` no further probe starts.
        """
        probes = self.experiment.steady_state.probes
        waiting: queue.SimpleQueue[tuple[int, Probe]] = queue.SimpleQueue()
        answers: queue.SimpleQueue[_Answer] = queue.SimpleQueue()
        for item in enumerate(probes):
            waiting.put(item)

        def work() -> None:
            while not stop.is_set():
                try:
                    index, probe = waiting.get_nowait()
                except queue.Empty:
                    return
                answers.put((index, self._one(probe, phase)))

        started = 0
        for _ in range(min(len(probes), MAX_CONCURRENT_PROBES)):
            try:
                threading.Thread(target=work, name="tremor-probe", daemon=True).start()
            except RuntimeError:  # the process may start no more threads
                break
            started += 1
        if not started:
            work()
        return answers

    def _round(self, phase: str, judge: Callable[[int, ProbeResult], bool] | None = None) -> bool:
        """Run every probe once, at the same time. True if all of them passed.

        ``judge`` sees each result as it arrives. Once it returns True the round waits only
        :data:`_ABORT_GRACE_SECONDS` more. ``on_result`` hears of each result as it arrives.
        However the round ends, those it has are recorded in the order of the experiment file.
        """
        expected = len(self.experiment.steady_state.probes)
        done: dict[int, ProbeResult] = {}
        stop = threading.Event()
        answers = self._start(phase, stop)
        give_up: float | None = None

        def take(index: int, result: ProbeResult) -> None:
            done[index] = result
            if self.on_result is not None:
                self.on_result(result)

        try:
            while len(done) < expected:
                if phase == "during" and self.poll_stop is not None:
                    self.poll_stop()
                wait = _TICK_SECONDS
                if give_up is not None:
                    wait = min(wait, give_up - time.monotonic())
                    if wait <= 0:
                        break
                try:
                    index, result = answers.get(timeout=wait)
                except queue.Empty:
                    continue
                take(index, result)
                if judge is not None and judge(index, result) and give_up is None:
                    give_up = time.monotonic() + _ABORT_GRACE_SECONDS
        finally:
            stop.set()
            with suppress(queue.Empty):
                while True:
                    take(*answers.get_nowait())
            self.results += [done[index] for index in sorted(done)]
        return len(done) == expected and all(r.ok for r in done.values())

    def check_all(self, phase: str) -> bool:
        return self._round(phase)

    def check_during(self) -> None:
        """Run all probes once; raise :class:`_Aborted` if an abort condition trips."""
        tripped: dict[int, str] = {}

        def judge(index: int, result: ProbeResult) -> bool:
            streak = 0 if result.ok else self._streaks.get(result.name, 0) + 1
            self._streaks[result.name] = streak
            limit = self._limits.get(result.name)
            if limit is None or streak < limit:
                return False
            tripped[index] = (
                f"probe {result.name!r} failed {streak} consecutive time(s) "
                f"(limit {limit}): {result.detail}"
            )
            return self.enforce_aborts

        self._round("during", judge)
        if tripped and self.enforce_aborts:
            raise _Aborted(tripped[min(tripped)])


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
        if session.poll_stop is not None:
            session.poll_stop()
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


def refuted_so_far(experiment: Experiment, results: list[ProbeResult]) -> bool:
    """True once the probes alone rule out ``held``.

    Either one failed more often than it tolerates, or an abort condition has tripped,
    even if the probe has recovered since.
    """
    if _tolerance_exceeded(experiment, results):
        return True
    for condition in experiment.abort_conditions:
        streak = 0
        for r in results:
            if r.name != condition.probe or r.phase != "during":
                continue
            streak = 0 if r.ok else streak + 1
            if streak >= condition.consecutive_failures:
                return True
    return False


def steady_now(experiment: Experiment, results: Sequence[ProbeResult]) -> bool:
    """Whether every probe passed its latest check. False until each has been checked."""
    latest: dict[str, bool] = {}
    for r in reversed(results):
        latest.setdefault(r.name, r.ok)
        if len(latest) == len(experiment.steady_state.probes):
            break
    return all(latest.get(p.name, False) for p in experiment.steady_state.probes)


def _verdict(
    status: RunStatus,
    dry_run: bool,
    interrupted: bool,
    restore: RestoreResult | None,
    final_ok: bool,
    refuted: bool,
    *,
    observe: bool = False,
) -> Verdict:
    if dry_run or interrupted or status in {RunStatus.NOT_STEADY, RunStatus.FAILED}:
        return Verdict.INCONCLUSIVE
    if observe:
        # Nothing was restored by Tremor, so restore does not enter the rule.
        return Verdict.HELD if final_ok and not refuted else Verdict.REFUTED
    if status is RunStatus.ABORTED:
        return Verdict.REFUTED
    if restore is not None and restore.ok and final_ok and not refuted:
        return Verdict.HELD
    return Verdict.REFUTED


def observed_symptoms(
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


def _recorder(open_fault: OpenFault) -> Callable[[UndoAction], None]:
    """Record an undo step, turning any failure into an EngineError for the engine."""

    def record(action: UndoAction) -> None:
        try:
            open_fault.record(action)
        except Exception as exc:
            raise EngineError(
                f"could not record {action.label!r} in the fault ledger, so it was not done: {exc}"
            ) from exc

    return record


def _settle(
    open_fault: OpenFault, note: LedgerNote, restore: RestoreResult | None, *, injected: bool
) -> LedgerNote:
    """Close the entry after a full restore, or if nothing was injected.

    Otherwise leave it open for ``tremor recover``.
    """
    try:
        if not injected or (restore is not None and restore.ok):
            open_fault.close()
            return note.model_copy(update={"state": "closed"})
        detail = restore.detail if restore is not None else "restore did not run"
        open_fault.leave_open(detail)
        return note.model_copy(
            update={"state": "open", "detail": f"left open for tremor recover: {detail}"}
        )
    except Exception as exc:
        return note.model_copy(
            update={"state": "open", "detail": f"could not update the ledger entry: {exc}"}
        )


def refused_run(
    experiment: Experiment,
    reason: str,
    *,
    engine: str,
    context: str | None = None,
    expect: str = "held",
    started_by: str | None = None,
    file_hash: str | None = None,
    approved_by: str | None = None,
    approval_signatures: Sequence[Proof] = (),
) -> RunResult:
    """The record of a run that was asked for but not allowed to start."""
    now = datetime.now(timezone.utc)
    return RunResult(
        tremor_version=__version__,
        run_id=uuid.uuid4().hex[:12],
        experiment=experiment,
        engine=engine,
        context=context,
        expect=expect,
        started_by=started_by,
        file_hash=file_hash,
        approved_by=approved_by,
        approval_signatures=list(approval_signatures),
        status=RunStatus.REFUSED,
        verdict=Verdict.INCONCLUSIVE,
        dry_run=False,
        started_at=now,
        finished_at=now,
        probe_results=[],
        error=reason,
    )


def run_experiment(
    experiment: Experiment,
    engine: Engine | None,
    *,
    prober: ProbeEvaluator | None = None,
    dry_run: bool = False,
    observe: bool = False,
    external: Watched | None = None,
    on_result: Callable[[ProbeResult], None] | None = None,
    context: str | None = None,
    cluster_uid: str | None = None,
    expect: str = "held",
    started_by: str | None = None,
    file_hash: str | None = None,
    approved_by: str | None = None,
    approval_signatures: Sequence[Proof] = (),
    checkpoint: Callable[[RunResult], None] | None = None,
    ledger: Ledger | None = None,
    kill_switch: KillSwitch | None = None,
    request: RequestWatch | None = None,
    run_id: str | None = None,
    observers: Sequence[RunObserver] = (),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> RunResult:
    """Run the experiment and return its record.

    ``checkpoint``, if given, is called with an ``in-progress`` record just before a
    real injection, carrying the engine's manual undo steps when it offers them. If
    the checkpoint raises, nothing is injected and the run fails.

    ``ledger``, if given, gets an entry just before a real injection, and the engine
    records each undo step in it before making the change. The entry is deleted
    after a successful restore and left open otherwise, for ``tremor recover``. If
    the entry cannot be written, nothing is injected and the run fails.

    ``kill_switch``, if given, is read just before a real injection or a watch and on a timer
    until the fault window ends. When it is on or unreadable the run aborts, halts and
    restores, and proves nothing about the hypothesis.

    ``request``, if given, is the run request this run answers. It is read at the same times,
    and the run stops in the same way once nobody wants it any more.

    ``external``, only with ``observe``, is the other tool's run. Tremor waits for it to start
    before it watches, stops it on an abort if it may, and needs it to have worked before it
    calls the hypothesis held.

    ``observers`` are told as each phase starts and what was injected.
    """
    global _cleanup_active
    started = datetime.now(timezone.utc)
    run_id = run_id or uuid.uuid4().hex[:12]
    watching = _Observers(observers)

    def _provisional(manual: list[str]) -> RunResult:
        return RunResult(
            tremor_version=__version__,
            run_id=run_id,
            experiment=experiment,
            engine=engine.name if engine is not None else EXTERNAL_ENGINE,
            context=context,
            cluster_uid=cluster_uid,
            expect=expect,
            started_by=started_by,
            file_hash=file_hash,
            approved_by=approved_by,
            approval_signatures=list(approval_signatures),
            ledger=None
            if ledger is None
            else LedgerNote(location=ledger.store.location, entry=entry_name(run_id), state="open"),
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
    if external is not None and not observe:
        raise ValueError("another tool's run is only for observe")
    if is_external_fault(experiment) and not observe:
        raise ValueError("an external fault is another tool's to inject: set observe")
    session = _Session(
        experiment,
        prober or Prober(),
        clock,
        sleep=sleep,
        enforce_aborts=not observe or (external is not None and external.stops),
        on_result=on_result,
    )
    status = RunStatus.COMPLETED
    injection: Injection | None = None
    injected = False
    before: TargetSnapshot | None = None
    abort_reason: str | None = None
    abort_cause: AbortCause | None = None
    halt_note: str | None = None
    error: str | None = None
    restore: RestoreResult | None = None
    final_ok = False
    interrupted = False
    tripped = False
    open_fault: OpenFault | None = None
    ledger_note: LedgerNote | None = None
    bound = False
    external_run: ExternalRun | None = None
    doubt: str | None = None
    watch = (
        HaltWatch(
            kill_switch,
            interval_seconds=experiment.steady_state.interval_seconds,
            sleep=sleep,
            clock=clock,
        )
        if kill_switch is not None and not dry_run
        else None
    )
    stops: list[HaltWatch | RequestWatch] = [w for w in (watch, request) if w is not None]

    def poll_stops() -> None:
        for stop in stops:
            stop.poll()

    try:
        watching.phase("steady-state")
        if engine is not None and not observe:
            before = engine.snapshot(experiment)
        if external is not None:
            external.prepare()
        if not session.check_all("before"):
            status = RunStatus.NOT_STEADY
            error = (
                "steady state not met before injection; no fault injected"
                if external is None
                else "steady state not met before the fault, so Tremor did not watch it"
            )
        elif observe:
            # An external tool injects the fault. Tremor only watches.
            for stop in stops:
                stop.check()
            session.poll_stop = poll_stops
            if external is not None:
                external.await_start()
            watching.phase("hold")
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
            watching.phase("inject")
            for stop in stops:
                stop.check()
            if stops:
                session.poll_stop = poll_stops
                if isinstance(engine, StopsEarly):
                    engine.set_stop_check(poll_stops)
            if ledger is not None and not dry_run:
                try:
                    open_fault = ledger.open(
                        run_id=run_id, experiment=experiment, engine=engine.name, context=context
                    )
                except Exception as exc:
                    ledger_note = LedgerNote(
                        location=ledger.store.location,
                        entry=entry_name(run_id),
                        state="not-written",
                        detail=str(exc),
                    )
                    raise EngineError(
                        f"could not write the fault ledger entry ({ledger.store.location}), "
                        f"so nothing was injected: {exc}"
                    ) from exc
                ledger_note = LedgerNote(
                    location=open_fault.location, entry=open_fault.entry_name, state="open"
                )
                if isinstance(engine, RecordsUndo):
                    engine.set_undo_recorder(_recorder(open_fault), run_id)
                    bound = True
                open_fault.start_heartbeat()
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
            watching.injected(injection)
            if not dry_run:
                watching.phase("hold")
                _hold(
                    session,
                    experiment.duration_seconds,
                    experiment.steady_state.interval_seconds,
                    sleep,
                    clock,
                )
                if isinstance(engine, ChecksFault):
                    doubt = engine.fault_doubt(injection)
    except _Aborted as exc:
        status = RunStatus.ABORTED
        abort_reason = str(exc)
        abort_cause = "probe"
        tripped = True
    except KillSwitchEngaged as exc:
        status = RunStatus.ABORTED
        abort_reason = str(exc)
        abort_cause = "kill-switch"
        interrupted = True
    except RequestEnded as exc:
        status = RunStatus.ABORTED
        abort_reason = str(exc)
        abort_cause = "cancelled"
        interrupted = True
    except KeyboardInterrupt as exc:
        status = RunStatus.ABORTED
        abort_reason = (
            "terminated by SIGTERM" if isinstance(exc, _Terminated) else "interrupted by operator"
        )
        abort_cause = "interrupted"
        interrupted = True
    except NothingOptedIn as exc:
        status = RunStatus.FAILED
        error = str(exc)
        injected = False
    except EngineError as exc:
        status = RunStatus.FAILED
        error = str(exc)
    if injected and injection is None and isinstance(engine, ReportsPartial):
        injection = engine.injected_so_far()
        if injection is not None:
            watching.injected(injection)

    _cleanup_active = True
    try:
        if (
            engine is not None
            and status is not RunStatus.COMPLETED
            and injection is not None
            and not injection.dry_run
        ):
            watching.phase("halt")
            try:
                halt_note = engine.halt(injection)
            except EngineError as exc:
                halt_note = f"halt failed: {exc}"

        if external is not None:
            if external.stops and status is not RunStatus.COMPLETED:
                watching.phase("halt")
                try:
                    halt_note = external.halt(wait=not interrupted)
                except EngineError as exc:
                    halt_note = f"halt failed: {exc}"
            external_run, doubt = external.settle(wait=not interrupted)

        if injected:
            # Also runs after an engine error mid-injection: pods may already be gone.
            if engine is None:
                raise RuntimeError("engine is required to restore")
            watching.phase("restore")
            restore = engine.restore(experiment, before)
        if open_fault is not None and ledger_note is not None:
            ledger_note = _settle(open_fault, ledger_note, restore, injected=injected)
        if (injected or observe) and not interrupted:
            watching.phase("verify")
            final_ok = session.check_all("after")

        after = _safe_snapshot(engine, experiment) if engine is not None else None
    finally:
        _cleanup_active = False
        if open_fault is not None:
            open_fault.stop_heartbeat()
        if bound and isinstance(engine, RecordsUndo):
            engine.set_undo_recorder(None, run_id)
        if stops and isinstance(engine, StopsEarly):
            engine.set_stop_check(None)

    verdict = _verdict(
        status,
        dry_run,
        interrupted,
        restore,
        final_ok,
        refuted_so_far(experiment, session.results),
        observe=observe,
    )
    if verdict is Verdict.HELD and doubt is not None:
        # The service was fine, but perhaps only because there was no fault.
        verdict, status, error = Verdict.INCONCLUSIVE, RunStatus.FAILED, doubt
    return RunResult(
        tremor_version=__version__,
        run_id=run_id,
        ledger=ledger_note,
        experiment=experiment,
        engine=engine.name if engine is not None else EXTERNAL_ENGINE,
        context=context,
        cluster_uid=cluster_uid,
        expect=expect,
        started_by=started_by,
        file_hash=file_hash,
        approved_by=approved_by,
        approval_signatures=list(approval_signatures),
        status=status,
        verdict=verdict,
        symptoms=observed_symptoms(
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
        abort_cause=abort_cause,
        halt_note=halt_note,
        restore=restore,
        error=error,
        external_run=external_run,
    )
