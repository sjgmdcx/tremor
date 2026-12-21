"""Trackers: turn findings into items on a team's board, without deciding anything.

An item is created in a proposed state and waits for a person. Tremor never closes
an item it created. Items are deduplicated by the finding id, which is written into
the body as a hidden marker, so the same finding never gets two items.

Only the GitHub Issues adapter exists so far. Project placement (the "Proposed"
status column) is not implemented yet. Each adapter must pass the same contract
tests, so Jira can follow.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol
from urllib.parse import quote

from tremor.drafting import Draft, Drafter, DraftError
from tremor.findings import Finding

GITHUB_API = "https://api.github.com"
TRACKER_TOKEN_ENV = "GITHUB_TOKEN"  # noqa: S105 (env var name, not a secret)
TREMOR_LABEL = "tremor"
PROPOSED_LABEL = "proposed"

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class ItemStatus(str, Enum):
    """Where an item stands on its board, in the console's words.

    ``accepted`` is a product decision on the board. It is not ``approved``, which
    means a remediation diff approved in the console.
    """

    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    DONE = "done"


class TrackerError(RuntimeError):
    """A tracker refused a request or could not be reached."""


@dataclass(frozen=True)
class ItemRef:
    id: str
    url: str


@dataclass(frozen=True)
class TrackResult:
    finding_id: str
    title: str
    created: bool
    dry_run: bool
    ref: ItemRef | None
    draft_note: str | None = None


class Tracker(Protocol):
    def find(self, finding_id: str) -> ItemRef | None: ...

    def create_item(self, finding: Finding, draft: Draft | None = None) -> ItemRef: ...

    def read_status(self, ref: ItemRef) -> str:
        """Return one of the ``ItemStatus`` values."""
        ...

    def comment(self, ref: ItemRef, text: str) -> None: ...

    def reopen(self, ref: ItemRef) -> None: ...


def finding_marker(finding_id: str) -> str:
    return f"<!-- tremor-finding: {finding_id} -->"


def _evidence(finding: Finding) -> list[str]:
    return [
        f"- Runs in which it was seen: {finding.occurrences}",
        f"- First seen: {finding.first_seen}",
        f"- Last seen: {finding.last_seen}",
        f"- Latest report: {finding.latest_report or 'not recorded'}",
    ]


def render_item(finding: Finding, draft: Draft | None = None) -> tuple[str, str]:
    """Return the title and body for a finding.

    The evidence block is always written from the finding. A draft can add a
    title, a problem statement and approaches, but cannot change the evidence.
    """
    where = finding.experiment + (f" (context {finding.context})" if finding.context else "")
    if draft is None:
        title = f"[Tremor] {finding.kind.value} in {where}"
        lead = [f"Tremor observed `{finding.kind.value}` in `{where}`."]
        drafted: list[str] = []
    else:
        title = f"[Tremor] {draft.title}"
        lead = [draft.problem]
        drafted = [
            "",
            "Possible approaches (drafted, not verified):",
            *(f"- {a}" for a in draft.approaches),
        ]
    body = "\n".join(
        [
            *lead,
            *drafted,
            "",
            "Evidence observed by Tremor:",
            *_evidence(finding),
            "",
            "Status: Proposed. A person decides whether this matters and what to change.",
            "Tremor records what it observed. It does not say why.",
            "",
            finding_marker(finding.id),
        ]
    )
    return title, body


def track_findings(
    findings: list[Finding],
    tracker: Tracker,
    *,
    dry_run: bool = False,
    drafter: Drafter | None = None,
) -> list[TrackResult]:
    """Create one item per finding that is not already tracked.

    Dry runs make no tracker calls. A drafter, if given, runs locally, and a
    failed draft falls back to Tremor's template with the reason recorded.
    """
    results: list[TrackResult] = []
    for finding in findings:
        existing = None if dry_run else tracker.find(finding.id)
        if existing is not None:
            title, _ = render_item(finding)
            results.append(TrackResult(finding.id, title, False, False, existing))
            continue
        draft: Draft | None = None
        note: str | None = None
        if drafter is not None:
            try:
                draft = drafter.draft(finding)
            except DraftError as exc:
                note = f"draft unavailable, Tremor template used: {exc}"
        title, _ = render_item(finding, draft)
        if dry_run:
            results.append(TrackResult(finding.id, title, False, True, None, note))
            continue
        ref = tracker.create_item(finding, draft)
        results.append(TrackResult(finding.id, title, True, False, ref, note))
    return results


def _default_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    # The URL is always GITHUB_API plus a path, so it is https.
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            data: bytes = response.read()
            return int(response.status), data
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except OSError as exc:
        raise TrackerError(f"could not reach GitHub: {exc}") from exc


_REJECTED_REASONS = frozenset({"not_planned", "duplicate"})


def _label_names(issue: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str):
            names.add(name)
    return names


def github_issue_status(issue: dict[str, Any]) -> ItemStatus:
    """Map a GitHub issue to a board status.

    Closed as not planned or duplicate is rejected. Any other close is done, since
    GitHub records a close with no reason as completed. An open issue still labelled
    ``proposed`` is waiting for a decision; once that label is removed it counts as
    accepted. Reopened issues follow the same rule.
    """
    if issue.get("state") == "closed":
        if issue.get("state_reason") in _REJECTED_REASONS:
            return ItemStatus.REJECTED
        return ItemStatus.DONE
    if PROPOSED_LABEL in _label_names(issue):
        return ItemStatus.PROPOSED
    return ItemStatus.ACCEPTED


class GitHubTracker:
    """Creates GitHub issues in one repository. Needs a token with issues write access."""

    def __init__(self, repo: str, token: str, transport: Transport | None = None) -> None:
        if repo.count("/") != 1 or not all(repo.split("/")):
            raise TrackerError("repo must be written as owner/name")
        self._repo = repo
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tremor",
        }
        self._send = transport or _default_transport

    def _call(self, method: str, path: str, payload: dict[str, object] | None = None) -> object:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = dict(self._headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, data = self._send(method, f"{GITHUB_API}{path}", headers, body)
        if status >= 400:
            raise TrackerError(f"GitHub {method} {path} returned {status}")
        parsed: object = json.loads(data) if data else {}
        return parsed

    def _issue_path(self, ref: ItemRef) -> str:
        return f"/repos/{self._repo}/issues/{ref.id}"

    def find(self, finding_id: str) -> ItemRef | None:
        query = quote(f'"{finding_id}" repo:{self._repo} in:body is:issue')
        result = self._call("GET", f"/search/issues?q={query}")
        items = result.get("items", []) if isinstance(result, dict) else []
        if not items:
            return None
        first = items[0]
        return ItemRef(str(first["number"]), str(first["html_url"]))

    def create_item(self, finding: Finding, draft: Draft | None = None) -> ItemRef:
        title, body = render_item(finding, draft)
        issue = self._call(
            "POST",
            f"/repos/{self._repo}/issues",
            {"title": title, "body": body, "labels": [TREMOR_LABEL, PROPOSED_LABEL]},
        )
        if not isinstance(issue, dict):
            raise TrackerError("GitHub returned an unexpected issue body")
        return ItemRef(str(issue["number"]), str(issue["html_url"]))

    def read_status(self, ref: ItemRef) -> str:
        issue = self._call("GET", self._issue_path(ref))
        if not isinstance(issue, dict):
            raise TrackerError("GitHub returned an unexpected issue body")
        return github_issue_status(issue).value

    def comment(self, ref: ItemRef, text: str) -> None:
        self._call("POST", f"{self._issue_path(ref)}/comments", {"body": text})

    def reopen(self, ref: ItemRef) -> None:
        self._call("PATCH", self._issue_path(ref), {"state": "open"})
