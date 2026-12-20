"""GitHub-hosted runs: a request issue, a dispatched workflow and a protected environment.

All tests use the in-memory fake. Nothing here talks to GitHub.
"""

from __future__ import annotations

import pytest

from tests.unit.fake_github_runs import (
    PROJECT_NUMBER,
    PROJECT_OWNER,
    REPO,
    WORKFLOW,
    FakeGitHubRuns,
)
from tremor.github_runs import (
    GitHubRunConfig,
    GitHubRunError,
    GitHubRuns,
    ProjectConfig,
    RequestState,
    parse_request,
)

HASH = "sha256:" + "a" * 64
FILE = "experiments/demo.tremor.yaml"
CONTEXT = "kind-tremor"


def _config(project: bool = True) -> GitHubRunConfig:
    return GitHubRunConfig(
        repo=REPO,
        workflow=WORKFLOW,
        ref="main",
        project=ProjectConfig(owner=PROJECT_OWNER, number=PROJECT_NUMBER, owner_type="org")
        if project
        else None,
    )


@pytest.fixture
def gh() -> FakeGitHubRuns:
    return FakeGitHubRuns()


def _runs(gh: FakeGitHubRuns, project: bool = True) -> GitHubRuns:
    return GitHubRuns(_config(project), "token", transport=gh)


def _request(runs: GitHubRuns) -> int:
    req = runs.request_run(
        experiment="demo", file=FILE, context=CONTEXT, file_hash=HASH, requested_by="mcp"
    )
    return req.number


def _start(runs: GitHubRuns, gh: FakeGitHubRuns, number: int, **over: object) -> None:
    args: dict[str, object] = {
        "run_id": next(iter(gh.runs)),
        "file": FILE,
        "context": CONTEXT,
        "file_hash": HASH,
        "allowed_contexts": [CONTEXT],
    }
    args.update(over)
    runs.start(number, **args)  # type: ignore[arg-type]


# Requesting a run


def test_request_opens_an_issue_dispatches_the_workflow_and_waits(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)

    req = runs.request_run(
        experiment="demo", file=FILE, context=CONTEXT, file_hash=HASH, requested_by="mcp"
    )

    assert req.state is RequestState.AWAITING_APPROVAL
    assert req.run_id == 9001
    assert req.run_url == f"https://github.com/{REPO}/actions/runs/9001"
    (dispatch,) = gh.dispatches
    assert dispatch["ref"] == "main"
    assert dispatch["return_run_details"] is True
    assert dispatch["inputs"] == {
        "file": FILE,
        "context": CONTEXT,
        "file_hash": HASH,
        "request": str(req.number),
    }
    issue = gh.issues[req.number]
    assert "tremor-run/awaiting-approval" in {label["name"] for label in issue["labels"]}
    assert req.run_url in issue["body"]
    assert gh.item_status(req.number) == "Awaiting approval"
    assert gh.hosts == {"api.github.com"}


def test_request_records_its_binding_in_the_issue(gh: FakeGitHubRuns) -> None:
    number = _request(_runs(gh))

    marker = parse_request(gh.issues[number]["body"])

    assert marker is not None
    assert marker["file"] == FILE
    assert marker["context"] == CONTEXT
    assert marker["fileHash"] == HASH
    assert marker["runId"] == 9001
    assert marker["state"] == "awaiting-approval"


def test_request_refuses_a_public_repository(gh: FakeGitHubRuns) -> None:
    gh.private = False

    with pytest.raises(GitHubRunError, match="public"):
        _request(_runs(gh))

    assert gh.issues == {}
    assert gh.dispatches == []


@pytest.mark.parametrize(
    "path",
    ["../secrets.yaml", "/etc/passwd", "-x.yaml", "a b.yaml", "a;b.yaml", "a/../b.yaml", ""],
)
def test_request_refuses_unsafe_file_paths(gh: FakeGitHubRuns, path: str) -> None:
    with pytest.raises(GitHubRunError, match="path"):
        _runs(gh).request_run(
            experiment="demo", file=path, context=CONTEXT, file_hash=HASH, requested_by="mcp"
        )

    assert gh.requests == []


def test_request_refuses_a_malformed_hash(gh: FakeGitHubRuns) -> None:
    with pytest.raises(GitHubRunError, match="hash"):
        _runs(gh).request_run(
            experiment="demo", file=FILE, context=CONTEXT, file_hash="abc", requested_by="mcp"
        )


def test_failed_dispatch_closes_the_request_as_failed(gh: FakeGitHubRuns) -> None:
    gh.fail_dispatch = True

    with pytest.raises(GitHubRunError, match="dispatch"):
        _request(_runs(gh))

    (issue,) = gh.issues.values()
    assert issue["state"] == "closed"
    assert issue["state_reason"] == "not_planned"
    assert parse_request(issue["body"])["state"] == "failed"  # type: ignore[index]


def test_dispatch_without_a_run_id_is_refused(gh: FakeGitHubRuns) -> None:
    gh.dispatch_details = False

    with pytest.raises(GitHubRunError, match="run id"):
        _request(_runs(gh))

    (issue,) = gh.issues.values()
    assert issue["state"] == "closed"


def test_a_missing_project_option_stops_before_dispatch(gh: FakeGitHubRuns) -> None:
    gh.status_options.remove("Awaiting approval")

    with pytest.raises(GitHubRunError, match="Awaiting approval"):
        _request(_runs(gh))

    assert gh.dispatches == []
    (issue,) = gh.issues.values()
    assert issue["state"] == "closed"


def test_project_is_optional(gh: FakeGitHubRuns) -> None:
    _request(_runs(gh, project=False))

    assert gh.project_items == {}
    assert not any("projectsV2" in path for _, path in gh.requests)


# Reading back


def test_read_while_waiting_names_the_environment(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)

    req = runs.read(number)

    assert req.state is RequestState.AWAITING_APPROVAL
    assert req.waiting_on == ["tremor-chaos"]


def test_a_rejected_review_closes_the_request(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "rejected", "sam")
    gh.set_run(9001, "completed", "failure")

    req = runs.read(number)

    assert req.state is RequestState.REJECTED
    assert req.rejected_by == ["sam"]
    assert gh.issues[number]["state_reason"] == "not_planned"
    assert gh.item_status(number) == "Rejected"


def test_read_refuses_an_issue_that_is_not_a_request(gh: FakeGitHubRuns) -> None:
    gh.issues[42] = {
        "id": 1,
        "number": 42,
        "title": "x",
        "body": "just an issue",
        "labels": [],
        "state": "open",
        "html_url": "u",
    }

    with pytest.raises(GitHubRunError, match="not a Tremor run request"):
        _runs(gh).read(42)


def test_cancelled_while_running_warns_that_restore_may_be_incomplete(
    gh: FakeGitHubRuns,
) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")
    _start(runs, gh, number)
    gh.set_run(9001, "completed", "cancelled")

    req = runs.read(number)

    assert req.state is RequestState.CANCELLED
    assert req.note is not None
    assert "restore" in req.note


def test_a_run_that_ended_without_a_result_is_failed(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")
    _start(runs, gh, number)
    gh.set_run(9001, "completed", "failure")

    assert runs.read(number).state is RequestState.FAILED


# The workflow's start step


def test_start_marks_running_and_names_the_approver(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")

    _start(runs, gh, number)
    req = runs.read(number)

    assert req.state is RequestState.RUNNING
    assert req.approved_by == ["sam"]
    assert gh.item_status(number) == "Running"
    assert any("sam" in c for c in gh.comments[number])


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"run_id": 1234}, "run"),
        ({"file_hash": "sha256:" + "b" * 64}, "hash"),
        ({"context": "prod-eu"}, "context"),
        ({"file": "experiments/other.tremor.yaml"}, "file"),
        ({"allowed_contexts": []}, "allow"),
    ],
)
def test_start_refuses_anything_that_does_not_match_the_request(
    gh: FakeGitHubRuns, override: dict[str, object], reason: str
) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")

    with pytest.raises(GitHubRunError, match=reason):
        _start(runs, gh, number, **override)

    assert parse_request(gh.issues[number]["body"])["state"] == "awaiting-approval"  # type: ignore[index]


def test_start_refuses_without_an_approving_review(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.set_run(9001, "in_progress")

    with pytest.raises(GitHubRunError, match="approv"):
        _start(runs, gh, number)


def test_a_request_starts_only_once(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")
    _start(runs, gh, number)

    with pytest.raises(GitHubRunError, match="already"):
        _start(runs, gh, number)


# The workflow's finish step


@pytest.mark.parametrize(
    ("summary", "state", "option"),
    [
        ({"status": "completed", "verdict": "held", "exitCode": 0}, RequestState.HELD, "Held"),
        (
            {"status": "completed", "verdict": "refuted", "exitCode": 1},
            RequestState.REFUTED,
            "Refuted",
        ),
        (
            {"status": "aborted", "verdict": "refuted", "exitCode": 1},
            RequestState.ABORTED,
            "Aborted",
        ),
        ({"status": "failed", "verdict": "inconclusive"}, RequestState.FAILED, "Failed"),
        (None, RequestState.FAILED, "Failed"),
    ],
)
def test_finish_records_the_outcome(
    gh: FakeGitHubRuns,
    summary: dict[str, object] | None,
    state: RequestState,
    option: str,
) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")
    _start(runs, gh, number)

    req = runs.finish(number, run_id=9001, summary=summary)

    assert req.state is state
    assert gh.item_status(number) == option
    assert gh.issues[number]["state"] == "closed"


def test_finish_comment_leaves_out_internal_fields(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")
    _start(runs, gh, number)

    runs.finish(
        number,
        run_id=9001,
        summary={
            "status": "aborted",
            "verdict": "refuted",
            "abortReason": "probe http://10.0.0.7/healthz failed",
            "error": "secret detail",
            "reportJson": "/home/runner/tremor-reports/x/report.json",
        },
    )

    text = "\n".join(gh.comments[number])
    assert "10.0.0.7" not in text
    assert "secret detail" not in text
    assert "/home/runner" not in text
    assert "aborted" in text


def test_finish_after_a_refused_start_records_failed(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")
    with pytest.raises(GitHubRunError):
        _start(runs, gh, number, file_hash="sha256:" + "b" * 64)

    req = runs.finish(number, run_id=9001, summary=None)

    assert req.state is RequestState.FAILED


def test_finish_never_changes_a_final_state(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.review(9001, "approved", "sam")
    gh.set_run(9001, "in_progress")
    _start(runs, gh, number)
    runs.finish(number, run_id=9001, summary={"status": "completed", "verdict": "held"})

    req = runs.finish(number, run_id=9001, summary={"status": "completed", "verdict": "refuted"})

    assert req.state is RequestState.HELD


def test_finish_refuses_a_different_run(gh: FakeGitHubRuns) -> None:
    runs = _runs(gh)
    number = _request(runs)

    with pytest.raises(GitHubRunError, match="run"):
        runs.finish(number, run_id=1, summary=None)
