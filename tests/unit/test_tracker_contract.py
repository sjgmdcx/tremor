"""Behaviour every tracker adapter must share, run against each adapter's fake.

The GitHub adapter also runs against a real private repository when
TREMOR_LIVE_GITHUB_TOKEN and TREMOR_LIVE_GITHUB_REPO are set (``-m live_github``).
That case is skipped everywhere else, including in CI. See tests/live/github_live.py.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pytest

from tests.live.github_live import (
    CountingTransport,
    LiveRepo,
    settings_from,
    skip_reason,
    wait_until_found,
)
from tests.unit.fake_jira import SITE, FakeJira, adf_text
from tests.unit.test_tracker import FakeGitHub, _finding
from tremor.findings import Finding
from tremor.jira import JiraTracker
from tremor.tracker import (
    GitHubTracker,
    ItemRef,
    ItemStatus,
    Tracker,
    TrackerError,
    _default_transport,
    track_findings,
)


@dataclass
class Harness:
    tracker: Tracker
    count: Callable[[], int]
    close: Callable[[ItemRef], None]
    comments: Callable[[ItemRef], list[str]]
    requests: Callable[[], int]
    refusing: Tracker
    # A live repository keeps every earlier run's items, so each live harness makes
    # findings with ids of its own. The fakes start empty and use the plain ids.
    finding: Callable[..., Finding] = field(default=_finding)
    # Wait until a created item can be found. Real search lags behind a create.
    settle: Callable[[str], None] = field(default=lambda _finding_id: None)
    cleanup: Callable[[], None] = field(default=lambda: None)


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


def _github_live() -> Harness:
    settings = settings_from(os.environ)
    live = LiveRepo(settings)
    live.require_private()
    counting = CountingTransport(_default_transport, settings.repo)
    tracker = GitHubTracker(settings.repo, settings.token, transport=counting)
    run = f"live-{secrets.token_hex(4)}"

    def finding(experiment: str = "demo") -> Finding:
        return _finding(experiment=f"{run}-{experiment}")

    def settle(finding_id: str) -> None:
        wait_until_found(tracker.find, finding_id)

    return Harness(
        tracker=tracker,
        count=lambda: len(counting.created),
        close=live.close,
        comments=live.comments,
        requests=lambda: counting.requests,
        refusing=GitHubTracker(settings.repo, "not-a-valid-token"),
        finding=finding,
        settle=settle,
        cleanup=lambda: live.tidy(counting.created),
    )


_LIVE_SKIP = skip_reason(os.environ)

HARNESSES = [
    pytest.param(_github, id="github"),
    pytest.param(_jira, id="jira"),
    pytest.param(
        _github_live,
        id="github-live",
        marks=[
            pytest.mark.live_github,
            pytest.mark.skipif(_LIVE_SKIP is not None, reason=_LIVE_SKIP or ""),
        ],
    ),
]


@pytest.fixture(params=HARNESSES)
def harness(request: pytest.FixtureRequest) -> Iterator[Harness]:
    factory: Callable[[], Harness] = request.param
    made = factory()
    yield made
    made.cleanup()


def test_creates_one_item_per_finding(harness: Harness) -> None:
    results = track_findings(
        [harness.finding(), harness.finding(experiment="other")], harness.tracker
    )

    assert harness.count() == 2
    assert all(r.created and r.ref is not None for r in results)
    assert all(r.ref is not None and r.ref.url.startswith("https://") for r in results)


def test_tracking_twice_does_not_duplicate(harness: Harness) -> None:
    finding = harness.finding()
    (first,) = track_findings([finding], harness.tracker)
    harness.settle(finding.id)
    (second,) = track_findings([finding], harness.tracker)

    assert harness.count() == 1
    assert second.created is False
    assert second.ref == first.ref


def test_find_returns_none_for_an_untracked_finding(harness: Harness) -> None:
    assert harness.tracker.find(harness.finding(experiment="never-tracked").id) is None


def test_dry_run_makes_no_requests(harness: Harness) -> None:
    results = track_findings([harness.finding()], harness.tracker, dry_run=True)

    assert harness.requests() == 0
    assert results[0].dry_run is True
    assert results[0].created is False


def test_read_status_is_proposed_then_done(harness: Harness) -> None:
    (result,) = track_findings([harness.finding()], harness.tracker)
    assert result.ref is not None

    assert harness.tracker.read_status(result.ref) == ItemStatus.PROPOSED.value
    harness.close(result.ref)
    assert harness.tracker.read_status(result.ref) == ItemStatus.DONE.value


def test_comment_is_recorded(harness: Harness) -> None:
    (result,) = track_findings([harness.finding()], harness.tracker)
    assert result.ref is not None

    harness.tracker.comment(result.ref, "verification held")

    assert harness.comments(result.ref) == ["verification held"]


def test_reopen_returns_a_closed_item_to_open(harness: Harness) -> None:
    (result,) = track_findings([harness.finding()], harness.tracker)
    assert result.ref is not None
    before = harness.tracker.read_status(result.ref)
    harness.close(result.ref)

    harness.tracker.reopen(result.ref)

    assert harness.tracker.read_status(result.ref) == before


def test_refusals_raise_tracker_error(harness: Harness) -> None:
    with pytest.raises(TrackerError):
        track_findings([harness.finding()], harness.refusing)
