"""The label gate: a named approver adds a label to the request issue.

Works on every GitHub plan, unlike required environment reviewers in private
repositories. All tests use the in-memory fake.
"""

from __future__ import annotations

import pytest

from tests.unit.fake_github_runs import REPO, WORKFLOW, FakeLabelGate
from tremor.github_runs import (
    APPROVE_LABEL,
    GitHubRunConfig,
    GitHubRunError,
    GitHubRuns,
    RequestState,
    parse_request,
)

HASH = "sha256:" + "a" * 64
FILE = "experiments/demo.tremor.yaml"
CONTEXT = "kind-tremor"
RUN = 4242


@pytest.fixture
def gh() -> FakeLabelGate:
    fake = FakeLabelGate()
    # The run the label event started, as GitHub would report it.
    fake.runs[RUN] = {
        "id": RUN,
        "status": "in_progress",
        "conclusion": None,
        "html_url": f"https://github.com/{REPO}/actions/runs/{RUN}",
        "run_attempt": 1,
    }
    return fake


def _runs(gh: FakeLabelGate) -> GitHubRuns:
    return GitHubRuns(
        GitHubRunConfig(repo=REPO, workflow=WORKFLOW, gate="label"), "token", transport=gh
    )


def _request(runs: GitHubRuns) -> int:
    return runs.request_run(
        experiment="demo", file=FILE, context=CONTEXT, file_hash=HASH, requested_by="mcp"
    ).number


def _start(runs: GitHubRuns, number: int, approver: str = "sam", **over: object) -> object:
    args: dict[str, object] = {
        "run_id": RUN,
        "approver": approver,
        "approvers": ["sam", "dana"],
        "hash_file": lambda path: HASH,
        "allowed_contexts": [CONTEXT],
    }
    args.update(over)
    return runs.start_on_label(number, **args)  # type: ignore[arg-type]


def _state(gh: FakeLabelGate, number: int) -> str:
    return parse_request(gh.issues[number]["body"])["state"]  # type: ignore[index,no-any-return]


def test_request_does_not_dispatch_and_says_how_to_approve(gh: FakeLabelGate) -> None:
    runs = _runs(gh)

    req = runs.request_run(
        experiment="demo", file=FILE, context=CONTEXT, file_hash=HASH, requested_by="mcp"
    )

    assert req.state is RequestState.AWAITING_APPROVAL
    assert req.run_id is None
    assert gh.dispatches == []
    assert APPROVE_LABEL in gh.issues[req.number]["body"]


def test_an_approver_label_starts_the_run(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "sam")

    _start(runs, number)
    req = runs.read(number)

    assert req.state is RequestState.RUNNING
    assert req.approved_by == ["sam"]
    assert req.run_id == RUN


def test_start_returns_the_file_and_context_from_the_request(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "sam")

    req = _start(runs, number)

    assert req.file == FILE  # type: ignore[attr-defined]
    assert req.context == CONTEXT  # type: ignore[attr-defined]


def test_a_label_from_someone_not_on_the_list_is_ignored(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "mallory")

    with pytest.raises(GitHubRunError, match="approver"):
        _start(runs, number, approver="mallory")

    assert _state(gh, number) == "awaiting-approval"
    assert APPROVE_LABEL not in {label["name"] for label in gh.issues[number]["labels"]}


def test_the_requester_cannot_approve_its_own_request(gh: FakeLabelGate) -> None:
    gh.agent = "sam"
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "sam")

    with pytest.raises(GitHubRunError, match="own request"):
        _start(runs, number)

    assert _state(gh, number) == "awaiting-approval"


def test_the_label_event_must_match_the_named_approver(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "tremor-agent[bot]")

    with pytest.raises(GitHubRunError, match="label"):
        _start(runs, number, approver="sam")


def test_a_changed_file_fails_the_request(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "sam")

    with pytest.raises(GitHubRunError, match="hash"):
        _start(runs, number, hash_file=lambda path: "sha256:" + "b" * 64)

    assert _state(gh, number) == "failed"


def test_a_context_off_the_allowlist_fails_the_request(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "sam")

    with pytest.raises(GitHubRunError, match="allowlist"):
        _start(runs, number, allowed_contexts=[])

    assert _state(gh, number) == "failed"


def test_a_request_starts_once(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "sam")
    _start(runs, number)

    with pytest.raises(GitHubRunError, match="already"):
        _start(runs, number, run_id=RUN + 1)


def test_closing_the_issue_rejects_the_request(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.close(number, "dana")

    req = runs.read(number)

    assert req.state is RequestState.REJECTED
    assert req.rejected_by == ["dana"]


def test_a_closed_request_cannot_start(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.close(number, "dana")
    gh.add_label(number, APPROVE_LABEL, "sam")

    with pytest.raises(GitHubRunError):
        _start(runs, number)


def test_finish_after_an_ignored_label_changes_nothing(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "mallory")
    with pytest.raises(GitHubRunError):
        _start(runs, number, approver="mallory")

    req = runs.finish(number, run_id=RUN, summary=None)

    assert req.state is RequestState.AWAITING_APPROVAL


def test_finish_records_the_outcome(gh: FakeLabelGate) -> None:
    runs = _runs(gh)
    number = _request(runs)
    gh.add_label(number, APPROVE_LABEL, "sam")
    _start(runs, number)

    req = runs.finish(number, run_id=RUN, summary={"status": "completed", "verdict": "held"})

    assert req.state is RequestState.HELD
