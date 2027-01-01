"""Feature 82: send a fixed list of common parameter names against the decoy's sign-in
endpoint, each as an extra body field on an otherwise normal request, and see which ones
change the response. One of them, ``debug``, is a real hidden field the endpoint answers;
the rest are ignored exactly like the existing accounts API ignores anything it does not
expect (raw item, issue #214, ``ARTEX 3f7d49bbf5a6``).

ARTEXXETRA's only body-shaped rule, ``body-probing`` (``defensive/internal/detect/
bodies.go``), counts only refused (400/422) POSTs; a clean parameter-mining pass that never
gets refused is not watched, so the judge reports it honestly rather than guessing at a
match.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest

from tremor.attack_executor import STEP_CATALOGUE
from tremor.attack_judge import RULE_FOR_STEP, verdict
from tremor.decoy_web import (
    DEBUG_PARAM,
    DECOY_ACCOUNTS,
    DECOY_PASSWORD,
    debug_diagnostics,
    make_server,
)
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import WEB_PROBE_SCRIPT, WEB_STEPS, request_set

STEP = "web-hidden-parameter-discovery"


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


def test_the_step_is_named_in_the_schema_and_catalogue() -> None:
    assert STEP in WEB_STEPS
    assert STEP in ATTACK_STEPS
    assert STEP in STEP_CATALOGUE


def test_the_fixed_request_set_is_one_clean_signin_then_one_per_candidate_name() -> None:
    requests = request_set(STEP)
    clean, probes = requests[0], requests[1:]
    assert clean.method == "POST"
    assert json.loads(clean.body or "{}").keys() == {"account", "password"}
    assert len(probes) >= 4
    names = [set(json.loads(r.body or "{}").keys()) - {"account", "password"} for r in probes]
    # One extra field per request, no two requests trying the same name, and nothing
    # reaches outside the decoy's own sign-in path.
    assert all(len(extra) == 1 for extra in names)
    assert len({next(iter(extra)) for extra in names}) == len(names)
    assert {DEBUG_PARAM} in names
    assert all(r.path == "/login" for r in requests)


def test_artex_has_no_rule_for_a_clean_parameter_mining_pass() -> None:
    # body-probing only counts refused (400/422) bodies; every one of these sign-ins
    # succeeds, so nothing in RULE_FOR_STEP maps to it.
    assert STEP not in RULE_FOR_STEP


def test_the_hidden_debug_field_is_not_the_account_or_password_field() -> None:
    assert DEBUG_PARAM not in ("account", "password")


def test_a_clean_signin_gets_no_diagnostics() -> None:
    assert debug_diagnostics({"account": DECOY_ACCOUNTS[0], "password": DECOY_PASSWORD}) is None


def test_an_unrelated_guessed_field_gets_no_diagnostics() -> None:
    payload = {"account": DECOY_ACCOUNTS[0], "password": DECOY_PASSWORD, "admin": "1"}
    assert debug_diagnostics(payload) is None


def test_the_hidden_debug_field_turns_on_diagnostics() -> None:
    payload = {"account": DECOY_ACCOUNTS[0], "password": DECOY_PASSWORD, DEBUG_PARAM: "true"}
    diagnostics = debug_diagnostics(payload)
    assert diagnostics is not None
    assert "build" in diagnostics


def test_a_non_dict_body_gets_no_diagnostics() -> None:
    assert debug_diagnostics(["not", "a", "dict"]) is None
    assert debug_diagnostics(None) is None


def test_only_the_debug_probe_changes_the_response_over_http(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, _lines = site

    def signin(**extra: str) -> tuple[int, bytes]:
        body = json.dumps({"account": DECOY_ACCOUNTS[0], "password": DECOY_PASSWORD, **extra})
        req = urllib.request.Request(
            f"http://{host}:{port}/login",
            data=body.encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, resp.read()

    clean_status, clean_body = signin()
    admin_status, admin_body = signin(admin="1")
    debug_status, debug_body = signin(**{DEBUG_PARAM: "true"})
    assert clean_status == admin_status == debug_status == 200
    assert clean_body == admin_body
    assert clean_body != debug_body
    assert DEBUG_PARAM.encode() in debug_body


def test_the_probe_signs_in_clean_then_tries_every_candidate_name(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, _lines = site
    statuses = _send(STEP, host, port)
    # Every one of these is a valid account and password, whatever the extra field is.
    assert statuses == [200] * len(request_set(STEP))


def test_the_judge_reports_not_watched() -> None:
    record = {
        "namespace": "range",
        "startedAt": "2026-12-31T10:00:00Z",
        "finishedAt": "2026-12-31T10:00:30Z",
        "steps": [{"step": STEP, "status": 200, "sourceAddress": "10.9.9.9"}],
    }
    judged = verdict(record, [], "account system:serviceaccount:range:tremor-decoy")
    assert judged["steps"][0]["detection"] == "not watched"
    assert judged["verdict"] == "upheld"
