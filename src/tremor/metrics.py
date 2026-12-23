"""Prometheus metrics from the in-cluster runner.

A run Job is gone before Prometheus would scrape it, so the long-lived runner counts
for it: each finished run once, after its outcome is on the approval's status. The
gauges describe the cluster and come only from the leader, so replicas never report
the same fault twice.

Counters start at zero when a runner pod starts, which ``rate()`` and ``increase()``
handle. Every series of a known experiment is present from the first pass, so the
first run after a restart is an increase and not a new series.

The text format is written here rather than with a client library, to keep the runner
image to what it needs.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterable
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Literal, get_args

from tremor.controller import FinishedRun, ReconcileResult
from tremor.ledger import (
    DEFAULT_STALE_SECONDS,
    EntryState,
    LedgerStore,
    StoredEntry,
    is_orphaned,
)
from tremor.runner import AbortCause, Verdict

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
#: Seconds. The top bucket is the longest restore timeout a run usually has.
RESTORE_BUCKETS = (1, 2, 5, 10, 20, 30, 60, 120, 300, 600)
_RESULTS = ("completed", "failed", "refused", "missed")
_VERDICTS = tuple(v.value for v in Verdict)
_CAUSES: tuple[str, ...] = get_args(AbortCause)

_Labels = tuple[tuple[str, str], ...]

#: name -> (type, help), in the order they are served.
_FAMILIES: dict[str, tuple[Literal["counter", "gauge", "histogram"], str]] = {
    "tremor_runs_total": (
        "counter",
        "Approved runs that ended: completed with a verdict, failed without one, "
        "refused, or missed their scheduled time.",
    ),
    "tremor_verdicts_total": ("counter", "Completed runs by verdict."),
    "tremor_aborts_total": ("counter", "Runs stopped early, by what stopped them."),
    "tremor_restore_failures_total": (
        "counter",
        "Runs whose blast radius did not return to its baseline in time.",
    ),
    "tremor_restore_duration_seconds": (
        "histogram",
        "Time successful restores waited for the blast radius to return to its baseline.",
    ),
    "tremor_runs_in_progress": ("gauge", "Run Jobs started and not finished."),
    "tremor_open_faults": ("gauge", "Faults in the ledger that are not undone yet."),
    "tremor_orphaned_faults": (
        "gauge",
        "Open faults whose run is gone or gave up restoring them. Alert on any above 0.",
    ),
    "tremor_ledger_readable": ("gauge", "1 if the last read of the fault ledger worked."),
    "tremor_runner_leader": ("gauge", "1 on the replica that starts Jobs."),
}
#: Gauges only the leader reports.
_LEADER_GAUGES = (
    "tremor_runs_in_progress",
    "tremor_open_faults",
    "tremor_orphaned_faults",
    "tremor_ledger_readable",
)


def unattended(stored: StoredEntry, now: datetime) -> bool:
    """True if nothing is looking after this fault, or what did gave up.

    A failed ``tremor recover`` renews the heartbeat, so the entry stops looking stale
    for a while although the fault is still there. It counts all the same.
    """
    entry = stored.entry
    return (
        is_orphaned(stored, now=now, stale_seconds=DEFAULT_STALE_SECONDS)
        or entry.state is EntryState.RECOVERING
        or entry.restore_detail is not None
        or bool(entry.outcomes)
    )


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _number(value: float) -> str:
    return str(int(value)) if value == int(value) else repr(value)


def _sample(name: str, labels: _Labels, value: float) -> str:
    text = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
    return f"{name}{{{text}}} {_number(value)}" if text else f"{name} {_number(value)}"


#: No restore observed yet, as (count per bucket, sum, count).
_NO_RESTORES: tuple[list[int], float, int] = ([0] * len(RESTORE_BUCKETS), 0.0, 0)


class RunnerMetrics:
    """What one runner replica has counted. Safe to render while it is updated."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, dict[_Labels, float]] = {name: {} for name in _FAMILIES}
        #: fault type -> observed restore times, in the shape of _NO_RESTORES
        self._restores: dict[str, tuple[list[int], float, int]] = {}
        self._set("tremor_runner_leader", 0)

    def _set(self, name: str, value: float) -> None:
        self._values[name] = {(): value}

    def _add(self, name: str, amount: int, **labels: str) -> None:
        key = tuple(sorted(labels.items()))
        series = self._values[name]
        series[key] = series.get(key, 0) + amount

    def _prepare(self, experiment: str) -> None:
        for result in _RESULTS:
            self._add("tremor_runs_total", 0, experiment=experiment, result=result)
        for verdict in _VERDICTS:
            self._add("tremor_verdicts_total", 0, experiment=experiment, verdict=verdict)
        for cause in _CAUSES:
            self._add("tremor_aborts_total", 0, experiment=experiment, cause=cause)
        self._add("tremor_restore_failures_total", 0, experiment=experiment)

    def _count(self, run: FinishedRun) -> None:
        name = run.experiment
        self._add("tremor_runs_total", 1, experiment=name, result=run.phase.lower())
        if run.verdict is not None:
            self._add("tremor_verdicts_total", 1, experiment=name, verdict=run.verdict)
        if run.abort_cause is not None:
            self._add("tremor_aborts_total", 1, experiment=name, cause=run.abort_cause)
        if run.restore_ok is False:
            self._add("tremor_restore_failures_total", 1, experiment=name)
        elif run.restore_ok and run.restore_seconds is not None and run.fault:
            seconds = run.restore_seconds
            buckets, total, count = self._restores.get(run.fault, _NO_RESTORES)
            buckets = [n + (seconds <= le) for n, le in zip(buckets, RESTORE_BUCKETS, strict=True)]
            self._restores[run.fault] = (buckets, total + seconds, count + 1)

    def observe(self, result: ReconcileResult) -> None:
        """Count what one reconcile pass finished."""
        with self._lock:
            for name in {*result.experiments, *(r.experiment for r in result.finished)}:
                self._prepare(name)
            for fault in result.experiments.values():
                self._restores.setdefault(fault, _NO_RESTORES)
            for run in result.finished:
                self._count(run)
            self._set("tremor_runs_in_progress", result.running)

    def read_ledger(self, store: LedgerStore, now: datetime) -> None:
        """Count open and orphaned faults. If the ledger cannot be read, report neither."""
        try:
            entries = [s for s in store.list() if s.entry.state is not EntryState.RECOVERED]
        except Exception:
            with self._lock:
                self._set("tremor_ledger_readable", 0)
                self._values["tremor_open_faults"] = {}
                self._values["tremor_orphaned_faults"] = {}
            return
        with self._lock:
            self._set("tremor_ledger_readable", 1)
            self._set("tremor_open_faults", len(entries))
            self._set("tremor_orphaned_faults", sum(unattended(s, now) for s in entries))

    def set_leading(self, leading: bool) -> None:
        with self._lock:
            self._set("tremor_runner_leader", int(leading))
            if not leading:
                for name in _LEADER_GAUGES:
                    self._values[name] = {}

    def _histogram(self, name: str) -> Iterable[str]:
        for fault, (buckets, total, count) in sorted(self._restores.items()):
            labels: _Labels = (("fault", fault),)
            for le, n in zip(RESTORE_BUCKETS, buckets, strict=True):
                yield _sample(f"{name}_bucket", (*labels, ("le", str(le))), n)
            yield _sample(f"{name}_bucket", (*labels, ("le", "+Inf")), count)
            yield _sample(f"{name}_sum", labels, total)
            yield _sample(f"{name}_count", labels, count)

    def render(self) -> str:
        """Every metric in the Prometheus text format."""
        lines: list[str] = []
        with self._lock:
            for name, (kind, text) in _FAMILIES.items():
                samples = (
                    list(self._histogram(name))
                    if kind == "histogram"
                    else [_sample(name, k, v) for k, v in sorted(self._values[name].items())]
                )
                if samples:
                    lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}", *samples]
        return "\n".join(lines) + "\n"


class _Server(ThreadingHTTPServer):
    daemon_threads = True


class _DualStackServer(_Server):
    """Listens on IPv4 and IPv6, so it is reachable whichever the cluster uses."""

    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def serve_metrics(metrics: RunnerMetrics, port: int, *, bind: str = "") -> ThreadingHTTPServer:
    """Serve ``GET /metrics`` on a background thread, on every address unless ``bind``."""

    class Handler(BaseHTTPRequestHandler):
        #: Seconds a client may take to send its request.
        timeout = 5
        server_version = "tremor"
        sys_version = ""

        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] != "/metrics":
                self.send_error(404)
                return
            body = metrics.render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """A scrape every few seconds would drown the runner's own log."""

    dual = not bind and socket.has_dualstack_ipv6()
    server = (_DualStackServer if dual else _Server)((bind, port), Handler)
    threading.Thread(target=server.serve_forever, name="tremor-metrics", daemon=True).start()
    return server
