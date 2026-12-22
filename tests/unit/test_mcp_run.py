from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.approval import write_approval
from tremor.cluster import ClusterIdentityError
from tremor.confirm import ConfirmError, consume_confirmation, create_confirmation
from tremor.mcp_server import MCPServer
from tremor.toolconfig import AllowedCluster

NOW = datetime(2026, 12, 19, 22, 30, tzinfo=timezone.utc)
CONTEXT = "kind-tremor"


class FakeRun:
    """Records the subprocess call the run tool would make, and returns a summary."""

    def __init__(self, code: int = 0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.code = code

    def __call__(self, argv: list[str], env: dict[str, str], timeout: float) -> tuple[int, str]:
        self.calls.append({"argv": argv, "env": env, "timeout": timeout})
        summary = {"experiment": "demo-survives-pod-loss", "status": "completed", "verdict": "held"}
        return self.code, json.dumps(summary)


@pytest.fixture
def dirs(tmp_path: Path) -> dict[str, Path]:
    found = {
        "reports": tmp_path / "reports",
        "findings": tmp_path / "tremor-findings",
        "approvals": tmp_path / "tremor-approvals",
        "confirm": tmp_path / "confirm",
        "experiments": tmp_path,
    }
    return found


@pytest.fixture
def runner() -> FakeRun:
    return FakeRun()


def _server(dirs: dict[str, Path], runner: FakeRun, allowed: list[str] | None = None) -> MCPServer:
    return MCPServer(
        report_dir=dirs["reports"],
        findings_dir=dirs["findings"],
        approvals_dir=dirs["approvals"],
        experiments_dir=dirs["experiments"],
        confirm_dir=dirs["confirm"],
        allowed_contexts=allowed if allowed is not None else [CONTEXT],
        run_cmd=runner,
        clock=lambda: NOW,
    )


def _call(server: MCPServer, args: dict[str, Any]) -> dict[str, Any]:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "run_approved", "arguments": args},
        }
    )
    assert response is not None
    result = response["result"]
    payload: dict[str, Any] = json.loads(result["content"][0]["text"])
    payload["_isError"] = result["isError"]
    return payload


def _prepared(dirs: dict[str, Path], experiment_file: Path, context: str = CONTEXT) -> str:
    write_approval(experiment_file, dirs["approvals"], approved_by="Simon")
    return create_confirmation(
        experiment_file, context, dirs["confirm"], now=NOW, ttl=timedelta(minutes=10)
    )


def test_run_tool_is_listed_as_not_read_only_and_there_is_no_abort(
    dirs: dict[str, Path], runner: FakeRun
) -> None:
    server = _server(dirs, runner)
    tools = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert tools is not None
    by_name = {t["name"]: t for t in tools["result"]["tools"]}

    assert by_name["run_approved"]["annotations"]["readOnlyHint"] is False
    assert by_name["run_approved"]["annotations"]["destructiveHint"] is True
    assert not any("abort" in name for name in by_name)


def test_refuses_a_context_that_is_not_allowlisted(
    dirs: dict[str, Path], runner: FakeRun, experiment_file: Path
) -> None:
    token = _prepared(dirs, experiment_file, context="prod-eu")

    out = _call(
        _server(dirs, runner), {"file": str(experiment_file), "context": "prod-eu", "token": token}
    )

    assert out["_isError"] is True
    assert runner.calls == []


def test_refuses_without_an_approval(
    dirs: dict[str, Path], runner: FakeRun, experiment_file: Path
) -> None:
    token = create_confirmation(
        experiment_file, CONTEXT, dirs["confirm"], now=NOW, ttl=timedelta(minutes=10)
    )

    out = _call(
        _server(dirs, runner), {"file": str(experiment_file), "context": CONTEXT, "token": token}
    )

    assert out["_isError"] is True
    assert runner.calls == []


@pytest.mark.parametrize("token", ["", "not-a-token", "x" * 43])
def test_refuses_a_missing_or_wrong_token(
    dirs: dict[str, Path], runner: FakeRun, experiment_file: Path, token: str
) -> None:
    _prepared(dirs, experiment_file)

    out = _call(
        _server(dirs, runner), {"file": str(experiment_file), "context": CONTEXT, "token": token}
    )

    assert out["_isError"] is True
    assert runner.calls == []


def test_valid_confirmation_runs_the_cli_path_once(
    dirs: dict[str, Path], runner: FakeRun, experiment_file: Path
) -> None:
    token = _prepared(dirs, experiment_file)

    out = _call(
        _server(dirs, runner), {"file": str(experiment_file), "context": CONTEXT, "token": token}
    )

    assert out["_isError"] is False
    assert out["exitCode"] == 0
    assert out["summary"]["verdict"] == "held"
    (call,) = runner.calls
    assert call["argv"][1:4] == ["-m", "tremor.cli", "run"]
    assert "--approved" in call["argv"]
    assert "--yes" in call["argv"]
    assert call["argv"][call["argv"].index("--context") + 1] == CONTEXT
    assert call["env"]["TREMOR_STARTED_BY"] == "mcp"
    assert call["timeout"] > 0


def test_token_is_single_use(dirs: dict[str, Path], runner: FakeRun, experiment_file: Path) -> None:
    token = _prepared(dirs, experiment_file)
    server = _server(dirs, runner)
    args = {"file": str(experiment_file), "context": CONTEXT, "token": token}

    first = _call(server, args)
    second = _call(server, args)

    assert first["_isError"] is False
    assert second["_isError"] is True
    assert len(runner.calls) == 1


def test_token_expires(dirs: dict[str, Path], runner: FakeRun, experiment_file: Path) -> None:
    token = _prepared(dirs, experiment_file)
    late = MCPServer(
        report_dir=dirs["reports"],
        findings_dir=dirs["findings"],
        approvals_dir=dirs["approvals"],
        experiments_dir=dirs["experiments"],
        confirm_dir=dirs["confirm"],
        allowed_contexts=[CONTEXT],
        run_cmd=runner,
        clock=lambda: NOW + timedelta(minutes=11),
    )

    out = _call(late, {"file": str(experiment_file), "context": CONTEXT, "token": token})

    assert out["_isError"] is True
    assert runner.calls == []


def test_token_is_not_stored_in_plain_text(dirs: dict[str, Path], experiment_file: Path) -> None:
    token = _prepared(dirs, experiment_file)

    stored = "".join(p.read_text(encoding="utf-8") for p in dirs["confirm"].glob("*.json"))

    assert token not in stored


def test_changed_file_invalidates_the_confirmation(
    dirs: dict[str, Path], runner: FakeRun, experiment_file: Path
) -> None:
    token = _prepared(dirs, experiment_file)
    experiment_file.write_text(
        experiment_file.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8"
    )

    out = _call(
        _server(dirs, runner), {"file": str(experiment_file), "context": CONTEXT, "token": token}
    )

    assert out["_isError"] is True
    assert runner.calls == []


def test_consume_rejects_wrong_context(dirs: dict[str, Path], experiment_file: Path) -> None:
    token = create_confirmation(
        experiment_file, CONTEXT, dirs["confirm"], now=NOW, ttl=timedelta(minutes=10)
    )

    with pytest.raises(ConfirmError):
        consume_confirmation(token, experiment_file, "other", dirs["confirm"], now=NOW)


def test_cli_confirm_prints_a_token_once(
    dirs: dict[str, Path], experiment_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_approval(experiment_file, dirs["approvals"], approved_by="Simon")

    code = cli.main(
        [
            "confirm",
            str(experiment_file),
            "--context",
            CONTEXT,
            "--confirm-dir",
            str(dirs["confirm"]),
            "--approvals-dir",
            str(dirs["approvals"]),
        ]
    )

    assert code == 0
    token = capsys.readouterr().out.split()[0]
    assert len(token) >= 40
    assert token not in "".join(
        p.read_text(encoding="utf-8") for p in dirs["confirm"].glob("*.json")
    )


UID = "3f1c2a34-9b1d-4a53-8a70-0f6f3d1f6f10"
OTHER = "aaaaaaaa-0000-4000-8000-000000000001"


@pytest.mark.parametrize("name", [None, CONTEXT])
@pytest.mark.parametrize(("actual", "runs"), [(UID, 1), (OTHER, 0), (None, 0)])
def test_an_entry_with_a_cluster_uid_must_match_the_cluster(
    dirs: dict[str, Path],
    runner: FakeRun,
    experiment_file: Path,
    name: str | None,
    actual: str | None,
    runs: int,
) -> None:
    def read(context: str | None) -> str:
        assert context == CONTEXT
        if actual is None:
            raise ClusterIdentityError("403 Forbidden")
        return actual

    token = _prepared(dirs, experiment_file)
    server = MCPServer(
        report_dir=dirs["reports"],
        findings_dir=dirs["findings"],
        approvals_dir=dirs["approvals"],
        experiments_dir=dirs["experiments"],
        confirm_dir=dirs["confirm"],
        allowed_contexts=[AllowedCluster(name=name, cluster_uid=UID)],
        read_cluster_uid=read,
        run_cmd=runner,
        clock=lambda: NOW,
    )

    out = _call(server, {"file": str(experiment_file), "context": CONTEXT, "token": token})

    assert out["_isError"] is (runs == 0)
    assert len(runner.calls) == runs
