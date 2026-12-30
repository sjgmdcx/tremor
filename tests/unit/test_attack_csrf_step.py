"""Feature 76: a forged-request replay against the decoy's double-submit CSRF form.

ARTEXXETRA has no rule for this yet (raw item, issue #189, ``tremor-backlog-key:
ec849a356666``), so the step is built and judged honestly as "not watched" until one exists.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from tremor.attack_executor import STEP_CATALOGUE
from tremor.attack_judge import RULE_FOR_STEP, verdict
from tremor.decoy_web import CSRF_COOKIE, TRANSFER_FORM_PATH, TRANSFER_PATH, make_server
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import WEB_PROBE_SCRIPT, WEB_STEPS, request_set

STEP = "web-csrf-cookie-swap"


@pytest.fixture
def site() -> Iterator[tuple[str, int, list[str]]]:
    lines: list[str] = []
    server = make_server("127.0.0.1", 0, lines.append)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", server.server_port, lines
    finally:
        server.shutdown()
        server.server_close()


def _send(step: str, host: str, port: int) -> list[int]:
    payload = json.dumps([list(r) for r in request_set(step)])
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", WEB_PROBE_SCRIPT, payload, host, str(port)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return [json.loads(line)["status"] for line in out.stdout.splitlines() if line.strip()]


def _csrf_checks(lines: list[str]) -> list[dict[str, Any]]:
    records = [json.loads(line) for line in lines]
    return [r for r in records if r.get("action") == "csrf-check"]


def test_the_step_is_named_in_the_schema_and_catalogue() -> None:
    assert STEP in WEB_STEPS
    assert STEP in ATTACK_STEPS
    assert STEP in STEP_CATALOGUE


def test_artex_has_no_rule_for_it_yet() -> None:
    # Keeps the judge honest: this fails the day ARTEX gets a rule and nobody updates it.
    assert STEP not in RULE_FOR_STEP


def test_the_form_issues_a_double_submit_cookie_matching_its_hidden_field(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, _lines = site
    with urllib.request.urlopen(f"http://{host}:{port}{TRANSFER_FORM_PATH}") as resp:  # noqa: S310
        body = resp.read().decode()
        cookie_header = resp.headers.get("Set-Cookie", "")
    match = re.search(rf"{CSRF_COOKIE}=([^;]+)", cookie_header)
    assert match is not None
    token = match.group(1)
    assert f'value="{token}"' in body


def test_a_matching_cookie_and_token_is_accepted(site: tuple[str, int, list[str]]) -> None:
    host, port, lines = site
    req = urllib.request.Request(  # noqa: S310
        f"http://{host}:{port}{TRANSFER_PATH}",
        data=json.dumps({"csrf_token": "same-value"}).encode(),
        headers={"Content-Type": "application/json", "Cookie": f"{CSRF_COOKIE}=same-value"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310
        assert resp.status == 200
    (entry,) = _csrf_checks(lines)
    assert (entry["result"], entry["reason"]) == ("accepted", "")


def test_a_swapped_cookie_is_refused_and_logged_as_mismatched(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    req = urllib.request.Request(  # noqa: S310
        f"http://{host}:{port}{TRANSFER_PATH}",
        data=json.dumps({"csrf_token": "token-a"}).encode(),
        headers={"Content-Type": "application/json", "Cookie": f"{CSRF_COOKIE}=token-b"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req)  # noqa: S310
        pytest.fail("a mismatched cookie and token must be refused")
    except urllib.error.HTTPError as exc:
        assert exc.code == 403
    (entry,) = _csrf_checks(lines)
    assert (entry["result"], entry["reason"]) == ("refused", "cookie does not match token")


def test_the_fixed_request_set_replays_a_captured_pair_with_the_cookie_swapped() -> None:
    requests = request_set(STEP)
    assert len(requests) == 2
    first, second = requests
    first_body = json.loads(first.body or "{}")
    second_body = json.loads(second.body or "{}")
    # The same body token is replayed, but the cookie sent with it is swapped for another.
    assert first_body["csrf_token"] == second_body["csrf_token"]
    assert (first.headers or {}).get("Cookie") != (second.headers or {}).get("Cookie")


def test_the_probe_sends_a_legitimate_pair_then_the_swapped_replay(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    assert _send(STEP, host, port) == [200, 403]
    entries = _csrf_checks(lines)
    assert [e["result"] for e in entries] == ["accepted", "refused"]


def test_the_judge_reports_not_watched_until_artex_has_a_csrf_rule() -> None:
    record = {
        "namespace": "range",
        "startedAt": "2026-12-30T10:00:00Z",
        "finishedAt": "2026-12-30T10:00:30Z",
        "steps": [{"step": STEP, "status": 403, "sourceAddress": "10.9.9.9"}],
    }
    judged = verdict(record, [], "account system:serviceaccount:range:tremor-decoy")
    assert judged["steps"][0]["detection"] == "not watched"
    assert judged["verdict"] == "upheld"
