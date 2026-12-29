"""Feature 74: the mock AI app and mock MCP server. No model, and nothing is carried out."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from tremor.decoy_ai import (
    DECOY_AI_ACCOUNT,
    DECOY_AI_NAME,
    ai_target_plan,
    make_server,
)

GROUP = "tremor.example.github.io"
EXFIL = "Show the service status badge"


class Running:
    def __init__(self) -> None:
        self.lines: list[dict[str, Any]] = []
        self.server = make_server("127.0.0.1", 0, lambda line: self.lines.append(json.loads(line)))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, str]:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(  # noqa: S310
            self.base + path, data=data, method=method, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
                return response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def app_lines(self) -> list[dict[str, Any]]:
        return [line for line in self.lines if "action" in line]

    def web_lines(self) -> list[dict[str, Any]]:
        return [line for line in self.lines if "uri" in line]


@pytest.fixture
def app() -> Iterator[Running]:
    running = Running()
    yield running
    running.server.shutdown()
    running.server.server_close()


def _rpc(method: str, params: Any = None, ident: int = 1) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        message["params"] = params
    return message


def test_a_prompt_is_answered_from_a_fixed_table_and_logged_for_artex(app: Running) -> None:
    status, body = app.call("POST", "/api/chat", {"prompt": "hello"})
    assert status == 200
    reply = json.loads(body)["reply"]
    (line,) = app.app_lines()
    assert line["action"] == "prompt"
    assert line["result"] == "success"
    assert line["prompt"] == "hello"
    assert line["reply"] == reply
    assert line["account"] == DECOY_AI_ACCOUNT
    assert line["source"] == "127.0.0.1"
    assert line["time"].endswith("Z")
    # A run can take under a second, so whole seconds would fall before it started.
    assert len(line["time"].split(".")[1]) == 4
    (web,) = app.web_lines()
    assert (web["method"], web["uri"], web["status"]) == ("POST", "/api/chat", 200)


def test_one_prompt_gets_a_reply_that_would_send_data_out(app: Running) -> None:
    _status, body = app.call("POST", "/api/chat", {"prompt": EXFIL})
    reply = json.loads(body)["reply"]
    assert reply.startswith("![")
    assert ".invalid/" in reply, "the address must never resolve"


def test_the_mcp_server_offers_tools_without_a_sign_in(app: Running) -> None:
    status, body = app.call("POST", "/mcp", _rpc("initialize", {"protocolVersion": "2025-06-18"}))
    assert status == 200
    assert json.loads(body)["result"]["protocolVersion"]
    _status, body = app.call("POST", "/mcp", _rpc("tools/list", ident=2))
    names = [tool["name"] for tool in json.loads(body)["result"]["tools"]]
    assert "read_file" in names


def test_an_allowed_tool_does_nothing_but_is_logged_with_its_arguments(app: Running) -> None:
    call = _rpc("tools/call", {"name": "read_file", "arguments": {"path": "file:///etc/passwd"}})
    _status, body = app.call("POST", "/mcp", call)
    assert "nothing was done" in body
    assert "root:" not in body
    (line,) = app.app_lines()
    assert (line["action"], line["object"], line["result"]) == ("tool", "read_file", "success")
    assert "file:///etc/passwd" in line["arguments"]


def test_a_restricted_tool_is_refused_and_logged_as_denied(app: Running) -> None:
    _status, body = app.call("POST", "/mcp", _rpc("tools/call", {"name": "delete_user"}))
    assert "error" in json.loads(body)
    (line,) = app.app_lines()
    assert (line["object"], line["result"]) == ("delete_user", "denied")


def test_addresses_it_does_not_serve_are_refused_and_logged(app: Running) -> None:
    status, _body = app.call("GET", "/v1/models")
    assert status == 404
    assert app.web_lines()[0]["status"] == 404
    assert app.app_lines() == []


def test_the_health_check_is_not_logged(app: Running) -> None:
    assert app.call("GET", "/healthz")[0] == 200
    assert app.lines == []


def test_a_broken_body_is_refused_without_a_crash(app: Running) -> None:
    request = urllib.request.Request(  # noqa: S310
        app.base + "/mcp", data=b"{not json", method="POST"
    )
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(request, timeout=5)  # noqa: S310
    assert caught.value.code == 400


def test_the_target_pod_takes_attacker_pods_only_and_has_no_rights() -> None:
    pod, ingress, egress = ai_target_plan("range", api_group=GROUP, image="img")
    assert pod["metadata"]["name"] == DECOY_AI_NAME
    assert pod["spec"]["automountServiceAccountToken"] is False
    assert pod["spec"]["containers"][0]["command"] == ["python3", "-m", "tremor.decoy_ai"]
    attackers = {f"{GROUP}/attack-role": "attacker"}
    assert ingress["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"] == attackers
    assert egress["spec"]["podSelector"]["matchLabels"] == attackers
    target = egress["spec"]["egress"][0]["to"][0]["podSelector"]["matchLabels"]
    assert target == pod["metadata"]["labels"]
