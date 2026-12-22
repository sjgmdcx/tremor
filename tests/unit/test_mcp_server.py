from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.findings import findings_document
from tremor.mcp_server import READ_TOOLS, MCPServer, serve
from tremor.report import write_report
from tremor.runner import run_experiment
from tremor.schema import parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber


def _call(server: MCPServer, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert response is not None
    return response


def _tool(server: MCPServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = _call(server, "tools/call", {"name": name, "arguments": arguments})
    result = response["result"]
    payload: dict[str, Any] = json.loads(result["content"][0]["text"])
    payload["_isError"] = result["isError"]
    return payload


@pytest.fixture
def server(tmp_path: Path) -> MCPServer:
    return MCPServer(
        report_dir=tmp_path / "reports",
        findings_dir=tmp_path / "tremor-findings",
        approvals_dir=tmp_path / "tremor-approvals",
        experiments_dir=tmp_path,
    )


def test_initialize_advertises_tools_only(server: MCPServer) -> None:
    result = _call(server, "initialize", {"protocolVersion": "2024-11-05"})["result"]

    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] == "tremor"


def test_tool_list_marks_read_tools_read_only(server: MCPServer) -> None:
    tools = _call(server, "tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}

    assert names == set(READ_TOOLS) | {"run_approved"}
    for tool in tools:
        if tool["name"] in READ_TOOLS:
            assert tool["annotations"]["readOnlyHint"] is True
    assert not any("abort" in name for name in names)


def test_validate_reports_ok_and_errors(
    server: MCPServer, experiment_file: Path, tmp_path: Path
) -> None:
    ok = _tool(server, "validate", {"file": str(experiment_file)})
    bad_file = tmp_path / "bad.yaml"
    bad_file.write_text("not: [valid", encoding="utf-8")
    bad = _tool(server, "validate", {"file": str(bad_file)})

    assert ok["valid"] is True
    assert ok["experiment"] == "demo-survives-pod-loss"
    assert bad["valid"] is False
    assert bad["errors"]


def test_plan_omits_probe_urls(server: MCPServer, experiment_file: Path) -> None:
    plan = _tool(server, "plan", {"file": str(experiment_file)})

    assert plan["_isError"] is False
    assert plan["probes"]
    assert all("url" not in probe for probe in plan["probes"])
    assert "approvedBy" in plan


def test_list_findings_without_file_says_so(server: MCPServer) -> None:
    out = _tool(server, "list_findings", {})

    assert out["findings"] == []
    assert "tremor findings" in out["note"]


def test_list_findings_returns_the_document(server: MCPServer, tmp_path: Path) -> None:
    findings_dir = tmp_path / "tremor-findings"
    findings_dir.mkdir()
    (findings_dir / "findings.json").write_text(json.dumps(findings_document([])), encoding="utf-8")

    out = _tool(server, "list_findings", {})

    assert out["schemaVersion"] == 1
    assert out["_isError"] is False


def _write_one_report(valid_yaml: str, report_dir: Path) -> Path:
    clock = FakeClock()
    result = run_experiment(
        parse_experiment(valid_yaml),
        FakeEngine(),
        prober=FakeProber(),
        sleep=clock.sleep,
        clock=clock,
    )
    json_path, _ = write_report(result, report_dir)
    return json_path


def test_get_report_strips_internal_fields(
    server: MCPServer, valid_yaml: str, tmp_path: Path
) -> None:
    json_path = _write_one_report(valid_yaml, tmp_path / "reports")
    run = json_path.parent.name

    out = _tool(server, "get_report", {"experiment": "demo-survives-pod-loss", "run": run})
    text = json.dumps(out)

    assert out["_isError"] is False
    for internal in ("abortReason", "haltNote", '"error"', "allowedHosts", "127.0.0.1"):
        assert internal not in text
    assert "context" not in out
    assert "clusterUid" not in out


@pytest.mark.parametrize("name", ["../etc", "a/b", ".."])
def test_get_report_refuses_path_tricks(server: MCPServer, name: str) -> None:
    out = _tool(server, "get_report", {"experiment": name, "run": "x"})

    assert out["_isError"] is True


def test_list_experiments_names_files_without_content(
    server: MCPServer, experiment_file: Path
) -> None:
    out = _tool(server, "list_experiments", {})
    named = experiment_file.with_name("demo.tremor.yaml")
    named.write_text(experiment_file.read_text(encoding="utf-8"), encoding="utf-8")

    out = _tool(server, "list_experiments", {})

    assert any(e["file"].endswith("demo.tremor.yaml") for e in out["experiments"])
    assert all("hypothesis" not in e for e in out["experiments"])


def test_unknown_tool_is_an_error(server: MCPServer) -> None:
    out = _tool(server, "nope", {"file": "x"})

    assert out["_isError"] is True


def test_serve_handles_handshake_and_bad_json(server: MCPServer) -> None:
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        "{not json",
    ]
    out = io.StringIO()

    serve(server, io.StringIO("\n".join(lines) + "\n"), out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]

    assert replies[0]["id"] == 1
    assert len(replies) == 2  # the notification gets no reply
    assert replies[1]["error"]["code"] == -32700


def test_cli_mcp_is_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    called: dict[str, Any] = {}

    def fake_serve(server: Any, stdin: Any, stdout: Any) -> None:
        called["ok"] = True

    monkeypatch.setattr("tremor.mcp_server.serve", fake_serve)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))

    assert cli.main(["mcp"]) == 0
    assert called["ok"] is True
