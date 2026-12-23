"""A fake of the two Chaos Studio APIs, on the shapes Microsoft documents.

https://learn.microsoft.com/rest/api/chaosstudio (api-version 2026-11-01): executions of an
experiment (classic), and runs of a workspace scenario.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .fakes import FakeClock

SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"
_GROUP = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/demo-rg/providers/Microsoft.Chaos"
EXPERIMENT_ID = f"{_GROUP}/experiments/demo-shutdown"
SCENARIO_ID = f"{_GROUP}/workspaces/demo-ws/scenarios/zone-down"


@dataclass
class Run:
    """One execution. ``timeline`` gives the status from each time on."""

    name: str
    timeline: list[tuple[float, str]]

    def status(self, now: float) -> str | None:
        reached = [s for at, s in self.timeline if at <= now]
        return reached[-1] if reached else None


@dataclass
class FakeChaosStudio:
    clock: FakeClock
    runs: list[Run] = field(default_factory=list)
    scenario: bool = False
    #: Seconds a cancel takes, and the statuses it passes through.
    cancel_seconds: float = 20
    #: Each request pops one: a (status, body, headers) answer, or an exception to raise.
    trouble: list[Any] = field(default_factory=list)
    cancel_trouble: list[Any] = field(default_factory=list)
    page_size: int = 100
    next_link_host: str = "https://management.azure.com"
    requests: list[tuple[str, str]] = field(default_factory=list)
    headers: list[dict[str, str]] = field(default_factory=list)
    cancelled: list[tuple[float, str]] = field(default_factory=list)

    @property
    def base(self) -> str:
        return SCENARIO_ID if self.scenario else EXPERIMENT_ID

    def _view(self, run: Run) -> dict[str, Any]:
        status = run.status(self.clock.now)
        begun, ended = ("startTime", "endTime") if self.scenario else ("startedAt", "stoppedAt")
        properties: dict[str, Any] = {"status": status, begun: "2026-12-23T12:00:00.1234567Z"}
        if status and status.lower() in {
            "success", "succeeded", "partiallysucceeded", "failed", "cancelled", "canceled",
            "exploded",
        }:  # fmt: skip
            properties[ended] = "2026-12-23T12:05:00.1234567Z"
        return {"name": run.name, "id": f"{self.base}/x/{run.name}", "properties": properties}

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(url)
        assert parts.netloc in {"management.azure.com", "management.example.net"}
        assert parse_qs(parts.query)["api-version"] == ["2026-11-01"]
        self.requests.append((method, parts.path))
        self.headers.append(headers)
        trouble = self.cancel_trouble if method == "POST" else self.trouble
        if trouble:
            answer = trouble.pop(0)
            if isinstance(answer, Exception):
                raise answer
            if answer is not None:
                status, payload, extra = answer
                return status, extra, json.dumps(payload).encode()
        return self._answer(method, parts.path, parse_qs(parts.query))

    def _answer(
        self, method: str, path: str, query: dict[str, list[str]]
    ) -> tuple[int, dict[str, str], bytes]:
        collection = f"{self.base}/{'runs' if self.scenario else 'executions'}"
        seen = [r for r in self.runs if r.status(self.clock.now) is not None]
        if method == "GET" and path == collection:
            start = int(query.get("continuationToken", ["0"])[0])
            page = seen[start : start + self.page_size]
            more = start + self.page_size < len(seen)
            link = (
                f"{self.next_link_host}{collection}?api-version=2026-11-01"
                f"&continuationToken={start + self.page_size}"
            )
            payload = {"value": [self._view(r) for r in page], "nextLink": link if more else None}
            return 200, {}, json.dumps(payload).encode()
        if method == "GET" and path.startswith(collection + "/"):
            for run in seen:
                if path == f"{collection}/{run.name}":
                    # A scenario run that has not ended answers 202, with the same body.
                    code = 202 if self.scenario else 200
                    return code, {}, json.dumps(self._view(run)).encode()
            return 404, {}, b'{"error": {"code": "NotFound", "message": "no such run"}}'
        if method == "POST":
            for run in reversed(seen):
                expected = (
                    f"{collection}/{run.name}/cancel" if self.scenario else f"{self.base}/cancel"
                )
                if path == expected:
                    now = self.clock.now
                    self.cancelled.append((now, run.name))
                    run.timeline = [
                        *[t for t in run.timeline if t[0] <= now],
                        (now, "Canceling" if self.scenario else "Cancelling"),
                        (
                            now + self.cancel_seconds,
                            "Canceled" if self.scenario else "Cancelled",
                        ),
                    ]
                    return 202, {"retry-after": "5"}, b""
        return 404, {}, b'{"error": {"code": "NotFound", "message": "nothing here"}}'
