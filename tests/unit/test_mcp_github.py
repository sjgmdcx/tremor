"""MCP tools for GitHub-hosted runs. The agent asks; a person approves in GitHub."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit.fake_github_runs import REPO, WORKFLOW, FakeGitHubRuns
from tremor.approval import file_hash, write_approval
from tremor.github_runs import GitHubRunConfig, GitHubRuns
from tremor.mcp_server import GITHUB_TOOLS, MCPServer
from tremor.toolconfig import AllowedCluster

CONTEXT = "kind-tremor"


@pytest.fixture
def gh() -> FakeGitHubRuns:
    return FakeGitHubRuns()


def _server(
    tmp_path: Path, gh: FakeGitHubRuns | None, allowed: list[str] | None = None
) -> MCPServer:
    runs = (
        GitHubRuns(GitHubRunConfig(repo=REPO, workflow=WORKFLOW), "token", transport=gh)
        if gh is not None
        else None
    )
    return MCPServer(
        report_dir=tmp_path / "reports",
        findings_dir=tmp_path / "tremor-findings",
        approvals_dir=tmp_path / "tremor-approvals",
        experiments_dir=tmp_path,
        confirm_dir=tmp_path / "confirm",
        allowed_contexts=allowed if allowed is not None else [CONTEXT],
        run_cmd=lambda argv, env, timeout: (0, "{}"),
        github_runs=runs,
    )


def _tools(server: MCPServer) -> dict[str, dict[str, Any]]:
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response is not None
    return {t["name"]: t for t in response["result"]["tools"]}


def _call(server: MCPServer, name: str, args: dict[str, Any]) -> dict[str, Any]:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
    )
    assert response is not None
    result = response["result"]
    payload: dict[str, Any] = json.loads(result["content"][0]["text"])
    payload["_isError"] = result["isError"]
    return payload


def test_github_tools_are_hidden_unless_configured(tmp_path: Path) -> None:
    names = set(_tools(_server(tmp_path, None)))

    assert not names & set(GITHUB_TOOLS)


def test_github_tools_are_listed_with_honest_annotations(
    tmp_path: Path, gh: FakeGitHubRuns
) -> None:
    tools = _tools(_server(tmp_path, gh))

    assert set(GITHUB_TOOLS) <= set(tools)
    assert tools["request_github_run"]["annotations"]["readOnlyHint"] is False
    assert tools["request_github_run"]["annotations"]["destructiveHint"] is True
    assert tools["get_github_run"]["annotations"]["readOnlyHint"] is True
    for name in tools:
        assert "abort" not in name
        assert "cancel" not in name
        assert not name.startswith("approve")


def test_request_needs_an_allowlisted_context(
    tmp_path: Path, gh: FakeGitHubRuns, experiment_file: Path
) -> None:
    write_approval(experiment_file, tmp_path / "tremor-approvals", approved_by="Simon")

    out = _call(
        _server(tmp_path, gh),
        "request_github_run",
        {"file": str(experiment_file), "context": "prod-eu"},
    )

    assert out["_isError"] is True
    assert gh.requests == []


def test_request_needs_an_approval_for_the_current_bytes(
    tmp_path: Path, gh: FakeGitHubRuns, experiment_file: Path
) -> None:
    out = _call(
        _server(tmp_path, gh),
        "request_github_run",
        {"file": str(experiment_file), "context": CONTEXT},
    )

    assert out["_isError"] is True
    assert gh.requests == []


def test_request_refuses_a_file_outside_the_experiments_dir(
    tmp_path: Path, gh: FakeGitHubRuns, valid_yaml: str
) -> None:
    outside = tmp_path.parent / "outside.yaml"
    outside.write_text(valid_yaml, encoding="utf-8")
    write_approval(outside, tmp_path / "tremor-approvals", approved_by="Simon")

    out = _call(
        _server(tmp_path, gh), "request_github_run", {"file": str(outside), "context": CONTEXT}
    )

    assert out["_isError"] is True
    assert gh.requests == []


def test_request_sends_the_repo_relative_path_and_hash(
    tmp_path: Path, gh: FakeGitHubRuns, experiment_file: Path
) -> None:
    write_approval(experiment_file, tmp_path / "tremor-approvals", approved_by="Simon")

    out = _call(
        _server(tmp_path, gh),
        "request_github_run",
        {"file": str(experiment_file), "context": CONTEXT},
    )

    assert out["_isError"] is False
    assert out["state"] == "awaiting-approval"
    assert out["runUrl"].startswith(f"https://github.com/{REPO}/actions/runs/")
    (dispatch,) = gh.dispatches
    assert dispatch["inputs"]["file"] == experiment_file.name
    assert dispatch["inputs"]["file_hash"] == file_hash(experiment_file)
    assert "token" not in json.dumps(dispatch)


def test_get_reports_state_and_reviewer(
    tmp_path: Path, gh: FakeGitHubRuns, experiment_file: Path
) -> None:
    write_approval(experiment_file, tmp_path / "tremor-approvals", approved_by="Simon")
    server = _server(tmp_path, gh)
    request = _call(
        server, "request_github_run", {"file": str(experiment_file), "context": CONTEXT}
    )
    gh.review(request["runId"], "rejected", "sam")
    gh.set_run(request["runId"], "completed", "failure")

    out = _call(server, "get_github_run", {"request": request["request"]})

    assert out["_isError"] is False
    assert out["state"] == "rejected"
    assert out["rejectedBy"] == ["sam"]


def test_get_needs_a_number(tmp_path: Path, gh: FakeGitHubRuns) -> None:
    out = _call(_server(tmp_path, gh), "get_github_run", {"request": "1; rm -rf"})

    assert out["_isError"] is True


def test_a_read_only_server_hides_and_refuses_the_request_tool(
    tmp_path: Path, gh: FakeGitHubRuns, experiment_file: Path
) -> None:
    runs = GitHubRuns(GitHubRunConfig(repo=REPO, workflow=WORKFLOW), "token", transport=gh)
    server = MCPServer(
        report_dir=tmp_path / "reports",
        findings_dir=tmp_path / "tremor-findings",
        approvals_dir=tmp_path / "tremor-approvals",
        experiments_dir=tmp_path,
        allowed_contexts=[CONTEXT],
        github_runs=runs,
        read_only=True,
    )
    write_approval(experiment_file, tmp_path / "tremor-approvals", approved_by="Simon")

    assert "request_github_run" not in _tools(server)
    out = _call(server, "request_github_run", {"file": str(experiment_file), "context": CONTEXT})
    assert out["_isError"] is True
    assert gh.requests == []


@pytest.mark.parametrize(("name", "asked"), [(CONTEXT, True), (None, False)])
def test_a_request_matches_pinned_entries_by_name_only(
    tmp_path: Path, gh: FakeGitHubRuns, experiment_file: Path, name: str | None, asked: bool
) -> None:
    """The agent's machine need not reach the cluster. The workflow's run checks the pin."""
    write_approval(experiment_file, tmp_path / "tremor-approvals", approved_by="Simon")
    entry = AllowedCluster(name=name, cluster_uid="3f1c2a34-9b1d-4a53-8a70-0f6f3d1f6f10")
    server = MCPServer(
        report_dir=tmp_path / "reports",
        findings_dir=tmp_path / "tremor-findings",
        approvals_dir=tmp_path / "tremor-approvals",
        experiments_dir=tmp_path,
        allowed_contexts=[entry],
        read_cluster_uid=lambda context: pytest.fail("the cluster was contacted"),
        github_runs=GitHubRuns(
            GitHubRunConfig(repo=REPO, workflow=WORKFLOW), "token", transport=gh
        ),
    )

    out = _call(server, "request_github_run", {"file": str(experiment_file), "context": CONTEXT})

    assert out["_isError"] is not asked
