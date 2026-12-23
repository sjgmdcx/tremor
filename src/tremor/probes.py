"""Steady-state probes: HTTP checks, Prometheus queries and Kubernetes API reads.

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
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol

from pydantic import BaseModel

from tremor.schema import HttpProbe, KubernetesProbe, Probe, PrometheusProbe, PrometheusRange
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
    def evaluate(self, probe: Probe) -> ProbeOutcome: ...


class KubernetesChecks(Protocol):
    def evaluate(self, probe: KubernetesProbe) -> ProbeOutcome: ...


def judge(
    value: float, comparator: str, threshold: float, breach: Symptom, note: str = ""
) -> ProbeOutcome:
    """Compare a measured value. The console reads the value back from this wording."""
    passed = _COMPARATORS[comparator](value, threshold)
    rel = comparator if passed else f"not {comparator}"
    return ProbeOutcome(
        ok=passed,
        detail=f"value {value:g} {rel} {threshold:g}" + (f" ({note})" if note else ""),
        symptom=None if passed else breach,
    )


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
    """Evaluates probes. ``kubernetes`` reads the cluster for kubernetes probes."""

    def __init__(
        self,
        fetch: Fetch | None = None,
        *,
        kubernetes: KubernetesChecks | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._now = now
        self._fetch = fetch or urllib_fetch
        self._kubernetes = kubernetes

    def evaluate(self, probe: Probe) -> ProbeOutcome:
        if isinstance(probe, HttpProbe):
            return self._http(probe)
        if isinstance(probe, KubernetesProbe):
            if self._kubernetes is None:
                return ProbeOutcome(
                    ok=False,
                    detail="this run has no cluster to read",
                    symptom=Symptom.PROBE_CONNECTION_ERROR,
                )
            return self._kubernetes.evaluate(probe)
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
        params: dict[str, str | int] = {"query": probe.query}
        path = "/api/v1/query"
        if probe.range is not None:
            path = "/api/v1/query_range"
            end = int(self._now())
            params["start"] = end - probe.range.window_seconds
            params["end"] = end
            params["step"] = probe.range.step_seconds
        url = f"{probe.url.rstrip('/')}{path}?{urllib.parse.urlencode(params)}"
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
        if probe.range is not None:
            return _judge_range(payload, probe, probe.range)
        value = _extract_value(payload)
        if isinstance(value, ProbeOutcome):
            return value
        if math.isnan(value):
            return ProbeOutcome(
                ok=False, detail="query returned NaN", symptom=Symptom.PROBE_INVALID_RESULT
            )
        return judge(value, probe.comparator, probe.threshold, Symptom.PROMETHEUS_THRESHOLD)


def _invalid(detail: str) -> ProbeOutcome:
    return ProbeOutcome(ok=False, detail=detail, symptom=Symptom.PROBE_INVALID_RESULT)


def _judge_range(payload: Any, probe: PrometheusProbe, window: PrometheusRange) -> ProbeOutcome:
    """Reduce the samples to one value and compare it.

    A gap fails the check: a scrape that stopped during the fault must not read as healthy.
    """
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return _query_error(payload)
    data = payload.get("data") or {}
    kind, result = data.get("resultType"), data.get("result")
    if kind != "matrix":
        return _invalid(f"unexpected result type {kind!r} from a range query")
    if not result:
        return _invalid("query returned no data")
    try:
        if len(result) > 1:
            return _invalid(f"query returned {len(result)} series; expected 1")
        values = [float(sample[1]) for sample in result[0]["values"]]
    except (TypeError, KeyError, IndexError, ValueError):
        return _invalid("cannot read values from Prometheus result")
    if any(math.isnan(v) for v in values):
        return _invalid("query returned NaN for part of the window")
    if len(values) < window.samples:
        return _invalid(
            f"query returned {len(values)} of {window.samples} samples over "
            f"{window.window_seconds}s; a gap counts as a failure"
        )
    if window.reduce == "average":
        value = math.fsum(values) / len(values)
    elif probe.comparator in {"<", "<="}:
        value = max(values)
    elif probe.comparator in {">", ">="}:
        value = min(values)
    else:
        value = max(values, key=lambda v: abs(v - probe.threshold))
    return judge(
        value,
        probe.comparator,
        probe.threshold,
        Symptom.PROMETHEUS_THRESHOLD,
        f"{window.reduce} of {len(values)} samples over {window.window_seconds}s",
    )


def _query_error(payload: Any) -> ProbeOutcome:
    err = payload.get("error", "unknown") if isinstance(payload, dict) else "unknown"
    return _invalid(f"Prometheus query error: {err}")


def _extract_value(payload: Any) -> float | ProbeOutcome:
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return _query_error(payload)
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
        detail=f"unsupported result type {kind!r}; use an instant query, or add range",
        symptom=Symptom.PROBE_INVALID_RESULT,
    )
