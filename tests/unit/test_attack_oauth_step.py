"""Feature 81: OAuth redirect scheme, loopback and consent-cache checks against the decoy's
authorize endpoint.

Raw item from the attack backlog (tremor issue #212, ``tremor-backlog-key: 0c40ded35b7a45cf``):
ARTEX's own attack tool gained OAuth redirect-scheme, loopback and consent-cache checks
(commit ed0dc9918bb9 in its agent/probe_oidc.go and related files). ARTEXXETRA has no detection
rule for any of this (checked its ``detect``, ``entralog``, ``weblog`` and ``applog`` packages:
the only consent rule it has, ``entra-app-consent``, reads Microsoft Entra ID sign-in logs, not
a generic OAuth/OIDC authorize endpoint), so the step is built and judged honestly as
"not watched" until one exists.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import pytest

from tremor.attack_executor import STEP_CATALOGUE
from tremor.attack_judge import EXPECTED_RULE, RULE_FOR_STEP, verdict
from tremor.decoy_web import (
    OAUTH_AUTHORIZE_PATH,
    OAUTH_CLIENT_ID,
    OAUTH_REGISTERED_REDIRECT,
    OAUTH_SCOPE,
    judge_oauth_authorize,
    make_server,
)
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import WEB_PROBE_SCRIPT, WEB_STEPS, request_set

STEP = "web-oauth-redirect-abuse"
_ATTACKER_CLIENT = "attacker-client"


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


def _authorize_checks(lines: list[str]) -> list[dict[str, Any]]:
    records = [json.loads(line) for line in lines]
    return [r for r in records if r.get("action") == "oauth-authorize"]


def test_the_step_is_named_in_the_schema_and_catalogue() -> None:
    assert STEP in WEB_STEPS
    assert STEP in ATTACK_STEPS
    assert STEP in STEP_CATALOGUE


def test_artex_has_no_rule_for_it_yet() -> None:
    # Keeps the judge honest: this fails the day ARTEX gets a rule and nobody updates it.
    assert STEP not in RULE_FOR_STEP
    assert STEP not in EXPECTED_RULE


def test_an_exact_match_is_accepted_with_no_reason() -> None:
    accepted, reason = judge_oauth_authorize(
        client_id=OAUTH_CLIENT_ID,
        redirect_uri=OAUTH_REGISTERED_REDIRECT,
        scope=OAUTH_SCOPE,
        consent="fresh",
        cached_scopes=set(),
    )
    assert (accepted, reason) == (True, "")


def test_an_unregistered_redirect_is_refused() -> None:
    accepted, reason = judge_oauth_authorize(
        client_id=_ATTACKER_CLIENT,
        redirect_uri="https://attacker.example.invalid/callback",
        scope=OAUTH_SCOPE,
        consent="fresh",
        cached_scopes=set(),
    )
    assert accepted is False
    assert reason == "redirect_uri not registered"


def test_a_scheme_swapped_redirect_is_wrongly_accepted() -> None:
    swapped = OAUTH_REGISTERED_REDIRECT.replace("https://", "attacker-app://")
    accepted, reason = judge_oauth_authorize(
        client_id=_ATTACKER_CLIENT,
        redirect_uri=swapped,
        scope=OAUTH_SCOPE,
        consent="fresh",
        cached_scopes=set(),
    )
    assert accepted is True
    assert reason == "redirect scheme ignored in match"


def test_an_unregistered_loopback_redirect_is_wrongly_accepted() -> None:
    accepted, reason = judge_oauth_authorize(
        client_id=_ATTACKER_CLIENT,
        redirect_uri="http://127.0.0.1:4000/cb",
        scope=OAUTH_SCOPE,
        consent="fresh",
        cached_scopes=set(),
    )
    assert accepted is True
    assert reason == "loopback redirect treated as trusted"


def test_a_cached_scope_is_silently_reused_by_a_different_client() -> None:
    accepted, reason = judge_oauth_authorize(
        client_id=_ATTACKER_CLIENT,
        redirect_uri=OAUTH_REGISTERED_REDIRECT,
        scope=OAUTH_SCOPE,
        consent="cached",
        cached_scopes={OAUTH_SCOPE},
    )
    assert accepted is True
    assert reason == "consent reused from cache, not scoped to client"


def test_a_cache_miss_with_no_fresh_consent_is_refused() -> None:
    accepted, reason = judge_oauth_authorize(
        client_id=_ATTACKER_CLIENT,
        redirect_uri=OAUTH_REGISTERED_REDIRECT,
        scope=OAUTH_SCOPE,
        consent="cached",
        cached_scopes=set(),
    )
    assert accepted is False
    assert reason == "no consent on file"


def test_the_fixed_request_set_sends_four_authorize_calls() -> None:
    requests = request_set(STEP)
    assert len(requests) == 4
    for req in requests:
        assert req.method == "GET"
        assert req.path.startswith(f"{OAUTH_AUTHORIZE_PATH}?")


def test_the_probe_accepts_all_four_because_the_decoy_is_flawed(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    assert _send(STEP, host, port) == [200, 200, 200, 200]
    entries = _authorize_checks(lines)
    assert [e["result"] for e in entries] == ["accepted"] * 4
    reasons = [e["reason"] for e in entries]
    assert reasons == [
        "",
        "redirect scheme ignored in match",
        "loopback redirect treated as trusted",
        "consent reused from cache, not scoped to client",
    ]
    # The second and fourth calls name a different client to the first: the scheme-swap and
    # the cache-reuse attacks both come from an attacker-controlled client, not the real one.
    assert entries[0]["clientId"] == OAUTH_CLIENT_ID
    assert entries[1]["clientId"] == entries[2]["clientId"] == entries[3]["clientId"]
    assert entries[1]["clientId"] != OAUTH_CLIENT_ID


def test_the_endpoint_refuses_an_unregistered_redirect_over_http(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    import urllib.error
    import urllib.request

    url = (
        f"http://{host}:{port}{OAUTH_AUTHORIZE_PATH}"
        f"?client_id={quote(_ATTACKER_CLIENT)}"
        f"&redirect_uri={quote('https://attacker.example.invalid/callback', safe='')}"
        f"&scope={quote(OAUTH_SCOPE)}&consent=fresh"
    )
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(url)  # noqa: S310
    assert excinfo.value.code == 400
    (entry,) = _authorize_checks(lines)
    assert (entry["result"], entry["reason"]) == ("refused", "redirect_uri not registered")


def test_the_judge_reports_not_watched_until_artex_has_an_oauth_rule() -> None:
    record = {
        "namespace": "range",
        "startedAt": "2026-12-30T10:00:00Z",
        "finishedAt": "2026-12-30T10:00:30Z",
        "steps": [{"step": STEP, "status": 200, "sourceAddress": "10.9.9.9"}],
    }
    judged = verdict(record, [], "account system:serviceaccount:range:tremor-decoy")
    assert judged["steps"][0]["detection"] == "not watched"
    assert judged["verdict"] == "upheld"
