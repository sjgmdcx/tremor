"""An MCP server over stdio, written by hand with no extra dependency.

Agents can validate and plan experiments, list runs, findings and experiment files, and
read reports. Two ways to run need a person: ``run_approved`` takes a single-use
token made outside the agent's session, and ``request_github_run`` (only when
configured) asks for a GitHub-hosted run that a required reviewer approves in GitHub.
Abort and cancel are never offered.

Outputs never carry internal fields: abort and halt notes, errors, kubeconfig
context, probe URLs, probe queries, allowed hosts or probe detail. The protocol is
JSON-RPC 2.0, one message per line, as MCP's stdio transport defines it.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from pydantic import ValidationError

from tremor import __version__
from tremor.approval import ApprovalError, file_hash, require_approval
from tremor.cluster import read_cluster_uid
from tremor.confirm import ConfirmError, consume_confirmation
from tremor.console.describe import RecordError
from tremor.console.index import REFRESH_SECONDS, RunIndex, Snapshot, parse_record
from tremor.console.sources import RECORD, RUN_ID, DirectorySource, ReportSource, SourceError
from tremor.engines.registry import EngineChoiceError
from tremor.findings import FINDINGS_FILE, FINDINGS_SCHEMA_VERSION
from tremor.github_runs import GitHubRunError, GitHubRuns
from tremor.schema import ExperimentLoadError, load_experiment
from tremor.toolconfig import (
    AllowedCluster,
    ContextNotAllowedError,
    ToolConfigError,
    allowed_names,
    check_allowlist,
    load_tool_config,
)

log = logging.getLogger("tremor.mcp")

RUN_TIMEOUT_MARGIN_SECONDS = 300.0
RUN_KILL_GRACE_SECONDS = 60.0
RunCmd = Callable[[list[str], dict[str, str], float], tuple[int, str]]

PROTOCOL_VERSION = "2024-11-05"
# Newest first. A client asking for one of these gets it back; any other request gets the
# newest. The tools this server offers behave the same in all of them.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", PROTOCOL_VERSION)
#: Tools that read stored reports and nothing else, all a server with ``reports_only`` has.
REPORT_TOOLS = ("list_runs", "list_findings", "get_report")
READ_TOOLS = ("validate", "plan", "list_experiments", *REPORT_TOOLS)
RUN_TOOLS = ("run_approved",)
#: Listed only when GitHub-hosted runs are configured.
GITHUB_TOOLS = ("request_github_run", "get_github_run")
#: Hidden and refused on a read-only server, such as the HTTP transport.
_WRITE_TOOLS = (*RUN_TOOLS, "request_github_run")
_READ_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False}
DEFAULT_RUNS = 50
MAX_RUNS_LISTED = 200
OUTCOMES = (
    "held",
    "refuted",
    "inconclusive",
    "expected",
    "refused",
    "dry-run",
    "in-progress",
)
#: What ``list_runs`` copies from the console's summary of a run. Not the context, the
#: cluster UID, the headline (it quotes probe detail) or where the result was sent.
_RUN_FIELDS = (
    "experiment",
    "startedAt",
    "finishedAt",
    "outcome",
    "verdict",
    "status",
    "dryRun",
    "hypothesis",
    "faultType",
    "effect",
    "engine",
    "namespace",
    "selector",
    "targets",
    "failedProbes",
    "symptoms",
    "abortCause",
    "restoreOk",
    "restoreSeconds",
)
EXPERIMENT_SUFFIX = ".tremor.yaml"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_TOOL_SPECS: dict[str, dict[str, Any]] = {
    "validate": {
        "description": "Check an experiment file against the schema, and that its engine can "
        "run its fault.",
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
    "list_runs": {
        "description": "List chaos experiment runs, newest first: what fault was injected, where, "
        "when, and whether the system coped. Use since and until to see if a planned experiment "
        "overlapped an incident. A run is listed once its report is stored, after it finishes, so "
        "a run still going may be missing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {
                    "type": "string",
                    "description": "ISO 8601 time. Only runs that were still going at or after it. "
                    "UTC unless it has an offset.",
                },
                "until": {
                    "type": "string",
                    "description": "ISO 8601 time. Only runs that had started by then.",
                },
                "namespace": {
                    "type": "string",
                    "description": "Kubernetes namespace the experiment aimed at.",
                },
                "experiment": {"type": "string", "description": "Experiment name."},
                "outcome": {"type": "string", "enum": list(OUTCOMES)},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_RUNS_LISTED,
                    "default": DEFAULT_RUNS,
                },
            },
            "additionalProperties": False,
        },
    },
    "list_findings": {
        "description": "List weaknesses that past chaos experiments exposed, such as a refuted "
        "hypothesis or a slow restore, with how often and when each was seen.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "get_report": {
        "description": "Return one run's full report: the experiment, the targets, each probe "
        "result and the restore. Internal fields are removed. Take both names from list_runs.",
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
    "run_approved": {
        "description": "Run an approved experiment in an allowlisted context. Needs a single-use "
        "token that a person created outside this session with `tremor confirm`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string"},
                "context": {"type": "string"},
                "token": {"type": "string"},
            },
            "required": ["file", "context", "token"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    "request_github_run": {
        "description": "Ask for a GitHub-hosted run of an approved experiment. Opens a request "
        "issue and dispatches the run workflow. Nothing runs until a required reviewer approves "
        "the deployment in GitHub. Returns the request number and the workflow run link.",
        "inputSchema": {
            "type": "object",
            "properties": {"file": {"type": "string"}, "context": {"type": "string"}},
            "required": ["file", "context"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
    },
    "get_github_run": {
        "description": "Read a GitHub-hosted run request: awaiting approval, running, held, "
        "refuted, aborted, failed, rejected or cancelled, with the reviewers.",
        "inputSchema": {
            "type": "object",
            "properties": {"request": {"type": "integer"}},
            "required": ["request"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": True},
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
    """Drop every field the schema marks internal, or that names a context or cluster."""
    clean = copy.deepcopy(data)
    for key in ("context", "clusterUid", "abortReason", "haltNote", "error"):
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


def _default_run(argv: list[str], env: dict[str, str], timeout: float) -> tuple[int, str]:
    """Run the CLI. On timeout, send SIGTERM so the runner restores, then wait."""
    proc = subprocess.Popen(  # noqa: S603 (argv built here, no shell)
        argv, env=env, stdout=subprocess.PIPE, text=True
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=RUN_KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
    return int(proc.returncode), out or ""


class MCPServer:
    def __init__(
        self,
        *,
        report_dir: Path | str,
        findings_dir: Path | str,
        approvals_dir: Path | str,
        experiments_dir: Path | str,
        confirm_dir: Path | str = "tremor-confirmations",
        allowed_contexts: Sequence[str | AllowedCluster] | None = None,
        read_cluster_uid: Callable[[str | None], str] = read_cluster_uid,
        run_cmd: RunCmd | None = None,
        clock: Callable[[], datetime] | None = None,
        github_runs: GitHubRuns | None = None,
        read_only: bool = False,
        source: ReportSource | None = None,
        reports_only: bool = False,
        refresh_seconds: float = REFRESH_SECONDS,
    ) -> None:
        """``source`` is where reports are read, instead of ``report_dir``."""
        self._report_dir = Path(report_dir)
        self._findings_dir = Path(findings_dir)
        self._approvals_dir = Path(approvals_dir)
        self._experiments_dir = Path(experiments_dir)
        self._confirm_dir = Path(confirm_dir)
        self._allowed = list(allowed_contexts or [])
        self._read_cluster_uid = read_cluster_uid
        self._run = run_cmd or _default_run
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._github = github_runs
        self.read_only = read_only or reports_only
        self._reports_only = reports_only
        self._source = source
        #: The stored runs. Nothing is read until a tool or a health check asks.
        self.index = RunIndex(
            source or DirectorySource(self._report_dir), refresh_seconds=refresh_seconds
        )

    # Protocol

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        msg_id = message.get("id")
        if msg_id is None:
            return None  # notifications get no reply
        if method == "initialize":
            params = message.get("params") or {}
            return _ok(
                msg_id,
                {
                    "protocolVersion": negotiate_version(params.get("protocolVersion")),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "tremor", "version": __version__},
                },
            )
        if method == "tools/list":
            tools = [
                {
                    "name": name,
                    **spec,
                    "annotations": spec.get("annotations", _READ_ANNOTATIONS),
                }
                for name, spec in _TOOL_SPECS.items()
                if self._github is not None or name not in GITHUB_TOOLS
                if self._offers(name)
            ]
            return _ok(msg_id, {"tools": tools})
        if method == "tools/call":
            params = message.get("params") or {}
            return _ok(
                msg_id, self._call(str(params.get("name", "")), params.get("arguments") or {})
            )
        return _err(msg_id, -32601, f"method not found: {method}")

    def _offers(self, name: str) -> bool:
        if self._reports_only:
            return name in REPORT_TOOLS
        return not (self.read_only and name in _WRITE_TOOLS)

    def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name in _TOOL_SPECS and not self._offers(name):
            return _result({"error": f"{name} is not available on this server"}, is_error=True)
        handler = {
            "validate": self._validate,
            "plan": self._plan,
            "list_runs": self._list_runs,
            "list_findings": self._list_findings,
            "get_report": self._get_report,
            "list_experiments": self._list_experiments,
            "run_approved": self._run_approved,
        }.get(name)
        if self._github is not None:
            handler = handler or {
                "request_github_run": self._request_github_run,
                "get_github_run": self._get_github_run,
            }.get(name)
        if handler is None:
            return _result({"error": f"unknown tool: {name}"}, is_error=True)
        try:
            return _result(handler(arguments), is_error=False)
        except ToolError as exc:
            return _result({"error": str(exc)}, is_error=True)

    # Tools

    def _validate(self, args: dict[str, Any]) -> dict[str, Any]:
        from tremor.cli import pick_engine

        path = _str_arg(args, "file")
        try:
            exp = load_experiment(path)
        except ValidationError as exc:
            return {"valid": False, "experiment": None, "errors": [e["msg"] for e in exc.errors()]}
        except (ExperimentLoadError, OSError) as exc:
            return {"valid": False, "experiment": None, "errors": [str(exc)]}
        answer = {"valid": True, "experiment": exp.metadata.name, "errors": [], "warnings": []}
        try:
            pick_engine(exp, load_tool_config())
        except EngineChoiceError as exc:
            # Sound, but it needs an engine to be named before it can run.
            if not exc.named:
                return {**answer, "warnings": [str(exc)]}
            return {**answer, "valid": False, "errors": [str(exc)]}
        except ToolConfigError as exc:
            raise ToolError(f"tool config: {exc}") from exc
        return answer

    def _plan(self, args: dict[str, Any]) -> dict[str, Any]:
        from tremor.cli import build_plan

        path = _str_arg(args, "file")
        try:
            exp = load_experiment(path)
            plan = build_plan(
                path,
                exp,
                str(self._approvals_dir),
                str(self._report_dir),
                config=load_tool_config(),
            )
        except (
            ExperimentLoadError,
            ValidationError,
            OSError,
            EngineChoiceError,
            ToolConfigError,
        ) as exc:
            raise ToolError(f"cannot plan {path}: {exc}") from exc
        plan.pop("probeHosts", None)
        probes = plan.get("probes")
        if isinstance(probes, list):
            plan["probes"] = [{"name": p["name"], "type": p["type"]} for p in probes]
        return plan

    def _stored(self) -> Snapshot:
        """The stored runs. An unreadable store is an error, never "there were no runs"."""
        seen = self.index.snapshot()
        if not self.index.loaded:
            # The index has logged why. That names the store, so the agent is not told.
            raise ToolError("the stored reports cannot be read; Tremor's log says why")
        return seen

    def _list_runs(self, args: dict[str, Any]) -> dict[str, Any]:
        known = _TOOL_SPECS["list_runs"]["inputSchema"]["properties"]
        unknown = sorted(set(args) - set(known))
        if unknown:
            raise ToolError(f"unknown argument {unknown[0]!r}; known: {', '.join(known)}")
        since, until = _time_arg(args, "since"), _time_arg(args, "until")
        if since is not None and until is not None and since > until:
            raise ToolError("since is later than until")
        limit = args.get("limit", DEFAULT_RUNS)
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise ToolError("argument 'limit' must be a whole number")
        if not 1 <= limit <= MAX_RUNS_LISTED:
            raise ToolError(f"argument 'limit' must be from 1 to {MAX_RUNS_LISTED}")
        wanted = {k: _str_arg(args, k) for k in ("experiment", "namespace", "outcome") if k in args}
        if wanted.get("outcome", OUTCOMES[0]) not in OUTCOMES:
            raise ToolError(f"argument 'outcome' must be one of {', '.join(OUTCOMES)}")
        seen = self._stored()
        found = [
            run
            for run in seen.runs
            if all(run[key] == value for key, value in wanted.items())
            and _overlaps(run, since, until)
        ]
        return {
            "runs": [_run_listing(run) for run in found[:limit]],
            "total": len(found),
            "unreadable": len(seen.skipped),
            "olderNotSearched": seen.not_shown,
            "stale": seen.error is not None,
        }

    def _list_findings(self, _: dict[str, Any]) -> dict[str, Any]:
        path = self._findings_dir / FINDINGS_FILE
        if not self._reports_only and path.is_file():
            data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            for finding in data.get("findings", []):
                finding.pop("context", None)
            return data
        if not self._reports_only and not self._report_dir.is_dir():
            return {"findings": [], "note": "no findings file; run tremor findings first"}
        seen = self._stored()
        return {
            "schemaVersion": FINDINGS_SCHEMA_VERSION,
            "findings": [
                {
                    **{k: v for k, v in finding.items() if k != "context"},
                    "cluster": _cluster_label(finding["cluster"]),
                }
                for finding in seen.findings
            ],
            "stale": seen.error is not None,
        }

    def _get_report(self, args: dict[str, Any]) -> dict[str, Any]:
        experiment = _str_arg(args, "experiment")
        run = _str_arg(args, "run")
        for part in (experiment, run):
            if not _SAFE_NAME.match(part):
                raise ToolError("experiment and run must be plain names, not paths")
        if self._source is not None:
            return self._report_from(self._source, f"{experiment}/{run}")
        path = self._report_dir / experiment / run / "report.json"
        if not path.is_file():
            raise ToolError(f"no report for {experiment}/{run}")
        if self._report_dir.resolve() not in path.resolve().parents:
            raise ToolError("report path escapes the report directory")
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return sanitise_report(data)

    @staticmethod
    def _report_from(source: ReportSource, run: str) -> dict[str, Any]:
        if not RUN_ID.fullmatch(run):
            raise ToolError(f"no report for {run}")
        try:
            return sanitise_report(parse_record(source.read(run, RECORD)))
        except (RecordError, SourceError) as exc:
            log.warning("cannot read %s: %s", run, exc)
            raise ToolError(f"no report for {run}, or it cannot be read") from exc

    def _run_approved(self, args: dict[str, Any]) -> dict[str, Any]:
        path = _str_arg(args, "file")
        context = _str_arg(args, "context")
        token = _str_arg(args, "token")
        try:
            check_allowlist(context, self._allowed, lambda: self._read_cluster_uid(context))
        except ContextNotAllowedError as exc:
            raise ToolError(str(exc)) from exc
        try:
            exp = load_experiment(path)
            require_approval(path, self._approvals_dir)
            consume_confirmation(token, path, context, self._confirm_dir, now=self._clock())
        except (ApprovalError, ConfirmError, ExperimentLoadError, OSError) as exc:
            raise ToolError(f"run refused: {exc}") from exc
        except ValidationError as exc:
            raise ToolError(f"run refused: {exc}") from exc
        argv = [
            sys.executable, "-m", "tremor.cli", "run", path,
            "--context", context,
            "--approved", "--yes",
            "--report-dir", str(self._report_dir),
            "--approvals-dir", str(self._approvals_dir),
            "--json",
        ]  # fmt: skip
        env = dict(os.environ, TREMOR_STARTED_BY="mcp")
        timeout = float(exp.duration_seconds) + RUN_TIMEOUT_MARGIN_SECONDS
        code, out = self._run(argv, env, timeout)
        lines = [line for line in out.splitlines() if line.strip()]
        summary: dict[str, Any] = {}
        if lines:
            try:
                parsed = json.loads(lines[-1])
                summary = parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                summary = {"raw": lines[-1][:500]}
        return {"exitCode": code, "summary": summary}

    def _request_github_run(self, args: dict[str, Any]) -> dict[str, Any]:
        if self._github is None:
            raise ToolError("GitHub-hosted runs are not configured")
        path = Path(_str_arg(args, "file"))
        context = _str_arg(args, "context")
        # By name only: the cluster may be out of reach from here. The workflow's tremor run
        # holds a pinned name to its cluster.
        if context not in allowed_names(self._allowed):
            raise ToolError(f"context {context!r} is not on the allowlist")
        root = self._experiments_dir.resolve()
        resolved = (path if path.is_absolute() else root / path).resolve()
        if root not in resolved.parents:
            raise ToolError("the file must be inside the experiments directory")
        try:
            exp = load_experiment(resolved)
            require_approval(resolved, self._approvals_dir)
            return self._github.request_run(
                experiment=exp.metadata.name,
                file=resolved.relative_to(root).as_posix(),
                context=context,
                file_hash=file_hash(resolved),
                requested_by="mcp",
            ).to_json()
        except (ApprovalError, ExperimentLoadError, GitHubRunError, OSError) as exc:
            raise ToolError(f"request refused: {exc}") from exc
        except ValidationError as exc:
            raise ToolError(f"request refused: {exc}") from exc

    def _get_github_run(self, args: dict[str, Any]) -> dict[str, Any]:
        if self._github is None:
            raise ToolError("GitHub-hosted runs are not configured")
        number = args.get("request")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise ToolError("argument 'request' must be a positive issue number")
        try:
            return self._github.read(number).to_json()
        except GitHubRunError as exc:
            raise ToolError(str(exc)) from exc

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


def negotiate_version(requested: Any) -> str:
    """Echo a supported version, otherwise offer the newest, as MCP's lifecycle requires."""
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return SUPPORTED_PROTOCOL_VERSIONS[0]


def _cluster_label(uid: str | None) -> str | None:
    """Tells runs of two clusters apart without giving out the cluster's UID."""
    return "c-" + hashlib.sha256(uid.encode()).hexdigest()[:12] if uid else None


def _run_listing(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "run": run["id"].split("/", 1)[1],
        **{key: run[key] for key in _RUN_FIELDS},
        "cluster": _cluster_label(run["cluster"]),
    }


def _time(value: str) -> datetime:
    """An ISO 8601 time. Python 3.10 does not read a ``Z``."""
    parsed = datetime.fromisoformat(re.sub(r"[zZ]$", "+00:00", value))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _time_arg(args: dict[str, Any], key: str) -> datetime | None:
    if key not in args:
        return None
    try:
        return _time(_str_arg(args, key))
    except ValueError as exc:
        raise ToolError(
            f"argument {key!r} must be an ISO 8601 time, such as 2026-01-31T14:00:00Z"
        ) from exc


def _overlaps(run: dict[str, Any], since: datetime | None, until: datetime | None) -> bool:
    """Whether the run was going between the two. When its times are unclear, it was."""
    try:
        if until is not None and _time(run["startedAt"]) > until:
            return False
        if since is not None and run["outcome"] != "in-progress":
            return _time(run["finishedAt"]) >= since
    except ValueError:
        pass
    return True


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
