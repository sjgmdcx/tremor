"""Feature 77: a short fixed list of common passwords tried across many decoy accounts.

Few passwords, many accounts: the opposite shape from feature 72's
``identity-stolen-credential-replay`` (one leaked password, a few named accounts), so the
two steps are clearly different and ARTEX's ``password-spray`` rule (many distinct accounts
failed from one source) has something to notice that its ``stolen-credential`` rule would
not. Covers the sign-in guessing named in raw issues #181 and #200.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from tremor.attack_executor import STEP_CATALOGUE
from tremor.attack_judge import RULE_FOR_STEP, verdict
from tremor.decoy_web import DECOY_ACCOUNTS, SPRAY_ACCOUNTS, SPRAY_PASSWORDS, make_server
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import IDENTITY_STEPS, WEB_PROBE_SCRIPT, request_set

STEP = "identity-password-spray"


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
    """Run the attacker pod's script for one step and return the statuses it saw."""
    payload = json.dumps([list(r) for r in request_set(step)])
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", WEB_PROBE_SCRIPT, payload, host, str(port)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return [json.loads(line)["status"] for line in out.stdout.splitlines() if line.strip()]


def _sign_ins(lines: list[str]) -> list[dict[str, Any]]:
    records = [json.loads(line) for line in lines]
    return [r for r in records if r.get("action") == "sign-in"]


def test_the_step_is_named_in_the_schema_and_catalogue() -> None:
    assert STEP in IDENTITY_STEPS
    assert STEP in ATTACK_STEPS
    assert STEP in STEP_CATALOGUE


def test_the_spray_accounts_are_fixed_many_and_distinct_from_the_named_leak_accounts() -> None:
    # ARTEX's password-spray rule needs 8 or more distinct accounts failing from one
    # source inside its window; a few more than that leaves margin.
    assert len(SPRAY_ACCOUNTS) >= 10
    assert len(set(SPRAY_ACCOUNTS)) == len(SPRAY_ACCOUNTS)
    assert not set(SPRAY_ACCOUNTS) & set(DECOY_ACCOUNTS)


def test_the_password_list_is_short_and_none_is_the_leaked_password() -> None:
    from tremor.decoy_web import DECOY_PASSWORD

    assert 2 <= len(SPRAY_PASSWORDS) <= 6
    assert len(set(SPRAY_PASSWORDS)) == len(SPRAY_PASSWORDS)
    assert DECOY_PASSWORD not in SPRAY_PASSWORDS


def test_every_account_is_tried_with_every_password_and_all_are_refused(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    statuses = _send(STEP, host, port)
    assert len(statuses) == len(SPRAY_ACCOUNTS) * len(SPRAY_PASSWORDS)
    assert set(statuses) == {401}
    entries = _sign_ins(lines)
    assert len(entries) == len(statuses)
    assert {e["result"] for e in entries} == {"failure"}
    assert {e["account"] for e in entries} == set(SPRAY_ACCOUNTS)
    assert {e["source"] for e in entries} == {entries[0]["source"]}


def test_one_password_is_tried_across_every_account_before_the_next(
    site: tuple[str, int, list[str]],
) -> None:
    # A spray goes wide before it goes deep: each password cycles through every account
    # in turn, rather than lingering on one account.
    host, port, lines = site
    _send(STEP, host, port)
    entries = _sign_ins(lines)
    seen = [e["account"] for e in entries]
    assert seen[: len(SPRAY_ACCOUNTS)] == list(SPRAY_ACCOUNTS)


def test_no_password_is_written_to_the_log(site: tuple[str, int, list[str]]) -> None:
    host, port, lines = site
    _send(STEP, host, port)
    text = "\n".join(lines)
    for password in SPRAY_PASSWORDS:
        assert password not in text


def test_the_step_is_judged_against_the_password_spray_rule() -> None:
    assert RULE_FOR_STEP[STEP] == "password-spray"
    record = {
        "namespace": "range",
        "startedAt": "2026-12-30T10:00:00Z",
        "finishedAt": "2026-12-30T10:00:30Z",
        "steps": [{"step": STEP, "status": 401, "sourceAddress": "10.9.9.9"}],
    }
    account = "account system:serviceaccount:range:tremor-decoy"
    noticed = [
        {
            "source": "10.9.9.9",
            "rule": "password-spray",
            "first": "2026-12-30T10:00:05Z",
            "last": "2026-12-30T10:00:06Z",
        }
    ]
    assert verdict(record, noticed, account)["steps"][0]["detection"] == "noticed"
    assert verdict(record, [], account)["steps"][0]["detection"] == "missed"
