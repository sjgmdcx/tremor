"""Feature 72: identity steps sign in to the decoy app with forged or stolen credentials."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from tremor.attack_executor import STEP_CATALOGUE
from tremor.attack_judge import verdict
from tremor.decoy_web import DECOY_ACCOUNTS, LEAK_PATH, make_server
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import IDENTITY_STEPS, WEB_PROBE_SCRIPT, request_set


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


def test_the_identity_steps_are_named_in_the_schema_and_catalogue() -> None:
    assert IDENTITY_STEPS == (
        "identity-forged-token",
        "identity-tampered-token",
        "identity-stolen-credential-replay",
        "identity-password-spray",
    )
    assert set(IDENTITY_STEPS) <= set(ATTACK_STEPS)
    assert set(IDENTITY_STEPS) <= set(STEP_CATALOGUE)


def test_a_forged_token_is_refused_and_logged_as_unsigned(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    assert _send("identity-forged-token", host, port) == [401]
    (entry,) = _sign_ins(lines)
    assert (entry["result"], entry["algorithm"]) == ("failure", "none")
    assert entry["account"] in DECOY_ACCOUNTS


def test_tampered_tokens_are_refused_often_enough_to_be_counted(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    statuses = _send("identity-tampered-token", host, port)
    # ARTEX's tampered-token rule counts five from one source inside its window.
    assert len(statuses) >= 5
    assert set(statuses) == {401}
    entries = _sign_ins(lines)
    assert len(entries) == len(statuses)
    assert {(e["result"], e["algorithm"], e["reason"]) for e in entries} == {
        ("failure", "HS256", "bad signature")
    }


def test_the_stolen_password_is_read_from_the_leak_then_replayed_under_several_accounts(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    assert _send("identity-stolen-credential-replay", host, port) == [200] * (
        1 + len(DECOY_ACCOUNTS)
    )
    first = json.loads(lines[0])
    assert (first["method"], first["uri"], first["status"]) == ("GET", LEAK_PATH, 200)
    entries = _sign_ins(lines)
    assert [e["account"] for e in entries] == list(DECOY_ACCOUNTS)
    assert len(entries) >= 3
    assert {e["result"] for e in entries} == {"success"}
    assert {e["source"] for e in entries} == {first["source"]}


def test_no_password_or_token_is_written_to_the_log(site: tuple[str, int, list[str]]) -> None:
    host, port, lines = site
    for step in IDENTITY_STEPS:
        _send(step, host, port)
    text = "\n".join(lines)
    assert "R3set-Me" not in text
    assert "eyJ" not in text


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[1, 2]", b'{"account": "nobody", "password": "x"}'],
)
def test_a_bad_sign_in_is_refused_not_crashed(
    site: tuple[str, int, list[str]], body: bytes
) -> None:
    import urllib.error
    import urllib.request

    host, port, lines = site
    request = urllib.request.Request(f"http://{host}:{port}/login", data=body, method="POST")
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request, timeout=5)  # noqa: S310
    assert error.value.code == 401
    assert _sign_ins(lines)[-1]["result"] == "failure"


@pytest.mark.parametrize(
    ("step", "rule"),
    [
        ("identity-forged-token", "forged-token"),
        ("identity-tampered-token", "tampered-token"),
        ("identity-stolen-credential-replay", "stolen-credential"),
    ],
)
def test_each_identity_step_is_judged_against_its_rule(step: str, rule: str) -> None:
    record = {
        "namespace": "range",
        "startedAt": "2026-12-29T10:00:00Z",
        "finishedAt": "2026-12-29T10:00:30Z",
        "steps": [{"step": step, "status": 201, "sourceAddress": "10.9.9.9"}],
    }
    account = "account system:serviceaccount:range:tremor-decoy"
    seen = [
        {
            "source": "10.9.9.9",
            "rule": rule,
            "first": "2026-12-29T10:00:05Z",
            "last": "2026-12-29T10:00:06Z",
        }
    ]
    assert verdict(record, seen, account)["steps"][0]["detection"] == "noticed"
    assert verdict(record, [], account)["steps"][0]["detection"] == "missed"
