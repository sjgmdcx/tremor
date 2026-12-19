"""Steady-state probes: HTTP checks and Prometheus instant queries.

A probe never raises for an unhealthy target. Timeouts, refused connections,
bad status codes and unusable query results all come back as a failed
:class:`ProbeOutcome` with a reason, because a failing probe is data the
runner acts on, not a crash.
"""

from __future__ import annotations

import json
import math
import operator
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol

from pydantic import BaseModel

from tremor.schema import HttpProbe, PrometheusProbe
from tremor.symptoms import Symptom

#: ``fetch(method, url, timeout_seconds) -> (status, body)``.
Fetch = Callable[[str, str, float], tuple[int, bytes]]

_COMPARATORS: dict[str, Callable[[float, float], bool]] = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "==": operator.eq,
}

#: Cap on bytes read from a probe response.
_MAX_BODY = 1_000_000


class ProbeTimeoutError(Exception):
    """The probe target did not answer in time."""


class ProbeOutcome(BaseModel):
    ok: bool
    detail: str
    symptom: Symptom | None = None


class ProbeEvaluator(Protocol):
    def evaluate(self, probe: HttpProbe | PrometheusProbe) -> ProbeOutcome: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return redirects as plain responses.

    Following one would let a listed host send the probe to a host that is not in
    ``allowedHosts``. The 3xx status then fails the probe like any unexpected status.
    """

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_fetch(method: str, url: str, timeout: float) -> tuple[int, bytes]:
    """Standard-library HTTP fetch. Non-2xx statuses are returned, not raised."""
    scheme = urllib.parse.urlsplit(url).scheme
    if scheme not in {"http", "https"}:
        raise ValueError(f"unsupported URL scheme {scheme!r}; use http or https")
    req = urllib.request.Request(url, method=method)  # noqa: S310 (scheme checked above)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read(_MAX_BODY)
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read(_MAX_BODY) if exc.fp else b""
    except TimeoutError as exc:
        raise ProbeTimeoutError(f"timed out after {timeout:g}s") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise ProbeTimeoutError(f"timed out after {timeout:g}s") from exc
        raise


class Prober:
    def __init__(self, fetch: Fetch | None = None) -> None:
        self._fetch = fetch or urllib_fetch

    def evaluate(self, probe: HttpProbe | PrometheusProbe) -> ProbeOutcome:
        if isinstance(probe, HttpProbe):
            return self._http(probe)
        return self._prometheus(probe)

    def _get(self, method: str, url: str, timeout: float) -> tuple[int, bytes] | ProbeOutcome:
        try:
            return self._fetch(method, url, timeout)
        except ProbeTimeoutError as exc:
            return ProbeOutcome(ok=False, detail=str(exc), symptom=Symptom.PROBE_TIMEOUT)
        except (OSError, ValueError) as exc:
            return ProbeOutcome(
                ok=False,
                detail=f"request failed: {exc}",
                symptom=Symptom.PROBE_CONNECTION_ERROR,
            )

    def _http(self, probe: HttpProbe) -> ProbeOutcome:
        got = self._get(probe.method, probe.url, probe.timeout_seconds)
        if isinstance(got, ProbeOutcome):
            return got
        status, _ = got
        if status == probe.expect_status:
            return ProbeOutcome(ok=True, detail=f"HTTP {status}")
        return ProbeOutcome(
            ok=False,
            detail=f"HTTP {status}, expected {probe.expect_status}",
            symptom=Symptom.PROBE_HTTP_STATUS,
        )

    def _prometheus(self, probe: PrometheusProbe) -> ProbeOutcome:
        url = (
            probe.url.rstrip("/")
            + "/api/v1/query?"
            + urllib.parse.urlencode({"query": probe.query})
        )
        got = self._get("GET", url, probe.timeout_seconds)
        if isinstance(got, ProbeOutcome):
            return got
        status, body = got
        if status != 200:
            return ProbeOutcome(
                ok=False,
                detail=f"Prometheus returned HTTP {status}",
                symptom=Symptom.PROBE_HTTP_STATUS,
            )
        try:
            payload = json.loads(body)
        except ValueError:
            return ProbeOutcome(
                ok=False,
                detail="Prometheus response is not JSON",
                symptom=Symptom.PROBE_INVALID_RESULT,
            )
        value = _extract_value(payload)
        if isinstance(value, ProbeOutcome):
            return value
        if math.isnan(value):
            return ProbeOutcome(
                ok=False, detail="query returned NaN", symptom=Symptom.PROBE_INVALID_RESULT
            )
        passed = _COMPARATORS[probe.comparator](value, probe.threshold)
        rel = probe.comparator if passed else f"not {probe.comparator}"
        return ProbeOutcome(
            ok=passed,
            detail=f"value {value:g} {rel} {probe.threshold:g}",
            symptom=None if passed else Symptom.PROMETHEUS_THRESHOLD,
        )


def _extract_value(payload: Any) -> float | ProbeOutcome:
    if not isinstance(payload, dict) or payload.get("status") != "success":
        err = payload.get("error", "unknown") if isinstance(payload, dict) else "unknown"
        return ProbeOutcome(
            ok=False, detail=f"Prometheus query error: {err}", symptom=Symptom.PROBE_INVALID_RESULT
        )
    data = payload.get("data") or {}
    kind: Any = data.get("resultType")
    result: Any = data.get("result")
    try:
        if kind == "scalar":
            return float(result[1])
        if kind == "vector":
            if not result:
                return ProbeOutcome(
                    ok=False, detail="query returned no data", symptom=Symptom.PROBE_INVALID_RESULT
                )
            if len(result) > 1:
                return ProbeOutcome(
                    ok=False,
                    detail=f"query returned {len(result)} series; expected 1",
                    symptom=Symptom.PROBE_INVALID_RESULT,
                )
            return float(result[0]["value"][1])
    except (TypeError, KeyError, IndexError, ValueError):
        return ProbeOutcome(
            ok=False,
            detail="cannot read value from Prometheus result",
            symptom=Symptom.PROBE_INVALID_RESULT,
        )
    return ProbeOutcome(
        ok=False,
        detail=f"unsupported result type {kind!r}; use an instant query",
        symptom=Symptom.PROBE_INVALID_RESULT,
    )
