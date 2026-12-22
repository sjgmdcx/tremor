"""`tremor github-run`: the steps the example workflow calls. Fake GitHub only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit.fake_github_runs import REPO, WORKFLOW, FakeGitHubRuns
from tremor import cli, github_runs
from tremor.approval import file_hash
from tremor.github_runs import GitHubRunConfig, GitHubRuns, parse_request

CONTEXT = "kind-tremor"


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeGitHubRuns:
    # The workflow runs from the repository root and passes the relative path.
    monkeypatch.chdir(tmp_path)
    fake = FakeGitHubRuns()
    monkeypatch.setattr(github_runs, "_default_transport", fake)
    monkeypatch.setenv("TREMOR_GITHUB_TOKEN", "token")
    return fake


def _requested(gh: FakeGitHubRuns, experiment_file: Path) -> int:
    runs = GitHubRuns(GitHubRunConfig(repo=REPO, workflow=WORKFLOW), "token", transport=gh)
    req = runs.request_run(
        experiment="demo",
        file=experiment_file.name,
        context=CONTEXT,
        file_hash=file_hash(experiment_file),
        requested_by="mcp",
    )
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")
    return req.number


def _start_argv(number: int, experiment_file: Path, digest: str) -> list[str]:
    return [
        "github-run", "start",
        "--repo", REPO,
        "--request", str(number),
        "--run-id", "9001",
        "--file", experiment_file.name,
        "--context", CONTEXT,
        "--file-hash", digest,
        "--allow-context", CONTEXT,
    ]  # fmt: skip


def test_start_checks_the_checked_out_bytes(gh: FakeGitHubRuns, experiment_file: Path) -> None:
    number = _requested(gh, experiment_file)
    digest = file_hash(experiment_file)
    experiment_file.write_text(experiment_file.read_text() + "\n# edited\n", encoding="utf-8")

    code = cli.main(_start_argv(number, experiment_file, digest))

    assert code == cli.EXIT_RUN_FAILED
    assert parse_request(gh.issues[number]["body"])["state"] == "awaiting-approval"  # type: ignore[index]


def test_start_then_finish(gh: FakeGitHubRuns, experiment_file: Path, tmp_path: Path) -> None:
    number = _requested(gh, experiment_file)
    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps({"status": "completed", "verdict": "held"}), encoding="utf-8")

    assert cli.main(_start_argv(number, experiment_file, file_hash(experiment_file))) == 0
    code = cli.main(
        [
            "github-run",
            "finish",
            "--repo",
            REPO,
            "--request",
            str(number),
            "--run-id",
            "9001",
            "--summary",
            str(summary),
        ]
    )

    assert code == 0
    assert parse_request(gh.issues[number]["body"])["state"] == "held"  # type: ignore[index]


def test_allowed_contexts_can_come_from_the_environment(
    gh: FakeGitHubRuns, experiment_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = _requested(gh, experiment_file)
    monkeypatch.setenv("TREMOR_ALLOWED_CONTEXTS", f"other, {CONTEXT}")
    argv = _start_argv(number, experiment_file, file_hash(experiment_file))[:-2]

    assert cli.main(argv) == 0


def test_finish_with_a_missing_summary_records_failed(
    gh: FakeGitHubRuns, experiment_file: Path, tmp_path: Path
) -> None:
    number = _requested(gh, experiment_file)

    code = cli.main(
        [
            "github-run",
            "finish",
            "--repo",
            REPO,
            "--request",
            str(number),
            "--run-id",
            "9001",
            "--summary",
            str(tmp_path / "missing.json"),
        ]
    )

    assert code == 0
    assert parse_request(gh.issues[number]["body"])["state"] == "failed"  # type: ignore[index]


def test_show_prints_json(
    gh: FakeGitHubRuns, experiment_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    number = _requested(gh, experiment_file)

    code = cli.main(["github-run", "show", "--repo", REPO, "--request", str(number)])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["state"] == "awaiting-approval"


def test_needs_a_token(
    gh: FakeGitHubRuns, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TREMOR_GITHUB_TOKEN")

    code = cli.main(["github-run", "show", "--repo", REPO, "--request", "1"])

    assert code == cli.EXIT_USAGE
    assert "TREMOR_GITHUB_TOKEN" in capsys.readouterr().err


def test_mcp_refuses_github_runs_without_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(f"githubRuns: {{repo: {REPO}}}\n", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(config))
    monkeypatch.delenv("TREMOR_GITHUB_TOKEN", raising=False)

    code = cli.main(["mcp"])

    assert code == cli.EXIT_USAGE
    assert "TREMOR_GITHUB_TOKEN" in capsys.readouterr().err


def test_label_start_writes_file_and_context_for_later_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, experiment_file: Path
) -> None:
    from tests.unit.fake_github_runs import FakeLabelGate
    from tremor.github_runs import APPROVE_LABEL

    monkeypatch.chdir(tmp_path)
    fake = FakeLabelGate()
    monkeypatch.setattr(github_runs, "_default_transport", fake)
    monkeypatch.setenv("TREMOR_GITHUB_TOKEN", "token")
    monkeypatch.setenv("TREMOR_APPROVERS", "dana, sam")
    monkeypatch.setenv("TREMOR_ALLOWED_CONTEXTS", CONTEXT)
    runs = GitHubRuns(
        GitHubRunConfig(repo=REPO, workflow=WORKFLOW, gate="label"), "token", transport=fake
    )
    number = runs.request_run(
        experiment="demo",
        file=experiment_file.name,
        context=CONTEXT,
        file_hash=file_hash(experiment_file),
        requested_by="mcp",
    ).number
    fake.add_label(number, APPROVE_LABEL, "sam")
    output = tmp_path / "github-output"

    code = cli.main(
        [
            "github-run",
            "start",
            "--gate",
            "label",
            "--repo",
            REPO,
            "--request",
            str(number),
            "--run-id",
            "4242",
            "--approver",
            "sam",
            "--github-output",
            str(output),
        ]
    )

    assert code == 0
    assert output.read_text().splitlines() == [
        f"file={experiment_file.name}",
        f"context={CONTEXT}",
    ]


def _tool_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    path = tmp_path / "tool-config.yaml"
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(path))


def test_allowed_contexts_fall_back_to_the_tool_config(
    gh: FakeGitHubRuns, experiment_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    number = _requested(gh, experiment_file)
    monkeypatch.delenv("TREMOR_ALLOWED_CONTEXTS", raising=False)
    _tool_config(tmp_path, monkeypatch, f"allowedContexts: [{CONTEXT}]\n")
    argv = _start_argv(number, experiment_file, file_hash(experiment_file))[:-2]

    assert cli.main(argv) == 0


def test_label_gate_approvers_fall_back_to_the_tool_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, experiment_file: Path
) -> None:
    from tests.unit.fake_github_runs import FakeLabelGate
    from tremor.github_runs import APPROVE_LABEL

    monkeypatch.chdir(tmp_path)
    fake = FakeLabelGate()
    monkeypatch.setattr(github_runs, "_default_transport", fake)
    monkeypatch.setenv("TREMOR_GITHUB_TOKEN", "token")
    monkeypatch.delenv("TREMOR_APPROVERS", raising=False)
    monkeypatch.delenv("TREMOR_ALLOWED_CONTEXTS", raising=False)
    _tool_config(
        tmp_path, monkeypatch, f"allowedContexts: [{CONTEXT}]\napprovals:\n  approvers: [sam]\n"
    )
    runs = GitHubRuns(
        GitHubRunConfig(repo=REPO, workflow=WORKFLOW, gate="label"), "token", transport=fake
    )
    number = runs.request_run(
        experiment="demo",
        file=experiment_file.name,
        context=CONTEXT,
        file_hash=file_hash(experiment_file),
        requested_by="mcp",
    ).number
    fake.add_label(number, APPROVE_LABEL, "sam")

    code = cli.main(
        [
            "github-run", "start", "--gate", "label",
            "--repo", REPO,
            "--request", str(number),
            "--run-id", "4242",
            "--approver", "sam",
        ]
    )  # fmt: skip

    assert code == 0


@pytest.mark.parametrize(("name", "code"), [(CONTEXT, 0), (None, 1)])
def test_the_start_step_matches_pinned_entries_by_name(
    gh: FakeGitHubRuns,
    experiment_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    name: str | None,
    code: int,
) -> None:
    """It runs before the kubeconfig exists. tremor run checks the pin afterwards."""
    number = _requested(gh, experiment_file)
    monkeypatch.delenv("TREMOR_ALLOWED_CONTEXTS", raising=False)
    named = f"name: {name}, " if name else ""
    uid = "3f1c2a34-9b1d-4a53-8a70-0f6f3d1f6f10"
    _tool_config(tmp_path, monkeypatch, f"allowedContexts: [{{{named}clusterUid: {uid}}}]\n")
    argv = _start_argv(number, experiment_file, file_hash(experiment_file))[:-2]

    assert cli.main(argv) == code
