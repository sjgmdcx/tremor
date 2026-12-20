"""Webhook sink: send one sanitised, signed event when a run finishes.

The event carries the run's outcome and the symptoms it observed. It never
carries the kubeconfig context, probe URLs, probe detail, abort or halt notes, or
error text. Those stay in the report on disk.

Delivery is signed with HMAC-SHA256 using a secret from ``TREMOR_SINK_SECRET``.
Retries cover connection errors, 429 and 5xx responses, up to three attempts in
total. Other 4xx responses are not retried. Redirects are not followed. The
outcome is recorded on the run record as ``sink``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

if TYPE_CHECKING:
    from tremor.runner import RunResult

SINK_SECRET_ENV = "TREMOR_SINK_SECRET"  # noqa: S105 (env var name, not a secret)
SINK_SIGNATURE_HEADER = "X-Tremor-Signature"
EVENT_TYPE = "dev.tremor.run.finished"
FORMATS = ("json", "cloudevents")
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 2.0)
TIMEOUT_SECONDS = 5.0

PostFn = Callable[[str, bytes, dict[str, str], float], int]


class SinkError(ValueError):
    """The sink URL or settings are not acceptable."""


class SinkDelivery(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    format: Literal["json", "cloudevents"]
    attempts: int
    delivered: bool
    http_status: int | None = None


def validate_sink_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise SinkError("sink URL must use https")
    if not parts.hostname:
        raise SinkError("sink URL needs a host")
    if parts.username is not None or parts.password is not None:
        raise SinkError("sink URL must not contain credentials")


def build_event(result: RunResult, fmt: str = "json") -> bytes:
    """Return the sanitised event as bytes, in the requested format."""
    if fmt not in FORMATS:
        raise SinkError(f"unknown sink format: {fmt}")
    event = event_fields(result)
    if fmt == "cloudevents":
        envelope = {
            "specversion": "1.0",
            "id": str(uuid.uuid4()),
            "source": "tremor",
            "subject": result.experiment.metadata.name,
            "type": EVENT_TYPE,
            "time": _iso(result.finished_at),
            "datacontenttype": "application/json",
            "data": event,
        }
        return json.dumps(envelope, sort_keys=True).encode("utf-8")
    return json.dumps(event, sort_keys=True).encode("utf-8")


def event_fields(result: RunResult) -> dict[str, Any]:
    """The sanitised fields every sink may send. Only public fields of the run record."""
    return {
        "schemaVersion": result.schema_version,
        "experiment": result.experiment.metadata.name,
        "engine": result.engine,
        "expect": result.expect,
        "status": result.status.value,
        "verdict": result.verdict.value,
        "symptoms": [s.value for s in result.symptoms],
        "dryRun": result.dry_run,
        "startedAt": _iso(result.started_at),
        "finishedAt": _iso(result.finished_at),
        "fileHash": result.file_hash,
        "approvedBy": result.approved_by,
    }


def _iso(value: datetime) -> str:
    return value.isoformat()


def sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _default_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
    request = urllib.request.Request(  # noqa: S310 (https checked by validate_sink_url)
        url, data=body, headers=headers, method="POST"
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        # The URL is checked to be https by validate_sink_url before this is called.
        with opener.open(request, timeout=timeout) as response:
            status: int = response.status
            return status
    except urllib.error.HTTPError as exc:
        return exc.code


def deliver(
    url: str,
    body: bytes,
    secret: str,
    fmt: str = "json",
    *,
    post: PostFn | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> SinkDelivery:
    """POST the event with retries. Never raises for delivery failures."""
    validate_sink_url(url)
    send = post or _default_post
    content_type = "application/cloudevents+json" if fmt == "cloudevents" else "application/json"
    headers = {
        "Content-Type": content_type,
        SINK_SIGNATURE_HEADER: sign(body, secret),
        "User-Agent": "tremor",
    }
    attempts, delivered, status = post_with_retries(url, body, headers, post=send, sleep=sleep)
    return SinkDelivery(format=fmt, attempts=attempts, delivered=delivered, http_status=status)


def post_with_retries(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    post: PostFn,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[int, bool, int | None]:
    """POST with the sink retry policy. Returns attempts, delivered and the last status."""
    attempts = 0
    status: int | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        attempts = attempt
        try:
            status = post(url, body, headers, TIMEOUT_SECONDS)
        except OSError:
            status = None
            retryable = True
        else:
            if 200 <= status < 300:
                return attempts, True, status
            retryable = status == 429 or status >= 500
        if not retryable or attempt == MAX_ATTEMPTS:
            break
        sleep(BACKOFF_SECONDS[attempt - 1])
    return attempts, False, status
