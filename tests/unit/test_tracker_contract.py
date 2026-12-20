"""Behaviour every tracker adapter must share, run against each adapter's fake."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from tests.unit.fake_jira import SITE, FakeJira, adf_text
from tests.unit.test_tracker import FakeGitHub, _finding
from tremor.jira import JiraTracker
from tremor.tracker import GitHubTracker, ItemRef, Tracker, TrackerError, track_findings


@dataclass
class Harness:
    tracker: Tracker
    count: Callable[[], int]
    close: Callable[[ItemRef], None]
    comments: Callable[[ItemRef], list[str]]
    requests: Callable[[], int]
    refusing: Tracker


def _refuse(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    return 403, b'{"message":"forbidden","errorMessages":["forbidden"],"errors":{}}'


def _github() -> Harness:
    fake = FakeGitHub()

    def close(ref: ItemRef) -> None:
        fake.issues[int(ref.id)]["state"] = "closed"

    return Harness(
        tracker=GitHubTracker("o/r", "token", transport=fake),
        count=lambda: len(fake.issues),
        close=close,
        comments=lambda ref: fake.comments.get(int(ref.id), []),
        requests=lambda: len(fake.requests),
        refusing=GitHubTracker("o/r", "token", transport=_refuse),
    )


def _jira() -> Harness:
    fake = FakeJira()

    def make(transport: FakeJira | Callable[..., tuple[int, bytes]]) -> JiraTracker:
        return JiraTracker(SITE, "OPS", "me@example.test", "secret", transport=transport)

    return Harness(
        tracker=make(fake),
        count=lambda: len(fake.issues),
        close=lambda ref: fake.close(ref.id),
        comments=lambda ref: [adf_text(c) for c in fake.comments.get(ref.id, [])],
        requests=lambda: len(fake.requests),
        refusing=make(_refuse),
    )


@pytest.fixture(params=[_github, _jira], ids=["github", "jira"])
def harness(request: pytest.FixtureRequest) -> Harness:
    factory: Callable[[], Harness] = request.param
    return factory()


def test_creates_one_item_per_finding(harness: Harness) -> None:
    results = track_findings([_finding(), _finding(experiment="other")], harness.tracker)

    assert harness.count() == 2
    assert all(r.created and r.ref is not None for r in results)
    assert all(r.ref is not None and r.ref.url.startswith("https://") for r in results)


def test_tracking_twice_does_not_duplicate(harness: Harness) -> None:
    (first,) = track_findings([_finding()], harness.tracker)
    (second,) = track_findings([_finding()], harness.tracker)

    assert harness.count() == 1
    assert second.created is False
    assert second.ref == first.ref


def test_find_returns_none_for_an_untracked_finding(harness: Harness) -> None:
    assert harness.tracker.find("f-000000000000") is None


def test_dry_run_makes_no_requests(harness: Harness) -> None:
    results = track_findings([_finding()], harness.tracker, dry_run=True)

    assert harness.requests() == 0
    assert results[0].dry_run is True
    assert results[0].created is False


# The status words are each adapter's own until the contract fixes them, so the
# suite checks only that closing changes the status and reopening restores it.


def test_read_status_changes_when_the_item_is_closed(harness: Harness) -> None:
    (result,) = track_findings([_finding()], harness.tracker)
    assert result.ref is not None

    before = harness.tracker.read_status(result.ref)
    harness.close(result.ref)

    assert isinstance(before, str)
    assert harness.tracker.read_status(result.ref) != before


def test_comment_is_recorded(harness: Harness) -> None:
    (result,) = track_findings([_finding()], harness.tracker)
    assert result.ref is not None

    harness.tracker.comment(result.ref, "verification held")

    assert harness.comments(result.ref) == ["verification held"]


def test_reopen_returns_a_closed_item_to_open(harness: Harness) -> None:
    (result,) = track_findings([_finding()], harness.tracker)
    assert result.ref is not None
    before = harness.tracker.read_status(result.ref)
    harness.close(result.ref)

    harness.tracker.reopen(result.ref)

    assert harness.tracker.read_status(result.ref) == before


def test_refusals_raise_tracker_error(harness: Harness) -> None:
    with pytest.raises(TrackerError):
        track_findings([_finding()], harness.refusing)
