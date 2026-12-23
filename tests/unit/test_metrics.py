"""The runner's Prometheus metrics: what they count and how they are served."""

from __future__ import annotations

import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tremor.controller import FinishedRun, ReconcileResult
from tremor.ledger import EntryState, LedgerEntry, LedgerError
from tremor.metrics import RunnerMetrics, serve_metrics

from .ledger_fakes import MemoryStore

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def _value(metrics: RunnerMetrics, series: str) -> float | None:
    for line in metrics.render().splitlines():
        name, _, value = line.rpartition(" ")
        if name == series:
            return float(value)
    return None


def _run(**kw: Any) -> FinishedRun:
    return FinishedRun(**{"experiment": "demo", "phase": "Completed", **kw})


def test_a_finished_run_is_counted_with_its_verdict() -> None:
    m = RunnerMetrics()
    m.observe(ReconcileResult(finished=[_run(verdict="held", restore_ok=True)]))
    assert _value(m, 'tremor_runs_total{experiment="demo",result="completed"}') == 1
    assert _value(m, 'tremor_verdicts_total{experiment="demo",verdict="held"}') == 1
    assert _value(m, 'tremor_verdicts_total{experiment="demo",verdict="refuted"}') == 0


def test_series_start_at_zero_so_increase_sees_the_first_run() -> None:
    m = RunnerMetrics()
    m.observe(ReconcileResult(experiments={"demo": "pod-delete"}))
    assert _value(m, 'tremor_runs_total{experiment="demo",result="completed"}') == 0
    assert _value(m, 'tremor_runs_total{experiment="demo",result="missed"}') == 0
    assert _value(m, 'tremor_aborts_total{cause="probe",experiment="demo"}') == 0
    assert _value(m, 'tremor_restore_failures_total{experiment="demo"}') == 0
    assert _value(m, 'tremor_restore_duration_seconds_count{fault="pod-delete"}') == 0
    assert _value(m, 'tremor_restore_duration_seconds_bucket{fault="pod-delete",le="5"}') == 0


def test_a_run_without_a_result_has_no_verdict() -> None:
    m = RunnerMetrics()
    m.observe(ReconcileResult(finished=[_run(phase="Failed"), _run(phase="Refused")]))
    assert _value(m, 'tremor_runs_total{experiment="demo",result="failed"}') == 1
    assert _value(m, 'tremor_runs_total{experiment="demo",result="refused"}') == 1
    assert _value(m, 'tremor_verdicts_total{experiment="demo",verdict="inconclusive"}') == 0


def test_aborts_are_counted_by_cause() -> None:
    m = RunnerMetrics()
    m.observe(ReconcileResult(finished=[_run(verdict="refuted", abort_cause="probe")]))
    assert _value(m, 'tremor_aborts_total{cause="probe",experiment="demo"}') == 1
    assert _value(m, 'tremor_aborts_total{cause="kill-switch",experiment="demo"}') == 0


def test_restore_time_is_a_histogram_by_fault_of_successful_restores() -> None:
    m = RunnerMetrics()
    m.observe(
        ReconcileResult(
            finished=[
                _run(fault="pod-delete", verdict="held", restore_ok=True, restore_seconds=7.0),
                _run(fault="pod-delete", verdict="refuted", restore_ok=False, restore_seconds=120),
            ]
        )
    )
    assert _value(m, 'tremor_restore_duration_seconds_bucket{fault="pod-delete",le="5"}') == 0
    assert _value(m, 'tremor_restore_duration_seconds_bucket{fault="pod-delete",le="10"}') == 1
    assert _value(m, 'tremor_restore_duration_seconds_bucket{fault="pod-delete",le="+Inf"}') == 1
    assert _value(m, 'tremor_restore_duration_seconds_sum{fault="pod-delete"}') == 7
    assert _value(m, 'tremor_restore_duration_seconds_count{fault="pod-delete"}') == 1
    assert _value(m, 'tremor_restore_failures_total{experiment="demo"}') == 1


def _entry(run_id: str, **kw: Any) -> LedgerEntry:
    return LedgerEntry(
        **{
            "run_id": run_id,
            "experiment": "demo",
            "engine": "kubernetes",
            "fault_type": "pod-delete",
            "holder": "pod/x",
            "opened_at": NOW,
            "expires_at": NOW + timedelta(minutes=10),
            **kw,
        }
    )


def test_orphaned_faults_are_those_nobody_is_looking_after() -> None:
    store = MemoryStore()
    store.create(_entry("live"))
    store.create(_entry("stale", opened_at=NOW - timedelta(minutes=5)))
    # Recover failed a moment ago, which renews the heartbeat. Still orphaned.
    store.create(_entry("gave-up", restore_detail="1/2 ready"))
    store.create(_entry("claimed", state=EntryState.RECOVERING))
    store.create(_entry("done", state=EntryState.RECOVERED))
    m = RunnerMetrics()
    m.read_ledger(store, NOW)
    assert _value(m, "tremor_open_faults") == 4
    assert _value(m, "tremor_orphaned_faults") == 3
    assert _value(m, "tremor_ledger_readable") == 1


def test_an_unreadable_ledger_never_reports_zero_orphans() -> None:
    class Broken(MemoryStore):
        def list(self) -> Any:
            raise LedgerError("forbidden")

    m = RunnerMetrics()
    m.read_ledger(MemoryStore(), NOW)
    m.read_ledger(Broken(), NOW)
    assert _value(m, "tremor_ledger_readable") == 0
    assert _value(m, "tremor_orphaned_faults") is None


def test_only_the_leader_reports_cluster_state() -> None:
    m = RunnerMetrics()
    assert _value(m, "tremor_runner_leader") == 0
    m.set_leading(True)
    m.observe(ReconcileResult(running=2))
    m.read_ledger(MemoryStore(), NOW)
    assert _value(m, "tremor_runner_leader") == 1
    assert _value(m, "tremor_runs_in_progress") == 2
    m.set_leading(False)
    assert _value(m, "tremor_runner_leader") == 0
    assert _value(m, "tremor_runs_in_progress") is None
    assert _value(m, "tremor_orphaned_faults") is None


def test_label_values_are_escaped() -> None:
    m = RunnerMetrics()
    m.observe(ReconcileResult(experiments={'a"b\\c\nd': "pod-delete"}))
    assert 'experiment="a\\"b\\\\c\\nd"' in m.render()


def test_every_family_has_help_and_type() -> None:
    m = RunnerMetrics()
    m.set_leading(True)
    m.observe(ReconcileResult(experiments={"demo": "pod-delete"}))
    m.read_ledger(MemoryStore(), NOW)
    text = m.render()
    assert text.endswith("\n")
    samples = {
        line.split("{")[0].split(" ")[0]
        for line in text.splitlines()
        if line and not line.startswith("#")
    }
    for name in samples:
        family = name.removesuffix("_bucket").removesuffix("_sum").removesuffix("_count")
        assert f"# HELP {family} " in text
        assert f"# TYPE {family} " in text


@pytest.fixture
def url() -> Iterator[str]:
    server = serve_metrics(RunnerMetrics(), 0, bind="127.0.0.1")
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_the_endpoint_serves_the_text_format(url: str) -> None:
    with urllib.request.urlopen(f"{url}/metrics", timeout=5) as resp:  # noqa: S310
        assert resp.headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
        assert b"tremor_runner_leader 0" in resp.read()


def test_the_endpoint_serves_nothing_else(url: str) -> None:
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(f"{url}/", timeout=5)  # noqa: S310
    assert err.value.code == 404
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(f"{url}/metrics", data=b"x", timeout=5)  # noqa: S310
    assert err.value.code == 501
