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
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from tremor.runner import ProbeResult, refuted_so_far, steady_now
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
        self._over = False
        self._lock = threading.Lock()

    def add(self, result: ProbeResult) -> None:
        with self._lock:
            self._results.append(result)
            if refuted_so_far(self._experiment, self._results):
                self._verdict = REFUTED

    def finish(self, verdict: str) -> None:
        with self._lock:
            self._verdict = verdict
            self._over = True

    def status(self, require: Literal["steady"] | None = None) -> tuple[int, dict[str, Any]]:
        """200 until the run is refuted. With ``steady``, 200 while every probe passed its
        latest check, whatever came before, and never once the run is over."""
        with self._lock:
            verdict = self._verdict
            steady = not self._over and steady_now(self._experiment, self._results)
        body: dict[str, Any] = {"verdict": verdict, "experiment": self._experiment.metadata.name}
        if require is None:
            return 503 if verdict == REFUTED else 200, body
        return 200 if steady else 503, {**body, "steady": steady}


def serve_verdict(state: VerdictState, host: str, port: int) -> ThreadingHTTPServer:
    """Return a server for GET /verdict. The caller starts and stops it."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path != VERDICT_PATH:
                self._send(404, {"error": "not found"})
                return
            required = parse_qs(url.query, keep_blank_values=True).get("require")
            if required not in (None, ["steady"]):
                self._send(400, {"error": "the only requirement here is require=steady"})
                return
            code, body = state.status("steady" if required else None)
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
