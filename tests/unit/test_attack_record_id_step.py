"""Feature 80: sign in as one decoy account, then walk a short fixed range of sequential
record IDs to read records that belong to other, made-up owners.

The flaw is in the decoy app only: ``/records/<id>`` never compares the signed-in account to
the record's owner, so any signed-in session can read any record by number. ARTEXXETRA already
has a rule for exactly this shape of traffic (``walking-records``, ``defensive/internal/detect/
access.go``): one account reading several records whose numbers sit beside each other.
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

from tremor.attack_executor import STEP_CATALOGUE, run_steps
from tremor.attack_guard import Probe
from tremor.attack_judge import EXPECTED_RULE, RULE_FOR_STEP, verdict
from tremor.decoy_web import (
    DECOY_ACCOUNTS,
    RECORD_COUNT,
    RECORD_START,
    RECORDS,
    RECORDS_PATH,
    judge_record_access,
    make_server,
    session_token,
)
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import WEB_PROBE_SCRIPT, WEB_STEPS, request_set

STEP = "web-record-id-guessing"
RULE = "walking-records"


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


def _record_reads(lines: list[str]) -> list[dict[str, object]]:
    records = [json.loads(line) for line in lines]
    return [r for r in records if r.get("action") == "record-read"]


def test_the_step_is_named_in_the_schema_and_catalogue() -> None:
    assert STEP in WEB_STEPS
    assert STEP in ATTACK_STEPS
    assert STEP in STEP_CATALOGUE


def test_artex_already_has_a_rule_and_the_judge_uses_it() -> None:
    assert RULE_FOR_STEP[STEP] == RULE
    assert EXPECTED_RULE[STEP] == (RULE, True)


def test_the_records_table_has_several_owners_none_of_them_a_decoy_account() -> None:
    assert len(RECORDS) == RECORD_COUNT
    assert set(RECORDS) == set(range(RECORD_START, RECORD_START + RECORD_COUNT))
    owners = set(RECORDS.values())
    assert len(owners) > 1
    assert owners.isdisjoint(DECOY_ACCOUNTS)


def test_a_known_session_reads_any_record_regardless_of_owner() -> None:
    session = session_token(DECOY_ACCOUNTS[0])
    accepted, reason, owner = judge_record_access(session, RECORD_START)
    assert (accepted, reason) == (True, "")
    assert owner == RECORDS[RECORD_START]
    assert owner != DECOY_ACCOUNTS[0]


def test_an_unknown_session_is_refused() -> None:
    accepted, reason, _owner = judge_record_access("sess-nobody", RECORD_START)
    assert (accepted, reason) == (False, "no session")


def test_an_unknown_record_is_refused() -> None:
    session = session_token(DECOY_ACCOUNTS[0])
    accepted, reason, owner = judge_record_access(session, RECORD_START - 1)
    assert (accepted, reason) == (False, "unknown record")
    assert owner == ""


def test_a_signed_in_session_reads_a_record_over_http(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    session = session_token(DECOY_ACCOUNTS[0])
    request = urllib.request.Request(
        f"http://{host}:{port}{RECORDS_PATH}{RECORD_START}",
        headers={"Authorization": f"Bearer {session}"},
    )
    with urllib.request.urlopen(request) as resp:  # noqa: S310
        assert resp.status == 200
        body = json.loads(resp.read())
    assert body["owner"] == RECORDS[RECORD_START]
    (entry,) = _record_reads(lines)
    assert entry["account"] == DECOY_ACCOUNTS[0]
    assert entry["object"] == f"record/{RECORD_START}"
    assert entry["owner"] == RECORDS[RECORD_START]
    assert entry["result"] == "success"


def test_a_request_with_no_session_is_refused_and_logged(
    site: tuple[str, int, list[str]],
) -> None:
    host, port, lines = site
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(f"http://{host}:{port}{RECORDS_PATH}{RECORD_START}")
    assert error.value.code == 401
    (entry,) = _record_reads(lines)
    assert (entry["result"], entry["reason"]) == ("denied", "no session")


def test_the_fixed_request_set_signs_in_then_walks_every_record_once() -> None:
    requests = request_set(STEP)
    sign_in, walk = requests[0], requests[1:]
    assert sign_in.method == "POST"
    assert len(walk) == RECORD_COUNT
    ids = [int(r.path.rsplit("/", 1)[1]) for r in walk]
    assert ids == list(range(RECORD_START, RECORD_START + RECORD_COUNT))
    # Every walk request carries the same session, none of them the sign-in body.
    assert len({r.headers["Authorization"] for r in walk if r.headers}) == 1


def test_the_probe_signs_in_then_reads_every_record(site: tuple[str, int, list[str]]) -> None:
    host, port, lines = site
    statuses = _send(STEP, host, port)
    assert statuses == [200] + [200] * RECORD_COUNT
    entries = _record_reads(lines)
    assert len(entries) == RECORD_COUNT
    assert {e["account"] for e in entries} == {DECOY_ACCOUNTS[0]}
    # The walk crosses more than one owner: this account is not any record's owner.
    assert len({e["owner"] for e in entries}) > 1
    assert all(e["account"] != e["owner"] for e in entries)


def test_the_judge_marks_a_matching_detection_noticed() -> None:
    record = {
        "namespace": "range",
        "startedAt": "2026-12-30T10:00:00Z",
        "finishedAt": "2026-12-30T10:00:30Z",
        "steps": [{"step": STEP, "status": 200, "sourceAddress": "10.9.9.9"}],
    }
    detection = {
        "rule": RULE,
        "source": "10.9.9.9",
        "host": "k8s",
        "first": "2026-12-30T10:00:05Z",
        "last": "2026-12-30T10:00:20Z",
        "triggered": "2026-12-30T10:00:20Z",
    }
    judged = verdict(record, [detection], "account system:serviceaccount:range:tremor-decoy")
    assert judged["steps"][0]["detection"] == "noticed"
    assert judged["verdict"] == "upheld"


def test_the_judge_refutes_a_run_the_rule_stayed_silent_on() -> None:
    record = {
        "namespace": "range",
        "startedAt": "2026-12-30T10:00:00Z",
        "finishedAt": "2026-12-30T10:00:30Z",
        "steps": [{"step": STEP, "status": 200, "sourceAddress": "10.9.9.9"}],
    }
    judged = verdict(record, [], "account system:serviceaccount:range:tremor-decoy")
    assert judged["steps"][0]["detection"] == "missed"
    assert judged["verdict"] == "refuted"


def test_the_step_records_the_decoy_account_artex_names_in_its_detection() -> None:
    # walking-records judges by account, so ARTEXXETRA's source is "account <name>" and
    # never the attacker pod's address. Without this a detected run reads as missed.
    def send(method: str, path: str, body: object) -> tuple[int, str]:
        if method == "POST":
            return 201, "{}"
        if path.endswith("/log"):
            return 200, ""
        return 200, json.dumps({"status": {"phase": "Succeeded", "podIP": "10.9.9.9"}})

    decoy = [Probe("the internet", "1.1.1.1", 443, "unreachable")]
    control = [Probe("the internet", "1.1.1.1", 443, "reachable")]
    run = run_steps(
        lambda *_a: (403, ""),
        "range",
        {"tremor.example.github.io/attack-range": "decoys"},
        api_group="tremor.example.github.io",
        decoy=decoy,
        control=control,
        steps=[STEP],
        runner_send=send,
        attacker_image="image",
        pause=lambda _s: None,
    )
    (step,) = run.steps
    assert step.account == f"account {DECOY_ACCOUNTS[0]}"
