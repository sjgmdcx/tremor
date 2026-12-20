"""Status read-back and verification against recorded GitHub responses. No live calls."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tremor import cli
from tremor.findings import Finding, FindingKind, findings_document
from tremor.readback import (
    LEDGER_FILE,
    STATUS_FILE,
    Outcome,
    VerificationError,
    read_back,
    status_document,
    verify_run,
)
from tremor.tracker import GitHubTracker, ItemRef, ItemStatus, track_findings

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "github"


def _fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return data


def _finding(kind: FindingKind = FindingKind.REFUTED, context: str | None = None) -> Finding:
    return Finding(
        id=f"f-demo-{kind.value}",
        kind=kind,
        experiment="demo",
        context=context,
        occurrences=2,
        first_seen="2026-12-19T09:00:00Z",
        last_seen="2026-12-19T12:00:00Z",
        latest_report="tremor-reports/demo/20261219T120000.000000Z",
    )


def _record(
    verdict: str = "held",
    *,
    approved_by: str | None = "Simon",
    symptoms: list[str] | None = None,
    context: str | None = None,
    dry_run: bool = False,
    started_at: str = "2026-12-20T10:00:00Z",
) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "experiment": {"metadata": {"name": "demo"}},
        "context": context,
        "verdict": verdict,
        "status": "completed",
        "dryRun": dry_run,
        "startedAt": started_at,
        "fileHash": "sha256:abc",
        "approvedBy": approved_by,
        "symptoms": symptoms or [],
        "probeResults": [{"name": "p", "detail": "http://internal.example/secret"}],
        "abortReason": "internal reason text",
        "_path": "tremor-reports/demo/20261220T100000.000000Z",
    }


class RecordedGitHub:
    """Serves recorded issue bodies, keyed by number, and records every request."""

    def __init__(self, issues: dict[int, dict[str, Any]] | None = None) -> None:
        self.issues: dict[int, dict[str, Any]] = issues or {}
        self.comments: dict[int, list[str]] = {}
        self.requests: list[tuple[str, str]] = []

    def add(self, fixture: str, finding_id: str, number: int) -> None:
        issue = _fixture(fixture)
        issue["number"] = number
        issue["html_url"] = f"https://github.com/o/r/issues/{number}"
        issue["body"] = f"text\n\n<!-- tremor-finding: {finding_id} -->"
        self.issues[number] = issue

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        self.requests.append((method, url))
        parts = urlsplit(url)
        payload = json.loads(body) if body else {}
        if method == "GET" and parts.path == "/search/issues":
            query = parse_qs(parts.query)["q"][0]
            needle = query.split('"')[1]
            hits = [
                {"number": n, "html_url": i["html_url"]}
                for n, i in self.issues.items()
                if needle in i["body"]
            ]
            return 200, json.dumps({"total_count": len(hits), "items": hits}).encode()
        if parts.path.startswith("/repos/o/r/issues/"):
            number_text, _, tail = parts.path.removeprefix("/repos/o/r/issues/").partition("/")
            number = int(number_text)
            if number not in self.issues:
                return 404, b'{"message":"Not Found"}'
            issue = self.issues[number]
            if method == "GET" and not tail:
                return 200, json.dumps(issue).encode()
            if method == "PATCH" and not tail:
                issue["state"] = payload["state"]
                issue["state_reason"] = "reopened" if payload["state"] == "open" else "completed"
                return 200, json.dumps(issue).encode()
            if method == "POST" and tail == "comments":
                self.comments.setdefault(number, []).append(payload["body"])
                return 201, b'{"id": 1}'
        if method == "POST" and parts.path == "/repos/o/r/issues":
            return 201, json.dumps(
                {"number": 99, "html_url": "https://github.com/o/r/issues/99"}
            ).encode()
        return 404, b'{"message":"Not Found"}'

    def writes(self) -> list[tuple[str, str]]:
        return [r for r in self.requests if r[0] != "GET"]


@pytest.fixture
def gh() -> RecordedGitHub:
    return RecordedGitHub()


@pytest.fixture
def tracker(gh: RecordedGitHub) -> GitHubTracker:
    return GitHubTracker("o/r", "token", transport=gh)


# Status mapping


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("issue-proposed", ItemStatus.PROPOSED),
        ("issue-accepted", ItemStatus.ACCEPTED),
        ("issue-done", ItemStatus.DONE),
        ("issue-rejected", ItemStatus.REJECTED),
        ("issue-duplicate", ItemStatus.REJECTED),
    ],
)
def test_github_issue_maps_to_board_status(
    fixture: str, expected: ItemStatus, gh: RecordedGitHub, tracker: GitHubTracker
) -> None:
    gh.add(fixture, "f-x", 7)

    assert tracker.read_status(ItemRef("7", "u")) == expected.value


def test_closed_without_a_reason_counts_as_done(gh: RecordedGitHub, tracker: GitHubTracker) -> None:
    gh.add("issue-done", "f-x", 7)
    gh.issues[7]["state_reason"] = None

    assert tracker.read_status(ItemRef("7", "u")) == ItemStatus.DONE.value


def test_status_words_match_the_console_brief() -> None:
    # "Approved" is reserved for a console-approved diff; a board decision is "accepted".
    assert {s.value for s in ItemStatus} == {"proposed", "accepted", "rejected", "done"}
    assert {o.value for o in Outcome} == {"verified", "reopened", "skipped"}


# Rejected findings are not proposed again


def test_rejected_finding_is_not_proposed_again(gh: RecordedGitHub, tracker: GitHubTracker) -> None:
    gh.add("issue-rejected", "f-demo-refuted", 7)

    (result,) = track_findings([_finding()], tracker)

    assert result.created is False
    assert ("POST", "https://api.github.com/repos/o/r/issues") not in gh.requests


# Read-back


def test_read_back_reports_each_finding(gh: RecordedGitHub, tracker: GitHubTracker) -> None:
    gh.add("issue-rejected", "f-demo-refuted", 7)
    findings = [_finding(), _finding(FindingKind.SINGLE_REPLICA)]

    states = read_back(findings, tracker)

    assert states[0].status is ItemStatus.REJECTED
    assert states[0].ref == ItemRef("7", "https://github.com/o/r/issues/7")
    assert states[1].status is None
    assert states[1].ref is None
    assert gh.writes() == []


def test_status_document_is_versioned_and_camel_case(
    gh: RecordedGitHub, tracker: GitHubTracker
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    doc = status_document(read_back([_finding()], tracker), "2026-12-20T11:00:00Z", {})

    assert doc["schemaVersion"] == 1
    assert doc["checkedAt"] == "2026-12-20T11:00:00Z"
    assert doc["items"] == [
        {
            "findingId": "f-demo-refuted",
            "itemId": "7",
            "itemUrl": "https://github.com/o/r/issues/7",
            "status": "done",
            "verification": None,
        }
    ]


# Verification


def test_held_approved_run_comments_on_the_done_item(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    (result,) = verify_run(_record("held"), [_finding()], tracker, ledger_dir=tmp_path)

    assert result.outcome is Outcome.VERIFIED
    (comment,) = gh.comments[7]
    assert "held" in comment
    assert "Simon" in comment
    assert gh.issues[7]["state"] == "closed"


def test_verification_comment_carries_no_internal_detail(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    verify_run(_record("refuted"), [_finding()], tracker, ledger_dir=tmp_path)

    (comment,) = gh.comments[7]
    assert "internal.example" not in comment
    assert "internal reason text" not in comment


def test_refuted_approved_run_reopens_the_done_item(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    (result,) = verify_run(
        _record("refuted", symptoms=["abort_tripped"]), [_finding()], tracker, ledger_dir=tmp_path
    )

    assert result.outcome is Outcome.REOPENED
    assert gh.issues[7]["state"] == "open"
    (comment,) = gh.comments[7]
    assert "refuted" in comment
    assert "abort_tripped" in comment


def test_refuted_run_never_reopens_a_rejected_item(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-rejected", "f-demo-refuted", 7)

    (result,) = verify_run(_record("refuted"), [_finding()], tracker, ledger_dir=tmp_path)

    assert result.outcome is Outcome.SKIPPED
    assert "rejected" in result.reason
    assert gh.writes() == []


@pytest.mark.parametrize("fixture", ["issue-proposed", "issue-accepted"])
def test_open_items_are_left_alone(
    fixture: str, gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add(fixture, "f-demo-refuted", 7)

    (result,) = verify_run(_record("held"), [_finding()], tracker, ledger_dir=tmp_path)

    assert result.outcome is Outcome.SKIPPED
    assert gh.writes() == []


def test_untracked_finding_is_skipped(tracker: GitHubTracker, tmp_path: Path) -> None:
    (result,) = verify_run(_record("held"), [_finding()], tracker, ledger_dir=tmp_path)

    assert result.outcome is Outcome.SKIPPED
    assert result.ref is None


def test_held_run_with_the_symptom_still_present_reopens_it(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-single_replica", 7)

    (result,) = verify_run(
        _record("held", symptoms=["single_replica"]),
        [_finding(FindingKind.SINGLE_REPLICA)],
        tracker,
        ledger_dir=tmp_path,
    )

    assert result.outcome is Outcome.REOPENED


def test_refuted_run_without_the_findings_symptom_does_not_reopen_it(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-single_replica", 7)

    (result,) = verify_run(
        _record("refuted"), [_finding(FindingKind.SINGLE_REPLICA)], tracker, ledger_dir=tmp_path
    )

    assert result.outcome is Outcome.SKIPPED
    assert gh.writes() == []


def test_only_findings_for_the_same_experiment_and_context_are_touched(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    results = verify_run(
        _record("held", context="prod"), [_finding(context="staging")], tracker, ledger_dir=tmp_path
    )

    assert results == []
    assert gh.requests == []


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (_record("held", approved_by=None), "approved"),
        (_record("held", dry_run=True), "dry run"),
        (_record("inconclusive"), "inconclusive"),
    ],
)
def test_only_approved_decisive_runs_can_verify(
    record: dict[str, Any], message: str, tracker: GitHubTracker, gh: RecordedGitHub, tmp_path: Path
) -> None:
    with pytest.raises(VerificationError, match=message):
        verify_run(record, [_finding()], tracker, ledger_dir=tmp_path)
    assert gh.requests == []


def test_unknown_record_version_is_refused(tracker: GitHubTracker, tmp_path: Path) -> None:
    record = _record("held")
    record["schemaVersion"] = 2

    with pytest.raises(VerificationError, match="schemaVersion"):
        verify_run(record, [_finding()], tracker, ledger_dir=tmp_path)


def test_same_run_twice_comments_once(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    verify_run(_record("held"), [_finding()], tracker, ledger_dir=tmp_path)
    (second,) = verify_run(_record("held"), [_finding()], tracker, ledger_dir=tmp_path)

    assert second.outcome is Outcome.SKIPPED
    assert len(gh.comments[7]) == 1


def test_later_held_run_does_not_repeat_verified(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    verify_run(_record("held"), [_finding()], tracker, ledger_dir=tmp_path)
    (later,) = verify_run(
        _record("held", started_at="2026-12-21T10:00:00Z"),
        [_finding()],
        tracker,
        ledger_dir=tmp_path,
    )

    assert later.outcome is Outcome.SKIPPED
    assert "already verified" in later.reason
    assert len(gh.comments[7]) == 1


def test_ledger_records_outcomes_for_the_console(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    verify_run(_record("held"), [_finding()], tracker, ledger_dir=tmp_path)

    ledger = json.loads((tmp_path / LEDGER_FILE).read_text(encoding="utf-8"))
    assert ledger["schemaVersion"] == 1
    (entry,) = ledger["entries"]
    assert entry["findingId"] == "f-demo-refuted"
    assert entry["outcome"] == "verified"
    assert entry["runStartedAt"] == "2026-12-20T10:00:00Z"
    assert entry["itemUrl"] == "https://github.com/o/r/issues/7"


def test_dry_run_reads_but_writes_nothing(
    gh: RecordedGitHub, tracker: GitHubTracker, tmp_path: Path
) -> None:
    gh.add("issue-done", "f-demo-refuted", 7)

    (result,) = verify_run(
        _record("refuted"), [_finding()], tracker, ledger_dir=tmp_path, dry_run=True
    )

    assert result.outcome is Outcome.REOPENED
    assert result.dry_run is True
    assert gh.writes() == []
    assert not (tmp_path / LEDGER_FILE).exists()


# CLI


def _write_findings(tmp_path: Path) -> Path:
    findings_dir = tmp_path / "tremor-findings"
    findings_dir.mkdir()
    (findings_dir / "findings.json").write_text(
        json.dumps(findings_document([_finding()])), encoding="utf-8"
    )
    return findings_dir


def _write_run(tmp_path: Path, record: dict[str, Any]) -> Path:
    run_dir = tmp_path / "tremor-reports" / "demo" / "20261220T100000.000000Z"
    run_dir.mkdir(parents=True)
    clean = {k: v for k, v in record.items() if k != "_path"}
    (run_dir / "report.json").write_text(json.dumps(clean), encoding="utf-8")
    return run_dir


@pytest.mark.parametrize("command", ["status", "verify"])
def test_cli_needs_a_token(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    findings_dir = _write_findings(tmp_path)
    args = [command, "--findings-dir", str(findings_dir), "--repo", "o/r"]
    if command == "verify":
        args.insert(1, str(_write_run(tmp_path, _record("held"))))

    assert cli.main(args) == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err


def test_cli_status_writes_the_status_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = RecordedGitHub()
    gh.add("issue-rejected", "f-demo-refuted", 7)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(cli, "_tracker_transport", gh)
    findings_dir = _write_findings(tmp_path)

    code = cli.main(["status", "--findings-dir", str(findings_dir), "--repo", "o/r", "--json"])

    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["items"][0]["status"] == "rejected"
    saved = json.loads((findings_dir / STATUS_FILE).read_text(encoding="utf-8"))
    assert saved["items"] == printed["items"]


def test_cli_verify_reopens_on_refuted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = RecordedGitHub()
    gh.add("issue-done", "f-demo-refuted", 7)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(cli, "_tracker_transport", gh)
    findings_dir = _write_findings(tmp_path)
    run_dir = _write_run(tmp_path, _record("refuted"))

    code = cli.main(["verify", str(run_dir), "--findings-dir", str(findings_dir), "--repo", "o/r"])

    assert code == 0
    assert "reopened #7" in capsys.readouterr().out
    assert gh.issues[7]["state"] == "open"


def test_cli_verify_refuses_an_unapproved_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = RecordedGitHub()
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(cli, "_tracker_transport", gh)
    findings_dir = _write_findings(tmp_path)
    run_dir = _write_run(tmp_path, _record("held", approved_by=None))

    code = cli.main(["verify", str(run_dir), "--findings-dir", str(findings_dir), "--repo", "o/r"])

    assert code == 2
    assert "approved" in capsys.readouterr().err
    assert gh.requests == []
