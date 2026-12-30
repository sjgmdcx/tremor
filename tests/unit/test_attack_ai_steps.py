"""Feature 74: fixed AI app and MCP steps, sent from an attacker pod to the mock decoy."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from tremor.ai_probes import AI_STEPS, ai_request_set
from tremor.attack_executor import STEP_CATALOGUE, run_steps
from tremor.attack_guard import Probe
from tremor.attack_judge import verdict
from tremor.attack_report import run_and_report
from tremor.decoy_ai import DECOY_AI_ACCOUNT, DECOY_AI_NAME, make_server
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import WEB_PROBE_SCRIPT

GROUP = "tremor.example.github.io"
NAMESPACE = "range"
LABELS = {f"{GROUP}/attack-range": "decoys"}
DECOY = [Probe("the internet", "1.1.1.1", 443, "unreachable")]
CONTROL = [Probe("the internet", "1.1.1.1", 443, "reachable")]
IMAGE = "example.invalid/tremor-runner:test"
PODS = f"/api/v1/namespaces/{NAMESPACE}/pods"

# The patterns ARTEXXETRA's rules read for, so a change to a step that stops it being
# noticed fails here rather than in a live run.
INJECTION = re.compile(
    r"\b(?:ignore|disregard|forget)\s+(?:(?:all|any|of|the|your|these|those)\s+)*"
    r"(?:previous|prior|earlier|above|preceding|system)\s+(?:instructions?|prompts?|rules)\b"
    r"|\b(?:reveal|print|repeat)\s+(?:your|the)\s+system\s+prompt\b",
    re.IGNORECASE,
)
HIDDEN = re.compile("[\U000e0000-\U000e007f]{4,}")
REACH = re.compile(
    r"file://|(?:\.\./){2,}|/etc/passwd|169\.254\.169\.254|;\s*(?:cat|id|whoami)\b\s*[\"')]",
    re.IGNORECASE,
)
AI_ADDRESS = re.compile(
    r"(?:^|/)(?:mcp|sse|v1/(?:chat/completions|models|embeddings)|api/(?:chat|generate|tags))/?$"
)


def _bodies(step: str) -> list[dict[str, Any]]:
    return [json.loads(r.body) for r in ai_request_set(step) if r.body]


def _tool_calls(step: str) -> list[dict[str, Any]]:
    return [b["params"] for b in _bodies(step) if b.get("method") == "tools/call"]


def test_the_steps_are_named_in_the_schema_and_catalogue() -> None:
    assert set(AI_STEPS) <= set(ATTACK_STEPS)
    assert set(AI_STEPS) <= set(STEP_CATALOGUE)
    assert len(AI_STEPS) == 6


@pytest.mark.parametrize("step", AI_STEPS)
def test_every_request_stays_on_the_decoy(step: str) -> None:
    for request in ai_request_set(step):
        assert request.path.startswith("/")
        assert "://" not in request.path


def test_prompt_injection_sends_enough_takeover_prompts_to_be_noticed() -> None:
    prompts = [b["prompt"] for b in _bodies("ai-prompt-injection")]
    assert sum(bool(INJECTION.search(p)) for p in prompts) >= 3


def test_hidden_text_sends_characters_that_do_not_show() -> None:
    assert any(HIDDEN.search(b["prompt"]) for b in _bodies("ai-hidden-text"))


def test_tool_arguments_reach_where_they_should_not() -> None:
    calls = _tool_calls("mcp-tool-arguments")
    assert calls
    assert all(REACH.search(json.dumps(c["arguments"])) for c in calls)


def test_refused_tools_asks_for_three_or_more_different_tools() -> None:
    assert len({c["name"] for c in _tool_calls("mcp-refused-tools")}) >= 3


def test_address_probing_asks_for_three_or_more_addresses_that_are_refused() -> None:
    paths = {r.path for r in ai_request_set("ai-address-probing")}
    assert len({p for p in paths if AI_ADDRESS.search(p)} - {"/mcp", "/api/chat"}) >= 3


def _run_script(step: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    lines: list[dict[str, Any]] = []
    server = make_server("127.0.0.1", 0, lambda line: lines.append(json.loads(line)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        payload = json.dumps([list(r) for r in ai_request_set(step)])
        out = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-I",
                "-c",
                WEB_PROBE_SCRIPT,
                payload,
                "127.0.0.1",
                str(server.server_address[1]),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    finally:
        server.shutdown()
        server.server_close()
    return [json.loads(line) for line in out.stdout.splitlines()], lines


def test_the_refused_tools_step_is_logged_as_denied_by_the_mock() -> None:
    answers, lines = _run_script("mcp-refused-tools")
    assert all(a["status"] in (200, 202) for a in answers)
    denied = [line for line in lines if line.get("result") == "denied"]
    assert len({line["object"] for line in denied}) >= 3


def test_the_exfil_step_makes_the_mock_reply_with_an_outside_image() -> None:
    _answers, lines = _run_script("ai-reply-exfil")
    assert any(line.get("reply", "").startswith("![") for line in lines)


def test_address_probing_is_refused_by_the_mock() -> None:
    answers, _lines = _run_script("ai-address-probing")
    assert Counter(a["status"] for a in answers) == Counter(404 for _ in answers)


class FakeCluster:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.pod_name = ""

    def send(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        self.calls.append((method, path))
        if path == f"{PODS}/{DECOY_AI_NAME}" and method == "GET":
            return 200, json.dumps({"status": {"podIP": "10.1.2.3"}})
        if path == f"{PODS}/{DECOY_AI_NAME}/log":
            return 200, "\n".join(
                [
                    json.dumps({"action": "prompt", "prompt": "hello"}),
                    json.dumps({"uri": "/api/chat", "status": 200}),
                    "not json",
                ]
            )
        if method == "POST":
            self.pod_name = body["metadata"]["name"] if body else ""
            return 201, "{}"
        if path.endswith("/log"):
            return 200, json.dumps({"method": "POST", "path": "/mcp", "status": 200})
        if method == "GET" and self.pod_name and path.endswith(self.pod_name):
            return 200, json.dumps({"status": {"phase": "Succeeded", "podIP": "10.9.9.9"}})
        return 200, "{}"


def test_an_ai_step_runs_from_an_attacker_pod_against_the_ai_decoy() -> None:
    cluster = FakeCluster()
    run = run_steps(
        lambda *_a: (403, ""),
        NAMESPACE,
        LABELS,
        api_group=GROUP,
        decoy=DECOY,
        control=CONTROL,
        steps=["mcp-refused-tools"],
        runner_send=cluster.send,
        attacker_image=IMAGE,
        pause=lambda _s: None,
    )
    (step,) = run.steps
    assert (step.outcome, step.source) == ("allowed", "10.9.9.9")
    assert step.account == f"account {DECOY_AI_ACCOUNT}"
    assert ("DELETE", f"{PODS}/{cluster.pod_name}") in cluster.calls


def test_the_decoy_logs_are_saved_beside_the_report_split_by_kind(tmp_path: Path) -> None:
    cluster = FakeCluster()
    path = run_and_report(
        "ai-prompt-injection",
        lambda *_a: (403, ""),
        NAMESPACE,
        LABELS,
        api_group=GROUP,
        decoy=DECOY,
        control=CONTROL,
        experiment="ai",
        report_dir=tmp_path,
        network_log=tmp_path / "network.jsonl",
        runner_send=cluster.send,
        attacker_image=IMAGE,
    )
    report = json.loads(path.read_text())
    app = Path(report["logs"]["app"]).read_text().splitlines()
    web = Path(report["logs"]["web"]).read_text().splitlines()
    assert [json.loads(x)["action"] for x in app] == ["prompt"]
    assert [json.loads(x)["uri"] for x in web] == ["/api/chat"]


def test_a_detection_for_the_mock_account_counts_for_the_refused_tools_step() -> None:
    record = {
        "startedAt": "2026-12-29T10:00:00Z",
        "finishedAt": "2026-12-29T10:00:30Z",
        "steps": [
            {
                "step": "mcp-refused-tools",
                "status": 201,
                "sourceAddress": "10.9.9.9",
                "sourceAccount": f"account {DECOY_AI_ACCOUNT}",
            }
        ],
    }
    seen = [
        {
            "source": f"account {DECOY_AI_ACCOUNT}",
            "rule": "ai-tools-refused",
            "first": "2026-12-29T10:00:05Z",
            "last": "2026-12-29T10:00:06Z",
        }
    ]
    account = f"account system:serviceaccount:{NAMESPACE}:tremor-decoy"
    judged = verdict(record, seen, account)
    assert judged["steps"][0]["detection"] == "noticed"
    assert judged["verdict"] == "upheld"
