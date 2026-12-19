"""A read-only MCP server over stdio, written by hand with no extra dependency.

Agents can validate and plan experiments, list findings and experiment files, and
read reports. There is no run tool here. Running is a separate feature, gated by a
confirmation a person gives outside the agent's session.

Outputs never carry internal fields: abort and halt notes, errors, kubeconfig
context, probe URLs, probe queries, allowed hosts or probe detail. The protocol is
JSON-RPC 2.0, one message per line, as MCP's stdio transport defines it.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, TextIO

from pydantic import ValidationError

from tremor import __version__
from tremor.findings import FINDINGS_FILE
from tremor.schema import ExperimentLoadError, load_experiment

PROTOCOL_VERSION = "2024-11-05"
READ_TOOLS = ("validate", "plan", "list_findings", "get_report", "list_experiments")
EXPERIMENT_SUFFIX = ".tremor.yaml"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_TOOL_SPECS: dict[str, dict[str, Any]] = {
    "validate": {
        "description": "Check an experiment file against the schema.",
        "inputSchema": {
            "type": "object",
            "properties": {"file": {"type": "string"}},
            "required": ["file"],
        },
    },
    "plan": {
        "description": "Describe what a run would do, without a cluster. Probe URLs are omitted.",
        "inputSchema": {
            "type": "object",
            "properties": {"file": {"type": "string"}},
            "required": ["file"],
        },
    },
    "list_findings": {
        "description": "Return the findings file from tremor findings, or a note if none exists.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "get_report": {
        "description": "Return one run's report with internal fields removed.",
        "inputSchema": {
            "type": "object",
            "properties": {"experiment": {"type": "string"}, "run": {"type": "string"}},
            "required": ["experiment", "run"],
        },
    },
    "list_experiments": {
        "description": "List experiment files in the configured directory. No file contents.",
        "inputSchema": {"type": "object", "properties": {}},
    },
}


class ToolError(Exception):
    """A tool was called wrongly. Returned to the agent as an error result."""


def _sanitise_experiment(experiment: dict[str, Any]) -> None:
    steady = experiment.get("steadyState")
    if not isinstance(steady, dict):
        return
    steady.pop("allowedHosts", None)
    probes = steady.get("probes")
    if isinstance(probes, list):
        steady["probes"] = [
            {k: v for k, v in probe.items() if k in ("name", "type", "toleratedFailures")}
            for probe in probes
            if isinstance(probe, dict)
        ]


def sanitise_report(data: dict[str, Any]) -> dict[str, Any]:
    """Drop every field the schema marks internal, or that names a context."""
    clean = copy.deepcopy(data)
    for key in ("context", "abortReason", "haltNote", "error"):
        clean.pop(key, None)
    experiment = clean.get("experiment")
    if isinstance(experiment, dict):
        _sanitise_experiment(experiment)
    for result in clean.get("probeResults", []) or []:
        if isinstance(result, dict):
            result.pop("detail", None)
    restore = clean.get("restore")
    if isinstance(restore, dict):
        restore.pop("detail", None)
    return clean


class MCPServer:
    def __init__(
        self,
        *,
        report_dir: Path | str,
        findings_dir: Path | str,
        approvals_dir: Path | str,
        experiments_dir: Path | str,
    ) -> None:
        self._report_dir = Path(report_dir)
        self._findings_dir = Path(findings_dir)
        self._approvals_dir = Path(approvals_dir)
        self._experiments_dir = Path(experiments_dir)

    # Protocol

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        msg_id = message.get("id")
        if msg_id is None:
            return None  # notifications get no reply
        if method == "initialize":
            return _ok(
                msg_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "tremor", "version": __version__},
                },
            )
        if method == "tools/list":
            tools = [
                {"name": name, **spec, "annotations": {"readOnlyHint": True}}
                for name, spec in _TOOL_SPECS.items()
            ]
            return _ok(msg_id, {"tools": tools})
        if method == "tools/call":
            params = message.get("params") or {}
            return _ok(
                msg_id, self._call(str(params.get("name", "")), params.get("arguments") or {})
            )
        return _err(msg_id, -32601, f"method not found: {method}")

    def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        handler = {
            "validate": self._validate,
            "plan": self._plan,
            "list_findings": self._list_findings,
            "get_report": self._get_report,
            "list_experiments": self._list_experiments,
        }.get(name)
        if handler is None:
            return _result({"error": f"unknown tool: {name}"}, is_error=True)
        try:
            return _result(handler(arguments), is_error=False)
        except ToolError as exc:
            return _result({"error": str(exc)}, is_error=True)

    # Tools

    def _validate(self, args: dict[str, Any]) -> dict[str, Any]:
        path = _str_arg(args, "file")
        try:
            exp = load_experiment(path)
        except ValidationError as exc:
            return {"valid": False, "experiment": None, "errors": [e["msg"] for e in exc.errors()]}
        except (ExperimentLoadError, OSError) as exc:
            return {"valid": False, "experiment": None, "errors": [str(exc)]}
        return {"valid": True, "experiment": exp.metadata.name, "errors": []}

    def _plan(self, args: dict[str, Any]) -> dict[str, Any]:
        from tremor.cli import build_plan

        path = _str_arg(args, "file")
        try:
            exp = load_experiment(path)
            plan = build_plan(path, exp, str(self._approvals_dir))
        except (ExperimentLoadError, ValidationError, OSError) as exc:
            raise ToolError(f"cannot plan {path}: {exc}") from exc
        plan.pop("probeHosts", None)
        probes = plan.get("probes")
        if isinstance(probes, list):
            plan["probes"] = [{"name": p["name"], "type": p["type"]} for p in probes]
        return plan

    def _list_findings(self, _: dict[str, Any]) -> dict[str, Any]:
        path = self._findings_dir / FINDINGS_FILE
        if not path.is_file():
            return {"findings": [], "note": "no findings file; run tremor findings first"}
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return data

    def _get_report(self, args: dict[str, Any]) -> dict[str, Any]:
        experiment = _str_arg(args, "experiment")
        run = _str_arg(args, "run")
        for part in (experiment, run):
            if not _SAFE_NAME.match(part):
                raise ToolError("experiment and run must be plain names, not paths")
        path = self._report_dir / experiment / run / "report.json"
        if not path.is_file():
            raise ToolError(f"no report for {experiment}/{run}")
        if self._report_dir.resolve() not in path.resolve().parents:
            raise ToolError("report path escapes the report directory")
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return sanitise_report(data)

    def _list_experiments(self, _: dict[str, Any]) -> dict[str, Any]:
        found: list[dict[str, Any]] = []
        if self._experiments_dir.is_dir():
            for path in sorted(self._experiments_dir.glob(f"*{EXPERIMENT_SUFFIX}")):
                try:
                    name: str | None = load_experiment(path).metadata.name
                except (ExperimentLoadError, ValidationError, OSError):
                    name = None
                found.append({"file": str(path), "name": name})
        return {"experiments": found}


def _str_arg(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value:
        raise ToolError(f"argument {key!r} must be a non-empty string")
    return value


def _ok(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _result(payload: dict[str, Any], *, is_error: bool) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, sort_keys=True)}],
        "isError": is_error,
    }


def serve(server: MCPServer, stdin: TextIO, stdout: TextIO) -> None:
    """Read JSON-RPC messages, one per line, and write replies."""
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            reply: dict[str, Any] | None = _err(None, -32700, "parse error")
        else:
            if not isinstance(message, dict):
                reply = _err(None, -32600, "invalid request")
            else:
                reply = server.handle(message)
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
