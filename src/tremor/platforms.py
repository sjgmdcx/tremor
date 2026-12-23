"""Platform sinks: incident.io, PagerDuty and Komodor.

Each one is off unless asked for on the command line, takes its credential from an
environment variable only, and sends the same sanitised fields as the webhook sink
(``tremor.sink.event_fields``) plus the blast-radius namespace. The kubeconfig
context, probe URLs, probe detail, abort and halt notes and error text never leave
the machine. The deduplication key is a hash, so the context name is not sent.

A run "needs attention" when it was refuted, aborted, or its restore failed.

- incident.io (HTTP alert source): ``firing`` for a run that needs attention,
  ``resolved`` with the same key when the experiment next holds, nothing otherwise.
  Whether an alert pages anyone is set by the alert routes in incident.io.
- PagerDuty: a change event for every run, which never pages. An alert is triggered
  only with ``--pagerduty-trigger`` and only for a run that needs attention.
  Planned experiments must not page anyone by default.
- Komodor: a custom event for every run, scoped to the blast-radius namespace.

Dry runs are never sent.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tremor import sink
from tremor.kube import IN_CLUSTER
from tremor.sink import PostFn, SinkError, event_fields, post_with_retries, validate_sink_url
from tremor.symptoms import Symptom

if TYPE_CHECKING:
    from tremor.runner import RunResult

INCIDENT_IO_TOKEN_ENV = "TREMOR_INCIDENT_IO_TOKEN"  # noqa: S105 (env var name)
PAGERDUTY_ROUTING_KEY_ENV = "TREMOR_PAGERDUTY_ROUTING_KEY"
KOMODOR_API_KEY_ENV = "TREMOR_KOMODOR_API_KEY"

PAGERDUTY_CHANGE_URL = "https://events.pagerduty.com/v2/change/enqueue"
PAGERDUTY_ALERT_URL = "https://events.pagerduty.com/v2/enqueue"
PAGERDUTY_SUMMARY_MAX = 1024
KOMODOR_EVENT_TYPE = "tremor-chaos-experiment"  # Komodor limits eventType to 60 chars

Platform = Literal["incident_io", "pagerduty", "komodor"]
Kind = Literal["alert", "change_event", "custom_event"]


class PlatformDelivery(BaseModel):
    """Outcome of one platform send, recorded on the run. Holds no URL or credential."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    platform: Platform
    kind: Kind
    action: str
    attempts: int
    delivered: bool
    http_status: int | None = None


@dataclass(frozen=True)
class PlatformRequest:
    platform: Platform
    kind: Kind
    action: str
    url: str
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


def validate_platform_url(url: str) -> None:
    """Like the webhook sink check, and also refuse a token in the query string."""
    validate_sink_url(url)
    for key, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if key.lower() in {"token", "api_key", "apikey", "key", "routing_key"}:
            raise SinkError("put the credential in its environment variable, not the URL")


def needs_attention(result: RunResult) -> bool:
    from tremor.runner import RunStatus, Verdict

    return (
        result.verdict is Verdict.REFUTED
        or result.status is RunStatus.ABORTED
        or Symptom.RESTORE_FAILED in result.symptoms
    )


def dedup_key(result: RunResult) -> str:
    """Stable per experiment and cluster, so repeats group and a later hold resolves.

    The cluster is the context name. In a pod that name is the same on every cluster, so
    the cluster's UID is used there, if it could be read.
    """
    cluster = result.context or ""
    if cluster == IN_CLUSTER and result.cluster_uid:
        cluster = result.cluster_uid
    key = "\x1f".join([result.experiment.metadata.name, cluster])
    return "tremor-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _headline(result: RunResult) -> str:
    name = result.experiment.metadata.name
    return f"Tremor experiment {name}: {result.verdict.value} ({result.status.value})"


def _flat(fields: dict[str, Any]) -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, list):
            flat[key] = ",".join(str(v) for v in value)
        elif isinstance(value, bool):
            flat[key] = "true" if value else "false"
        else:
            flat[key] = str(value)
    return flat


def _fields(result: RunResult) -> dict[str, Any]:
    fields = event_fields(result)
    fields["namespace"] = result.experiment.blast_radius.namespace
    return fields


def _json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True).encode("utf-8")


def incident_io_request(
    result: RunResult, url: str, token: str, *, page: bool = False
) -> PlatformRequest | None:
    from tremor.runner import Verdict

    if needs_attention(result):
        status = "firing"
    elif result.verdict is Verdict.HELD:
        status = "resolved"
    else:
        return None
    fields = _flat(_fields(result))
    # A hint for alert routes to match on. Whether the alert pages is set in incident.io.
    fields["paging"] = "true" if page else "false"
    symptoms = fields.get("symptoms") or "none"
    description = (
        f"Verdict **{result.verdict.value}**, status **{result.status.value}**, "
        f"engine {result.engine}, namespace {fields['namespace']}.\n\n"
        f"Symptoms observed: {symptoms}.\n\n"
        "Full evidence is in the run's report.json, kept where the run happened."
    )
    body = {
        "title": _headline(result),
        "status": status,
        "deduplication_key": dedup_key(result),
        "description": description,
        "metadata": fields,
    }
    return PlatformRequest(
        platform="incident_io",
        kind="alert",
        action=status,
        url=url,
        body=_json(body),
        headers={"Authorization": f"Bearer {token}"},
    )


def pagerduty_requests(
    result: RunResult, routing_key: str, *, trigger: bool
) -> list[PlatformRequest]:
    fields = _fields(result)
    summary = _headline(result)[:PAGERDUTY_SUMMARY_MAX]
    change = {
        "routing_key": routing_key,
        "payload": {
            "summary": summary,
            "timestamp": fields["finishedAt"],
            "source": "tremor",
            "custom_details": fields,
        },
    }
    requests = [
        PlatformRequest(
            platform="pagerduty",
            kind="change_event",
            action="change",
            url=PAGERDUTY_CHANGE_URL,
            body=_json(change),
        )
    ]
    if trigger and needs_attention(result):
        severity = "critical" if Symptom.RESTORE_FAILED in result.symptoms else "error"
        alert = {
            "routing_key": routing_key,
            "event_action": "trigger",
            "dedup_key": dedup_key(result),
            "payload": {
                "summary": summary,
                "source": "tremor",
                "severity": severity,
                "timestamp": fields["finishedAt"],
                "component": result.experiment.metadata.name,
                "group": fields["namespace"],
                "class": "chaos-experiment",
                "custom_details": fields,
            },
        }
        requests.append(
            PlatformRequest(
                platform="pagerduty",
                kind="alert",
                action="trigger",
                url=PAGERDUTY_ALERT_URL,
                body=_json(alert),
            )
        )
    return requests


def komodor_request(result: RunResult, url: str, api_key: str) -> PlatformRequest:
    from tremor.runner import RunStatus, Verdict

    if result.status is RunStatus.ABORTED or Symptom.RESTORE_FAILED in result.symptoms:
        severity = "error"
    elif result.verdict is Verdict.REFUTED:
        severity = "warning"
    else:
        severity = "info"
    fields = _fields(result)
    body = {
        "eventType": KOMODOR_EVENT_TYPE,
        "summary": _headline(result),
        "severity": severity,
        "scope": {"namespaces": [fields["namespace"]]},
        "details": _flat(fields),
    }
    return PlatformRequest(
        platform="komodor",
        kind="custom_event",
        action="event",
        url=url,
        body=_json(body),
        headers={"x-api-key": api_key},
    )


def send(
    request: PlatformRequest,
    *,
    post: PostFn | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> PlatformDelivery:
    """POST one platform request with the webhook sink's retry policy. Never raises."""
    headers = {"Content-Type": "application/json", "User-Agent": "tremor", **request.headers}
    attempts, delivered, status = post_with_retries(
        request.url, request.body, headers, post=post or sink._default_post, sleep=sleep
    )
    return PlatformDelivery(
        platform=request.platform,
        kind=request.kind,
        action=request.action,
        attempts=attempts,
        delivered=delivered,
        http_status=status,
    )
