"""Gating and helpers for the opt-in live GitHub suite, checked without a network."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.live.github_live import (
    REPO_VAR,
    TOKEN_VAR,
    CountingTransport,
    LiveConfigError,
    LiveRepo,
    LiveSettings,
    settings_from,
    skip_reason,
    wait_until_found,
)
from tremor.tracker import ItemRef

BOTH = {TOKEN_VAR: "secret-token", REPO_VAR: "me/scratch"}


class Recorder:
    """A transport that answers from a table and records what was sent."""

    def __init__(self, answers: dict[tuple[str, str], tuple[int, Any]]) -> None:
        self.answers = answers
        self.sent: list[tuple[str, str, dict[str, str], Any]] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        path = url.removeprefix("https://api.github.com")
        self.sent.append((method, path, headers, json.loads(body) if body else None))
        status, payload = self.answers.get((method, path), (404, {}))
        return status, json.dumps(payload).encode()


def test_skips_when_neither_variable_is_set() -> None:
    reason = skip_reason({})

    assert reason is not None
    assert TOKEN_VAR in reason
    assert REPO_VAR in reason


@pytest.mark.parametrize("missing", [TOKEN_VAR, REPO_VAR])
def test_skips_when_one_variable_is_missing(missing: str) -> None:
    env = {k: v for k, v in BOTH.items() if k != missing}

    assert skip_reason(env) is not None


def test_empty_values_count_as_unset() -> None:
    assert skip_reason({TOKEN_VAR: "", REPO_VAR: "me/scratch"}) is not None


def test_runs_when_both_are_set_outside_ci() -> None:
    assert skip_reason(BOTH) is None


def test_never_runs_in_github_actions_even_with_both_set() -> None:
    reason = skip_reason({**BOTH, "GITHUB_ACTIONS": "true"})

    assert reason is not None
    assert "GitHub Actions" in reason


def test_settings_keep_the_token_out_of_repr() -> None:
    settings = settings_from(BOTH)

    assert isinstance(settings, LiveSettings)
    assert (settings.repo, settings.token) == ("me/scratch", BOTH[TOKEN_VAR])
    assert "secret-token" not in repr(settings)


@pytest.mark.parametrize("repo", ["scratch", "me/", "/scratch", "me/scratch/extra"])
def test_malformed_repo_is_refused(repo: str) -> None:
    with pytest.raises(LiveConfigError, match="owner/name"):
        settings_from({TOKEN_VAR: "t", REPO_VAR: repo})


def test_private_repository_is_accepted() -> None:
    send = Recorder({("GET", "/repos/me/scratch"): (200, {"private": True})})

    LiveRepo(settings_from(BOTH), transport=send).require_private()

    assert send.sent[0][2]["Authorization"] == "Bearer secret-token"


def test_public_repository_is_refused() -> None:
    send = Recorder({("GET", "/repos/me/scratch"): (200, {"private": False})})

    with pytest.raises(LiveConfigError, match="public"):
        LiveRepo(settings_from(BOTH), transport=send).require_private()


def test_unreadable_repository_is_refused_without_the_token_in_the_message() -> None:
    send = Recorder({})

    with pytest.raises(LiveConfigError) as caught:
        LiveRepo(settings_from(BOTH), transport=send).require_private()

    assert "secret-token" not in str(caught.value)


def test_close_sends_state_and_reason() -> None:
    send = Recorder({("PATCH", "/repos/me/scratch/issues/7"): (200, {})})

    LiveRepo(settings_from(BOTH), transport=send).close(ItemRef("7", "https://x/7"))

    assert send.sent[0][3] == {"state": "closed", "state_reason": "completed"}


def test_comments_returns_bodies_in_order() -> None:
    send = Recorder(
        {
            ("GET", "/repos/me/scratch/issues/7/comments?per_page=100"): (
                200,
                [{"body": "first"}, {"body": "second"}],
            )
        }
    )

    bodies = LiveRepo(settings_from(BOTH), transport=send).comments(ItemRef("7", "u"))

    assert bodies == ["first", "second"]


def test_tidy_closes_every_item_as_not_planned_and_carries_on_after_a_failure() -> None:
    send = Recorder({("PATCH", "/repos/me/scratch/issues/2"): (200, {})})

    LiveRepo(settings_from(BOTH), transport=send).tidy([ItemRef("1", "u"), ItemRef("2", "u")])

    assert [(m, p) for m, p, _, _ in send.sent] == [
        ("PATCH", "/repos/me/scratch/issues/1"),
        ("PATCH", "/repos/me/scratch/issues/2"),
    ]
    assert all(body["state_reason"] == "not_planned" for _, _, _, body in send.sent)


def test_counting_transport_counts_requests_and_records_created_issues() -> None:
    inner = Recorder(
        {
            ("POST", "/repos/me/scratch/issues"): (
                201,
                {"number": 3, "html_url": "https://github.com/me/scratch/issues/3"},
            ),
            ("GET", "/repos/me/scratch/issues/3"): (200, {"number": 3}),
        }
    )
    counting = CountingTransport(inner, "me/scratch")

    counting("POST", "https://api.github.com/repos/me/scratch/issues", {}, b"{}")
    counting("GET", "https://api.github.com/repos/me/scratch/issues/3", {}, None)

    assert counting.requests == 2
    assert counting.created == [ItemRef("3", "https://github.com/me/scratch/issues/3")]


def test_counting_transport_ignores_refused_creates() -> None:
    counting = CountingTransport(Recorder({}), "me/scratch")

    counting("POST", "https://api.github.com/repos/me/scratch/issues", {}, b"{}")

    assert counting.created == []


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_wait_until_found_polls_through_search_lag() -> None:
    ref = ItemRef("9", "u")
    answers = iter([None, None, ref])
    clock = Clock()

    found = wait_until_found(
        lambda _id: next(answers), "f-x", timeout=60, interval=5, sleep=clock.sleep, clock=clock
    )

    assert found == ref
    assert clock.now == 10


def test_wait_until_found_gives_up_after_the_timeout() -> None:
    clock = Clock()

    with pytest.raises(TimeoutError, match="search"):
        wait_until_found(
            lambda _id: None, "f-x", timeout=20, interval=5, sleep=clock.sleep, clock=clock
        )


def test_contract_suite_has_a_live_github_case_behind_the_marker() -> None:
    from tests.unit import test_tracker_contract as contract

    live = [p for p in contract.HARNESSES if p.id == "github-live"]

    assert len(live) == 1
    names = {mark.name for mark in live[0].marks}
    assert "live_github" in names
    assert "skipif" in names
