"""Observe mode: watch probes while an external tool injects a fault.

Tremor does not inject, restore or abort in this mode. It runs the probes and
applies the same verdict rule as a push run. The verdict endpoint reports the
running verdict, so a tool that polls a health check can stop on a refutation.

The endpoint is plain HTTP and has no authentication. It binds 127.0.0.1 by
default. It reports only the experiment name and a verdict, but any caller that
can reach it can read that, so do not expose it beyond the host without a
protecting proxy.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tremor.runner import ProbeResult, _tolerance_exceeded
from tremor.schema import Experiment

VERDICT_PATH = "/verdict"
RUNNING = "running"
REFUTED = "refuted"


class VerdictState:
    """Thread-safe running verdict for one observe run."""

    def __init__(self, experiment: Experiment) -> None:
        self._experiment = experiment
        self._results: list[ProbeResult] = []
        self._verdict = RUNNING
        self._lock = threading.Lock()

    def add(self, result: ProbeResult) -> None:
        with self._lock:
            self._results.append(result)
            if _tolerance_exceeded(self._experiment, self._results):
                self._verdict = REFUTED

    def finish(self, verdict: str) -> None:
        with self._lock:
            self._verdict = verdict

    def status(self) -> tuple[int, dict[str, Any]]:
        with self._lock:
            verdict = self._verdict
        code = 503 if verdict == REFUTED else 200
        return code, {"verdict": verdict, "experiment": self._experiment.metadata.name}


def serve_verdict(state: VerdictState, host: str, port: int) -> ThreadingHTTPServer:
    """Return a server for GET /verdict. The caller starts and stops it."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] != VERDICT_PATH:
                self._send(404, {"error": "not found"})
                return
            code, body = state.status()
            self._send(code, body)

        def _send(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            return None

    return ThreadingHTTPServer((host, port), _Handler)
