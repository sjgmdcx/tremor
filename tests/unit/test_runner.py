from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest
import yaml

from tremor.engines.base import EngineError, Injection, NothingOptedIn
from tremor.runner import RunResult, RunStatus, Verdict, run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    # 30s duration, 5s interval, abort on 2 consecutive demo-responds failures.
    return parse_experiment(valid_yaml)


def _run(
    experiment: Experiment,
    engine: FakeEngine | None = None,
    prober: FakeProber | None = None,
    clock: FakeClock | None = None,
    dry_run: bool = False,
) -> tuple[RunResult, FakeEngine, FakeProber, FakeClock]:
    engine = engine or FakeEngine()
    prober = prober or FakeProber()
    clock = clock or FakeClock()
    result = run_experiment(
        experiment, engine, prober=prober, sleep=clock.sleep, clock=clock, dry_run=dry_run
    )
    return result, engine, prober, clock


def test_happy_path_holds_hypothesis(experiment: Experiment) -> None:
    result, engine, _, clock = _run(experiment)

    assert result.status is RunStatus.COMPLETED
    assert result.verdict is Verdict.HELD
    assert clock.now == pytest.approx(experiment.duration_seconds)
    assert engine.calls == ["snapshot", "inject(dry_run=False)", "restore", "snapshot"]
    assert result.restore is not None
    assert result.restore.ok
    assert result.abort_reason is None


def test_probes_evaluated_before_during_and_after(experiment: Experiment) -> None:
    result, _, _, _ = _run(experiment)
    phases = [r.phase for r in result.probe_results]

    assert phases.count("before") == 2
    assert phases.count("after") == 2
    # 30s at a 5s interval: evaluations at t=0,5,...,25 for each of two probes.
    assert phases.count("during") == 12
    assert phases[:2] == ["before", "before"]
    assert phases[-2:] == ["after", "after"]


def test_steady_state_not_met_skips_injection(experiment: Experiment) -> None:
    prober = FakeProber(script={"demo-responds": [False]})

    result, engine, _, _ = _run(experiment, prober=prober)

    assert result.status is RunStatus.NOT_STEADY
    assert result.verdict is Verdict.INCONCLUSIVE
    assert result.injection is None
    assert not any(c.startswith("inject") for c in engine.calls)
    assert "restore" not in engine.calls


def test_failed_probe_aborts_halts_and_restores(experiment: Experiment) -> None:
    # before: pass; during: pass, fail, fail -> abort at the third during check (t=10s).
    prober = FakeProber(script={"demo-responds": [True, True, False, False, True]})

    result, engine, _, clock = _run(experiment, prober=prober)

    assert result.status is RunStatus.ABORTED
    assert result.verdict is Verdict.REFUTED
    assert "demo-responds" in (result.abort_reason or "")
    assert "2 consecutive" in (result.abort_reason or "")
    assert clock.now == pytest.approx(10)
    assert engine.calls.index("halt") < engine.calls.index("restore")
    assert result.restore is not None
    assert result.restore.ok


def test_intermittent_failure_below_threshold_does_not_abort(experiment: Experiment) -> None:
    prober = FakeProber(script={"demo-responds": [True, False, True, False, True]})

    result, engine, _, _ = _run(experiment, prober=prober)

    assert result.status is RunStatus.COMPLETED
    assert "halt" not in engine.calls


def test_failing_probe_without_abort_condition_refutes_at_end(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["abortConditions"] = []
    exp = parse_experiment(yaml.safe_dump(data))
    # error-rate-low: passes before, fails from then on.
    prober = FakeProber(script={"error-rate-low": [True, False]})

    result, _, _, _ = _run(exp, prober=prober)

    assert result.status is RunStatus.COMPLETED
    assert result.verdict is Verdict.REFUTED


def test_prober_exception_counts_as_failure(experiment: Experiment) -> None:
    prober = FakeProber(raise_for={"demo-responds"})

    result, _, _, _ = _run(experiment, prober=prober)

    assert result.status is RunStatus.NOT_STEADY
    first = result.probe_results[0]
    assert not first.ok
    assert "prober bug" in first.detail


def test_engine_api_timeout_fails_run_and_still_restores(experiment: Experiment) -> None:
    engine = FakeEngine(fail_inject=True)

    result, _, _, _ = _run(experiment, engine=engine)

    assert result.status is RunStatus.FAILED
    assert result.verdict is Verdict.INCONCLUSIVE
    assert "timed out" in (result.error or "")
    assert "restore" in engine.calls


def test_restore_failure_refutes(experiment: Experiment) -> None:
    result, _, _, _ = _run(experiment, engine=FakeEngine(restore_ok=False))

    assert result.status is RunStatus.COMPLETED
    assert result.verdict is Verdict.REFUTED
    assert result.restore is not None
    assert not result.restore.ok


def test_interrupt_aborts_halts_and_restores(experiment: Experiment) -> None:
    engine = FakeEngine()

    def interrupted(_: float) -> None:
        raise KeyboardInterrupt

    result = run_experiment(experiment, engine, prober=FakeProber(), sleep=interrupted)

    assert result.status is RunStatus.ABORTED
    assert result.abort_reason == "interrupted by operator"
    assert result.abort_cause == "interrupted"
    assert result.verdict is Verdict.INCONCLUSIVE
    assert "halt" in engine.calls
    assert "restore" in engine.calls


def test_dry_run_checks_steady_state_only(experiment: Experiment) -> None:
    result, engine, _, clock = _run(experiment, dry_run=True)

    assert result.status is RunStatus.COMPLETED
    assert result.verdict is Verdict.INCONCLUSIVE
    assert clock.now == 0
    assert "restore" not in engine.calls
    assert {r.phase for r in result.probe_results} == {"before"}


def test_result_is_json_serialisable(experiment: Experiment) -> None:
    result, _, _, _ = _run(experiment)
    data = json.loads(result.model_dump_json(by_alias=True))
    assert data["status"] == "completed"
    assert data["verdict"] == "held"
    assert data["experiment"]["metadata"]["name"] == "demo-survives-pod-loss"


def test_sigterm_aborts_halts_and_restores(experiment: Experiment) -> None:
    import os
    import signal

    from tremor.runner import handle_sigterm

    engine = FakeEngine()

    def terminate(_: float) -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    with handle_sigterm():
        result = run_experiment(experiment, engine, prober=FakeProber(), sleep=terminate)

    assert result.status is RunStatus.ABORTED
    assert result.abort_reason == "terminated by SIGTERM"
    assert result.verdict is Verdict.INCONCLUSIVE
    assert "halt" in engine.calls
    assert "restore" in engine.calls


def test_sigterm_during_restore_does_not_interrupt_it(experiment: Experiment) -> None:
    import os
    import signal

    from tremor.runner import handle_sigterm

    engine = FakeEngine()
    real_restore = engine.restore
    sent: list[bool] = []

    def restore_then_signal(exp: Experiment, before: object) -> object:
        if not sent:
            sent.append(True)
            os.kill(os.getpid(), signal.SIGTERM)
        return real_restore(exp, before)  # type: ignore[arg-type]

    def first_sigterm(_: float) -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    engine.restore = restore_then_signal  # type: ignore[method-assign,assignment]
    with handle_sigterm():
        result = run_experiment(experiment, engine, prober=FakeProber(), sleep=first_sigterm)

    assert result.restore is not None
    assert result.restore.ok
    assert engine.calls.count("restore") == 1


def test_handle_sigterm_restores_previous_handler() -> None:
    import signal

    from tremor.runner import handle_sigterm

    before = signal.getsignal(signal.SIGTERM)
    with handle_sigterm():
        assert signal.getsignal(signal.SIGTERM) is not before
    assert signal.getsignal(signal.SIGTERM) is before


# --- symptoms -----------------------------------------------------------------


def test_clean_run_has_no_symptoms(experiment: Experiment) -> None:
    result, _, _, _ = _run(experiment)
    assert result.symptoms == []


def test_not_steady_symptoms(experiment: Experiment) -> None:
    from tremor.symptoms import Symptom

    result, _, _, _ = _run(experiment, prober=FakeProber(script={"demo-responds": [False]}))
    assert result.symptoms == [Symptom.NOT_STEADY, Symptom.PROBE_HTTP_STATUS]


def test_abort_symptoms_are_deduplicated_in_order(experiment: Experiment) -> None:
    from tremor.symptoms import Symptom

    prober = FakeProber(script={"demo-responds": [True, True, False, False, False, True]})
    result, _, _, _ = _run(experiment, prober=prober)
    assert result.status is RunStatus.ABORTED
    assert result.symptoms == [Symptom.PROBE_HTTP_STATUS, Symptom.ABORT_TRIPPED]


def test_operator_interrupt_is_not_an_abort_trip(experiment: Experiment) -> None:
    def interrupted(_: float) -> None:
        raise KeyboardInterrupt

    result = run_experiment(experiment, FakeEngine(), prober=FakeProber(), sleep=interrupted)
    assert result.symptoms == []


def test_single_replica_symptom(experiment: Experiment) -> None:
    from tremor.symptoms import Symptom

    result, _, _, _ = _run(experiment, engine=FakeEngine(ready_before=1))
    assert result.symptoms == [Symptom.SINGLE_REPLICA]


def test_slow_restore_symptom(experiment: Experiment) -> None:
    from tremor.symptoms import Symptom

    # Default restore timeout is 120s; half of it counts as slow.
    result, _, _, _ = _run(experiment, engine=FakeEngine(restore_waited=60.0))
    assert result.restore is not None
    assert result.restore.ok
    assert result.symptoms == [Symptom.RESTORE_SLOW]
    fast, _, _, _ = _run(experiment, engine=FakeEngine(restore_waited=59.9))
    assert fast.symptoms == []


def test_failed_restore_symptom(experiment: Experiment) -> None:
    from tremor.symptoms import Symptom

    result, _, _, _ = _run(experiment, engine=FakeEngine(restore_ok=False, restore_waited=120.0))
    assert result.symptoms == [Symptom.RESTORE_FAILED]


def test_symptoms_serialise_as_plain_strings(experiment: Experiment) -> None:
    result, _, _, _ = _run(experiment, engine=FakeEngine(ready_before=1))
    assert json.loads(result.model_dump_json(by_alias=True))["symptoms"] == ["single_replica"]


# --- failures during the fault refute the hypothesis ----------------------------


def _no_abort(valid_yaml: str, **probe_changes: object) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["abortConditions"] = []
    data["steadyState"]["probes"][1].update(probe_changes)
    return parse_experiment(yaml.safe_dump(data))


# error-rate-low: passes before, fails once during the fault, passes again afterwards.
_BLIP = {"error-rate-low": [True, False, True]}


def test_a_probe_failing_during_the_fault_refutes_even_if_it_recovers(valid_yaml: str) -> None:
    result, _, _, _ = _run(_no_abort(valid_yaml), prober=FakeProber(script=dict(_BLIP)))

    assert result.status is RunStatus.COMPLETED
    assert result.restore is not None
    assert result.restore.ok
    assert result.verdict is Verdict.REFUTED


def test_tolerated_failures_allow_a_blip(valid_yaml: str) -> None:
    exp = _no_abort(valid_yaml, toleratedFailures=1)
    result, _, _, _ = _run(exp, prober=FakeProber(script=dict(_BLIP)))
    assert result.verdict is Verdict.HELD


def test_more_failures_than_tolerated_refute(valid_yaml: str) -> None:
    exp = _no_abort(valid_yaml, toleratedFailures=1)
    prober = FakeProber(script={"error-rate-low": [True, False, False, True]})
    result, _, _, _ = _run(exp, prober=prober)
    assert result.verdict is Verdict.REFUTED


def test_tolerance_is_counted_per_probe(valid_yaml: str) -> None:
    # One failure each on two probes, each within its own tolerance of 1.
    data = yaml.safe_load(valid_yaml)
    data["abortConditions"] = []
    for probe in data["steadyState"]["probes"]:
        probe["toleratedFailures"] = 1
    exp = parse_experiment(yaml.safe_dump(data))
    prober = FakeProber(
        script={"demo-responds": [True, False, True], "error-rate-low": [True, False, True]}
    )
    result, _, _, _ = _run(exp, prober=prober)
    assert result.verdict is Verdict.HELD


def test_failures_before_the_fault_do_not_count_as_during(valid_yaml: str) -> None:
    # Not steady stays inconclusive; it is never turned into a refutation.
    prober = FakeProber(script={"error-rate-low": [False]})
    result, _, _, _ = _run(_no_abort(valid_yaml), prober=prober)
    assert result.status is RunStatus.NOT_STEADY
    assert result.verdict is Verdict.INCONCLUSIVE


def test_abort_cause_says_what_stopped_the_run(experiment: Experiment) -> None:
    clean, _, _, _ = _run(experiment)
    assert clean.abort_cause is None
    tripped, _, _, _ = _run(
        experiment, prober=FakeProber(script={"demo-responds": [True, True, False, False]})
    )
    assert tripped.abort_cause == "probe"
    assert json.loads(tripped.model_dump_json(by_alias=True))["abortCause"] == "probe"


@dataclass
class _DoubtfulEngine(FakeEngine):
    doubt: str | None = None

    def fault_doubt(self, injection: Injection) -> str | None:
        self.calls.append("fault_doubt")
        return self.doubt


def _run_doubtful(valid_yaml: str, engine: FakeEngine, **kw: Any) -> RunResult:
    clock = FakeClock()
    prober = kw.pop("prober", FakeProber())
    return run_experiment(
        parse_experiment(valid_yaml), engine, prober=prober, sleep=clock.sleep, clock=clock, **kw
    )


def test_a_fault_that_ended_early_proves_nothing(valid_yaml: str) -> None:
    """The service was fine, but perhaps only because there was no fault."""
    engine = _DoubtfulEngine(doubt="something put the routes back")
    result = _run_doubtful(valid_yaml, engine)
    assert (result.verdict, result.status) == (Verdict.INCONCLUSIVE, RunStatus.FAILED)
    assert result.error == "something put the routes back"
    assert engine.calls.index("fault_doubt") < engine.calls.index("restore")
    assert result.restore is not None
    assert result.restore.ok


def test_a_fault_that_lasted_leaves_the_verdict_alone(valid_yaml: str) -> None:
    assert _run_doubtful(valid_yaml, _DoubtfulEngine()).verdict is Verdict.HELD


def test_a_dry_run_has_no_fault_to_doubt(valid_yaml: str) -> None:
    engine = _DoubtfulEngine(doubt="no")
    result = _run_doubtful(valid_yaml, engine, dry_run=True)
    assert result.error is None
    assert "fault_doubt" not in engine.calls


def test_a_run_nobody_opted_in_to_changes_nothing_and_restores_nothing(
    experiment: Experiment,
) -> None:
    """A failed restore would stop the schedule, though opting out is not damage."""

    class NobodyIn(FakeEngine):
        def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
            raise NothingOptedIn("no pods labelled chaos")

    result, engine, _, _ = _run(experiment, engine=NobodyIn(restore_ok=False))

    assert result.status is RunStatus.FAILED
    assert result.verdict is Verdict.INCONCLUSIVE
    assert result.error == "no pods labelled chaos"
    assert result.restore is None
    assert "restore" not in engine.calls


@pytest.mark.parametrize("error", [EngineError("apiserver said no"), KeyboardInterrupt()])
def test_the_record_keeps_what_was_hit_before_injection_failed(
    experiment: Experiment, error: BaseException
) -> None:
    class HalfWay(FakeEngine):
        def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
            raise error

        def injected_so_far(self) -> Injection:
            return FakeEngine().inject(experiment)

    result, engine, _, _ = _run(experiment, engine=HalfWay())

    assert result.verdict is Verdict.INCONCLUSIVE
    assert result.injection is not None
    assert result.injection.targets == ["demo-a"]
    assert "restore" in engine.calls
