"""The decoy site's log is kept for ARTEX, because the site is deleted with the decoy range."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tremor.attack_executor import _web_probe_in_pod

LINE = '{"method": "GET", "source": "10.42.0.9", "status": 404, "uri": "/admin"}'
PODS = "/api/v1/namespaces/range/pods"


def _runner(log_status: int) -> Any:
    def send(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        if method == "POST":
            return 201, ""
        if method == "DELETE":
            return 200, ""
        if path == f"{PODS}/decoy-web/log":
            return log_status, f"starting up\n{LINE}\n"
        if path.endswith("/log"):
            return 200, '{"status": 404}\n'
        return 200, json.dumps({"status": {"phase": "Succeeded", "podIP": "10.42.0.8"}})

    return send


def _run(log_status: int, kept: list[tuple[str, list[str]]]) -> None:
    _web_probe_in_pod(
        _runner(log_status),
        "range",
        api_group="example.test",
        image="img",
        step="web-path-guessing",
        pause=lambda _s: None,
        log_sink=lambda kind, lines: kept.append((kind, lines)),
    )


def test_a_web_step_hands_the_sites_request_lines_to_the_log_sink() -> None:
    kept: list[tuple[str, list[str]]] = []
    _run(200, kept)
    assert kept == [("web", [LINE])]


def test_a_site_log_that_cannot_be_read_fails_the_step() -> None:
    with pytest.raises(OSError, match="403"):
        _run(403, [])
