"""OpenTelemetry export of one run: a trace with a span per phase, and log records.

Sent as OTLP over HTTP with the JSON encoding, which the OpenTelemetry Collector accepts
on port 4318. The payload is built here rather than with the OpenTelemetry SDK, whose
exporter would add protobuf and its generated code to the runner image.

Log records go out as each phase starts, so a run that is killed has said how far it
got. Spans go out together at the end, when it is known which phase failed. Both leave
from a background thread: a collector that is slow or down never delays an abort.

Like the sinks, telemetry carries only public fields of the run record. Probe URLs and
detail, abort reasons and error text stay in the report.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from tremor import __version__
from tremor.background import Background
from tremor.sink import PostFn, post_with_retries
from tremor.sink import _default_post as _post

if TYPE_CHECKING:
    from tremor.engines.base import Injection
    from tremor.runner import ProbeResult, RunResult
    from tremor.schema import Experiment

#: The OpenTelemetry specification's own variable: ``key=value`` pairs, comma-separated,
#: with values URL-encoded. A collector's API key goes here, never in the tool config.
HEADERS_ENV = "OTEL_EXPORTER_OTLP_HEADERS"
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
_SPAN_KIND_INTERNAL = 1
_STATUS_ERROR = 2
_SEVERITY = {"INFO": 9, "WARN": 13, "ERROR": 17}


class OtlpError(ValueError):
    """The OTLP settings cannot be used."""


def validate_endpoint(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise OtlpError("must be the http or https base URL of an OTLP/HTTP receiver")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise OtlpError(f"must not contain credentials or a query; use ${HEADERS_ENV}")


def exporter_headers(endpoint: str, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Request headers from the environment. Refuses to send them over plain HTTP."""
    raw = (os.environ if environ is None else environ).get(HEADERS_ENV, "").strip()
    if not raw:
        return {}
    if urlsplit(endpoint).scheme != "https":
        raise OtlpError(f"{HEADERS_ENV} is set, so telemetry.otlp.endpoint must use https")
    headers: dict[str, str] = {}
    for pair in raw.split(","):
        name, found, value = pair.partition("=")
        name, value = name.strip(), unquote(value.strip())
        if not found or not _HEADER_NAME.fullmatch(name) or not value.isprintable():
            raise OtlpError(f"{HEADERS_ENV} must be key=value pairs separated by commas")
        headers[name] = value
    return headers


def _value(value: object) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _attributes(values: Mapping[str, object]) -> list[dict[str, Any]]:
    return [{"key": k, "value": _value(v)} for k, v in values.items() if v is not None]


@dataclass
class _Phase:
    name: str
    span_id: str
    start: int
    end: int = 0


class RunTrace:
    """Observes one run and exports it."""

    def __init__(
        self,
        endpoint: str,
        experiment: Experiment,
        run_id: str,
        *,
        headers: Mapping[str, str] | None = None,
        resource: Mapping[str, str] | None = None,
        post: PostFn | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base = endpoint.rstrip("/")
        self._headers = {
            "Content-Type": "application/json",
            "User-Agent": "tremor",
            **(headers or {}),
        }
        self._resource = {
            "attributes": _attributes(
                {"service.name": "tremor", "service.version": __version__, **(resource or {})}
            )
        }
        self._scope = {"name": "tremor", "version": __version__}
        self._post = post or _post
        self._sleep = sleep
        self._common = {
            "tremor.experiment": experiment.metadata.name,
            "tremor.run.id": run_id,
            "tremor.fault.type": experiment.fault.type,
        }
        self._target_namespace = experiment.blast_radius.namespace
        self._trace_id = secrets.token_hex(16)
        self._root_id = secrets.token_hex(8)
        self._started = time.time_ns()
        self._phases: list[_Phase] = []
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._error: str | None = None
        self._worker = Background("tremor-otlp")

    # --- what the run reports ---------------------------------------------------------

    def phase(self, name: str) -> None:
        now = time.time_ns()
        self._end_phase(now)
        self._phases.append(_Phase(name, secrets.token_hex(8), now))
        self._log("INFO", f"phase {name} started", {"tremor.phase": name})

    def injected(self, injection: Injection) -> None:
        verb = "would inject" if injection.dry_run else "injected"
        self._log(
            "INFO",
            f"{verb} {injection.fault_type} into {', '.join(injection.targets)}",
            {"tremor.engine": injection.engine},
        )

    def probe(self, result: ProbeResult) -> None:
        """Log a failed probe. Passing ones are in the report, and would be most of the log."""
        if result.ok:
            return
        self._log(
            "WARN",
            f"probe {result.name} failed",
            {
                "tremor.probe.name": result.name,
                "tremor.probe.type": result.type,
                "tremor.symptom": result.symptom.value if result.symptom is not None else None,
            },
        )

    def finish(self, result: RunResult) -> None:
        now = time.time_ns()
        failed = result.verdict.value == "refuted" or result.status.value == "failed"
        self._log(
            "ERROR" if failed else "INFO",
            f"run ended: {result.status.value}, verdict {result.verdict.value}",
            {"tremor.status": result.status.value, "tremor.verdict": result.verdict.value},
        )
        self._end_phase(now)
        errors = self._failed_phases(result)
        root = self._span("tremor.run", self._root_id, self._started, now, error=failed)
        root["attributes"] = _attributes(
            {
                **self._common,
                "tremor.engine": result.engine,
                "tremor.status": result.status.value,
                "tremor.verdict": result.verdict.value,
                "tremor.abort.cause": result.abort_cause,
                "tremor.dry_run": result.dry_run,
                "tremor.target.namespace": self._target_namespace,
                "tremor.restore.ok": result.restore.ok if result.restore is not None else None,
            }
        )
        spans = [root]
        for p in self._phases:
            span = self._span(f"tremor.{p.name}", p.span_id, p.start, p.end, error=p.name in errors)
            span["parentSpanId"] = self._root_id
            span["attributes"] = _attributes({**self._common, "tremor.phase": p.name})
            spans.append(span)
        payload = {
            "resourceSpans": [
                {
                    "resource": self._resource,
                    "scopeSpans": [{"scope": self._scope, "spans": spans}],
                }
            ]
        }
        self._worker.submit(lambda: self._send("traces", payload))

    def close(self, timeout: float) -> str | None:
        """Wait for the last export. Returns what went wrong, if anything did."""
        if not self._worker.close(timeout):
            return "some telemetry was not sent in time"
        return self._error

    # --- building and sending ---------------------------------------------------------

    def _end_phase(self, now: int) -> None:
        if self._phases and not self._phases[-1].end:
            self._phases[-1].end = now

    def _failed_phases(self, result: RunResult) -> set[str]:
        failed: set[str] = set()
        if result.status.value == "not-steady":
            failed.add("steady-state")
        if result.status.value == "failed":
            # The engine failed in the last phase before the clean-up began.
            work = [p.name for p in self._phases if p.name in {"steady-state", "inject", "hold"}]
            failed.update(work[-1:])
        if result.abort_cause == "probe":
            failed.add("hold")
        if result.restore is not None and not result.restore.ok:
            failed.add("restore")
        if any(r.phase == "after" and not r.ok for r in result.probe_results):
            failed.add("verify")
        return failed

    def _span(
        self, name: str, span_id: str, start: int, end: int, *, error: bool
    ) -> dict[str, Any]:
        return {
            "traceId": self._trace_id,
            "spanId": span_id,
            "name": name,
            "kind": _SPAN_KIND_INTERNAL,
            "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(end),
            "status": {"code": _STATUS_ERROR} if error else {},
        }

    def _log(self, severity: str, body: str, attributes: Mapping[str, object]) -> None:
        now = str(time.time_ns())
        record = {
            "timeUnixNano": now,
            "observedTimeUnixNano": now,
            "severityNumber": _SEVERITY[severity],
            "severityText": severity,
            "body": {"stringValue": body},
            "attributes": _attributes({**self._common, **attributes}),
            "traceId": self._trace_id,
            "spanId": self._phases[-1].span_id if self._phases else self._root_id,
        }
        with self._lock:
            self._records.append(record)
        self._worker.submit(self._send_logs)

    def _send_logs(self) -> None:
        """Send every record waiting, so records queued behind a slow request go as one."""
        with self._lock:
            records, self._records = self._records, []
        if not records:
            return
        scope = {"scope": self._scope, "logRecords": records}
        self._send("logs", {"resourceLogs": [{"resource": self._resource, "scopeLogs": [scope]}]})

    def _send(self, signal: str, payload: dict[str, Any]) -> None:
        url = f"{self._base}/v1/{signal}"
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        try:
            attempts, delivered, status = post_with_retries(
                url, body, self._headers, post=self._post, sleep=self._sleep
            )
        except Exception as exc:
            self._error = f"{signal} not sent: {type(exc).__name__}"
            return
        if not delivered:
            answer = f"HTTP {status}" if status is not None else "no answer"
            self._error = f"{signal} not sent after {attempts} attempt(s): {answer}"
