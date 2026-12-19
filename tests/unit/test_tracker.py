from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tremor import cli
from tremor.findings import Finding, FindingKind, findings_document
from tremor.tracker import (
    GitHubTracker,
    TrackerError,
    finding_marker,
    render_item,
    track_findings,
)


def _finding(
    kind: FindingKind = FindingKind.REFUTED,
    experiment: str = "demo",
    context: str | None = None,
) -> Finding:
    return Finding(
        id=f"f-{experiment}-{kind.value}",
        kind=kind,
        experiment=experiment,
        context=context,
        occurrences=2,
        first_seen="2026-12-19T09:00:00Z",
        last_seen="2026-12-19T12:00:00Z",
        latest_report="tremor-reports/demo/20261219T120000.000000Z",
    )


class FakeGitHub:
    """An in-memory stand-in for the few REST routes the adapter uses."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[str]] = {}
        self.requests: list[tuple[str, str]] = []
        self._next = 1

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        self.requests.append((method, url))
        parts = urlsplit(url)
        path = parts.path
        payload = json.loads(body) if body else {}
        if method == "GET" and path == "/search/issues":
            query = parse_qs(parts.query)["q"][0]
            needle = re.search(r'"([^"]+)"', query)
            assert needle is not None, "search must quote the finding id"
            hits = [
                {"number": n, "html_url": f"https://github.test/i/{n}"}
                for n, issue in self.issues.items()
                if needle.group(1) in issue["body"]
            ]
            return 200, json.dumps({"items": hits}).encode()
        if method == "POST" and path == "/repos/o/r/issues":
            number = self._next
            self._next += 1
            self.issues[number] = {
                "number": number,
                "title": payload["title"],
                "body": payload["body"],
                "labels": payload.get("labels", []),
                "state": "open",
                "html_url": f"https://github.test/i/{number}",
            }
            return 201, json.dumps(self.issues[number]).encode()
        if path.startswith("/repos/o/r/issues/"):
            rest = path.removeprefix("/repos/o/r/issues/")
            number_text, _, tail = rest.partition("/")
            number = int(number_text)
            if number not in self.issues:
                return 404, b"{}"
            if method == "GET" and not tail:
                return 200, json.dumps(self.issues[number]).encode()
            if method == "PATCH" and not tail:
                self.issues[number]["state"] = payload["state"]
                return 200, json.dumps(self.issues[number]).encode()
            if method == "POST" and tail == "comments":
                self.comments.setdefault(number, []).append(payload["body"])
                return 201, b"{}"
        return 404, b"{}"


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def gh_tracker(github: FakeGitHub) -> GitHubTracker:
    return GitHubTracker("o/r", "token", transport=github)


def test_item_text_carries_the_finding_id_and_observed_facts() -> None:
    title, body = render_item(_finding())

    assert "refuted" in title
    assert "demo" in title
    assert finding_marker("f-demo-refuted") in body
    assert "2026-12-19T09:00:00Z" in body
    assert "Proposed" in body or "proposed" in body.lower()


def test_item_text_omits_internal_detail() -> None:
    _, body = render_item(_finding(context="prod"))

    assert "abortReason" not in body
    assert "http" not in body.lower()


def test_track_creates_one_item_per_finding(gh_tracker: GitHubTracker, github: FakeGitHub) -> None:
    results = track_findings([_finding()], gh_tracker)

    assert len(github.issues) == 1
    assert results[0].created is True


def test_tracking_twice_does_not_duplicate(gh_tracker: GitHubTracker, github: FakeGitHub) -> None:
    track_findings([_finding()], gh_tracker)
    results = track_findings([_finding()], gh_tracker)

    assert len(github.issues) == 1
    assert results[0].created is False


def test_dry_run_makes_no_requests(github: FakeGitHub) -> None:
    results = track_findings(
        [_finding()], GitHubTracker("o/r", "token", transport=github), dry_run=True
    )

    assert github.requests == []
    assert results[0].created is False
    assert results[0].dry_run is True


def test_read_status_reports_open_then_closed(
    gh_tracker: GitHubTracker, github: FakeGitHub
) -> None:
    (result,) = track_findings([_finding()], gh_tracker)
    ref = result.ref
    assert ref is not None

    assert gh_tracker.read_status(ref) == "open"
    github.issues[int(ref.id)]["state"] = "closed"
    assert gh_tracker.read_status(ref) == "closed"


def test_comment_and_reopen(gh_tracker: GitHubTracker, github: FakeGitHub) -> None:
    (result,) = track_findings([_finding()], gh_tracker)
    ref = result.ref
    assert ref is not None

    gh_tracker.comment(ref, "verification held")
    github.issues[int(ref.id)]["state"] = "closed"
    gh_tracker.reopen(ref)

    assert github.comments[int(ref.id)] == ["verification held"]
    assert github.issues[int(ref.id)]["state"] == "open"


def test_http_errors_raise_tracker_error(github: FakeGitHub) -> None:
    def refuse(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        return 403, b'{"message":"forbidden"}'

    tracker = GitHubTracker("o/r", "token", transport=refuse)

    with pytest.raises(TrackerError):
        track_findings([_finding()], tracker)


def test_cli_track_dry_run_needs_no_token(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    findings_dir = tmp_path / "tremor-findings"
    findings_dir.mkdir()
    (findings_dir / "findings.json").write_text(
        json.dumps(findings_document([_finding()])), encoding="utf-8"
    )

    code = cli.main(["track", "--findings-dir", str(findings_dir), "--repo", "o/r", "--dry-run"])

    assert code == 0
    assert "would create" in capsys.readouterr().out


def test_cli_track_needs_token_when_not_dry_run(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    findings_dir = tmp_path / "tremor-findings"
    findings_dir.mkdir()
    (findings_dir / "findings.json").write_text(
        json.dumps(findings_document([_finding()])), encoding="utf-8"
    )

    code = cli.main(["track", "--findings-dir", str(findings_dir), "--repo", "o/r"])

    assert code == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err
