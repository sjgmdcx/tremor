"""Feature 83: a slow, paced variant of ``web-path-guessing`` (from raw issue 213, ARTEX
1f40134: its RawHTTP module gained an opt-in slow scout profile and mid-run session refresh).

None of the existing web steps run slow or low-volume before acting, so none of them say
anything about ARTEX's long-window "slow" path-guessing detection (the pacing is chosen so
any 5-minute window stays under the short-window threshold while the run as a whole clears
the long-window one; see ``web_probes.SLOW_GUESS_DELAY_SECONDS`` and
``slow_path_guessing_requests``). The same decoy site and session handling are reused; only
the runner paces the requests and refreshes the session partway through.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Iterator

import pytest

from tremor.attack_executor import _WEB_POLLS, SLOW_STEP_POLLS, STEP_CATALOGUE
from tremor.attack_judge import EXPECTED_RULE, RULE_FOR_STEP, verdict
from tremor.decoy_web import DECOY_ACCOUNTS, make_server
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import (
    SLOW_GUESS_DELAY_SECONDS,
    WEB_PROBE_SCRIPT,
    WEB_STEPS,
    WebRequest,
    request_set,
    slow_path_guessing_requests,
)

STEP = "web-slow-path-guessing"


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


def _send(requests: tuple[WebRequest, ...], host: str, port: int) -> list[dict[str, object]]:
    payload = json.dumps([list(r) for r in requests])
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", WEB_PROBE_SCRIPT, payload, host, str(port)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def test_the_step_is_named_in_the_schema_and_catalogue() -> None:
    assert STEP in WEB_STEPS
    assert STEP in ATTACK_STEPS
    assert STEP in STEP_CATALOGUE
    assert len(WEB_STEPS) == 12


def test_the_slow_set_guesses_more_distinct_absent_paths_than_artexs_long_window_needs() -> None:
    # ARTEX's long window needs 40 or more distinct guesses; a few more than that leaves margin.
    requests = request_set(STEP)
    guesses = [r for r in requests if r.method == "GET"]
    paths = [r.path for r in guesses]
    assert len(set(paths)) == len(paths) >= 42
    assert "/" not in paths


def test_the_slow_set_refreshes_the_session_partway_through() -> None:
    requests = request_set(STEP)
    signins = [i for i, r in enumerate(requests) if r.method == "POST" and r.path == "/login"]
    assert len(signins) == 1
    index = signins[0]
    assert 0 < index < len(requests) - 1


def test_every_request_is_paced_with_the_configurable_delay() -> None:
    requests = request_set(STEP)
    assert SLOW_GUESS_DELAY_SECONDS > 0
    assert all(r.delay_after == SLOW_GUESS_DELAY_SECONDS for r in requests)


def test_the_step_gets_its_own_timeout_larger_than_the_other_web_steps() -> None:
    # A deliberately slow step must not be cut off and mistaken for a stuck pod.
    assert SLOW_STEP_POLLS[STEP] > _WEB_POLLS


def test_the_probe_script_paces_its_requests(site: tuple[str, int, list[str]]) -> None:
    host, port, _lines = site
    # A tiny delay stands in for the real, much longer one, so the test does not itself run
    # for minutes; the mechanism under test is the pacing, not the production constant.
    tiny = slow_path_guessing_requests(delay=0.05)
    import time

    started = time.monotonic()
    answers = _send(tiny, host, port)
    elapsed = time.monotonic() - started
    assert len(answers) == len(tiny)
    # Every request but the last is followed by a pause, so the floor is (n - 1) * delay.
    assert elapsed >= 0.05 * (len(tiny) - 1)


def test_the_step_is_judged_against_the_same_rule_as_the_fast_variant() -> None:
    assert RULE_FOR_STEP[STEP] == RULE_FOR_STEP["web-path-guessing"] == "path-guessing"
    assert EXPECTED_RULE[STEP] == ("path-guessing", False)
    record = {
        "namespace": "range",
        "startedAt": "2026-12-31T10:00:00Z",
        "finishedAt": "2026-12-31T10:15:00Z",
        "steps": [{"step": STEP, "status": 404, "sourceAddress": "10.9.9.9"}],
    }
    account = "account system:serviceaccount:range:tremor-decoy"
    noticed = [
        {
            "source": "10.9.9.9",
            "rule": "path-guessing",
            "first": "2026-12-31T10:00:05Z",
            "last": "2026-12-31T10:12:36Z",
        }
    ]
    assert verdict(record, noticed, account)["steps"][0]["detection"] == "noticed"
    assert verdict(record, [], account)["steps"][0]["detection"] == "missed"


def test_no_request_reads_or_writes_anything_outside_the_decoy_site(
    site: tuple[str, int, list[str]],
) -> None:
    for request in request_set(STEP):
        assert request.path.startswith("/")
        assert "://" not in request.path
    # The refreshed session still signs in as a real decoy account, nothing invented at
    # run time.
    signin = next(r for r in request_set(STEP) if r.path == "/login")
    assert DECOY_ACCOUNTS[0] in (signin.body or "")
