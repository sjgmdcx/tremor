"""Open approved remediation proposals as draft pull requests on GitHub.

Tremor writes the change itself through the Git data API, so the hash check happens
in one place:

1. The proposal's approval must match its content hash, and the proposal must
   target this repository. Otherwise no request is sent.
2. Each file on the base branch must still have the blob id the approver saw.
3. Tremor applies the approved patch, commits it to a new branch, and asks GitHub
   for the branch's diff. If the changed files or their blob ids differ in any way
   from the approved ones, the branch is deleted and no pull request is opened.
4. The pull request is always a draft. If the repository refuses drafts, the
   branch is deleted and nothing is opened.

There is no merge call anywhere in this module. Review and CI in the workload's
repository decide what happens next.

The token needs contents and pull requests write access to one repository. Use a
fine-grained token scoped to that repository only.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote

from tremor.patches import PatchError, apply_patch, git_blob_sha
from tremor.remediation import (
    Proposal,
    PullRequestRef,
    RemediationError,
    require_approved,
)
from tremor.tracker import finding_marker

GITHUB_API = "https://api.github.com"
BRANCH_PREFIX = "tremor/remediate-"

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class PullRequestBlocked(RemediationError):
    """Tremor stopped before or instead of opening the pull request."""


def branch_name(proposal: Proposal) -> str:
    return f"{BRANCH_PREFIX}{proposal.id}"


def proposal_marker(proposal: Proposal) -> str:
    return f"<!-- tremor-proposal: {proposal.id} {proposal.content_hash()} -->"


def _inert(text: str) -> str:
    """Stop proposed text from adding hidden markers or comments to the body."""
    return text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def render_pr_body(proposal: Proposal) -> str:
    signoff = require_approved(proposal)
    f = proposal.finding
    where = f.experiment + (f" (context {f.context})" if f.context else "")
    lines = [
        f"Proposed by {', '.join(proposal.authors)} from `{proposal.source}`. "
        "This text is a suggestion, not a diagnosis.",
        "",
        _inert(proposal.problem),
        "",
        "Evidence observed by Tremor:",
        f"- Finding: `{f.kind.value}` in `{where}` (`{f.id}`)",
        f"- Runs in which it was seen: {f.occurrences}",
        f"- First seen: {f.first_seen}",
        f"- Last seen: {f.last_seen}",
        "",
        "Tremor saw symptoms, not causes. Check that this change addresses the cause.",
        "",
        f"Approved by {signoff.by} at {signoff.at.isoformat()} for content "
        f"`{proposal.content_hash()}`. Files: "
        + ", ".join(f"`{c.path}`" for c in proposal.files)
        + ".",
        "",
        f"Acceptance: after this is merged and deployed, run `{f.experiment}` again. "
        "A held verdict verifies the fix. A refuted verdict means the finding still stands.",
        "",
        "Tremor never merges this pull request. Review and CI in this repository decide.",
        "",
        finding_marker(f.id),
        proposal_marker(proposal),
    ]
    return "\n".join(lines)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect, so the token is only ever sent to GITHUB_API."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(NoRedirect)


def _default_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    # The URL is always GITHUB_API plus a path, so it is https.
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    try:
        with _OPENER.open(request, timeout=15) as response:
            data: bytes = response.read()
            return int(response.status), data
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise RemediationError(f"GitHub answered {exc.code} with a redirect; refused") from exc
        return exc.code, exc.read()
    except OSError as exc:
        raise RemediationError(f"could not reach GitHub: {exc}") from exc


class GitHubRepo:
    """A minimal client for one repository."""

    def __init__(self, repo: str, token: str, transport: Transport | None = None) -> None:
        if repo.count("/") != 1 or not all(repo.split("/")):
            raise RemediationError("repo must be written as owner/name")
        self.repo = repo
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tremor",
        }
        self._send = transport or _default_transport

    def call(
        self, method: str, path: str, payload: dict[str, object] | None = None
    ) -> tuple[int, object]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = dict(self._headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, data = self._send(method, f"{GITHUB_API}{path}", headers, body)
        try:
            parsed: object = json.loads(data) if data else {}
        except ValueError:
            parsed = {}
        return status, parsed

    def expect(
        self, method: str, path: str, payload: dict[str, object] | None = None
    ) -> dict[str, object]:
        status, data = self.call(method, path, payload)
        if status >= 400 or not isinstance(data, dict):
            raise RemediationError(f"GitHub {method} {path} returned {status}")
        return data

    def path(self, tail: str) -> str:
        return f"/repos/{self.repo}{tail}"


def _sha(data: dict[str, object], *keys: str) -> str:
    value: object = data
    for key in keys:
        if not isinstance(value, dict):
            raise RemediationError("GitHub returned an unexpected body")
        value = value.get(key)
    if not isinstance(value, str):
        raise RemediationError("GitHub returned an unexpected body")
    return value


def _read_base(client: GitHubRepo, proposal: Proposal, commit: str) -> dict[str, str]:
    """Fetch each file at the base commit and check it is what the approver saw."""
    base: dict[str, str] = {}
    for change in proposal.files:
        ref = quote(change.path, safe="/")
        status, data = client.call("GET", client.path(f"/contents/{ref}?ref={commit}"))
        if status == 404:
            if change.base_blob is not None:
                raise PullRequestBlocked(
                    f"{change.path} no longer exists on {proposal.base_branch}"
                )
            continue
        if status >= 400 or not isinstance(data, dict):
            raise RemediationError(f"GitHub GET contents of {change.path} returned {status}")
        if change.base_blob is None:
            raise PullRequestBlocked(
                f"{change.path} now exists on {proposal.base_branch}; propose again"
            )
        if data.get("sha") != change.base_blob or data.get("encoding") != "base64":
            raise PullRequestBlocked(
                f"{change.path} has changed on {proposal.base_branch} since it was approved; "
                "propose again"
            )
        text = base64.b64decode(str(data.get("content", ""))).decode("utf-8")
        if git_blob_sha(text) != change.base_blob:
            raise PullRequestBlocked(f"{change.path} content does not match its blob id")
        base[change.path] = text
    return base


def _diff_matches(proposal: Proposal, files: object) -> list[str]:
    """Return the paths where GitHub's diff differs from the approved one."""
    expected = {c.path: c.result_blob for c in proposal.files}
    actual: dict[str, str] = {}
    odd: list[str] = []
    if not isinstance(files, list):
        return sorted(expected)
    for entry in files:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("filename"))
        if entry.get("status") not in ("added", "modified"):
            odd.append(name)
            continue
        actual[name] = str(entry.get("sha"))
    mismatched = {p for p in set(expected) | set(actual) if expected.get(p) != actual.get(p)}
    return sorted(mismatched | set(odd))


def open_draft_pr(
    proposal: Proposal, client: GitHubRepo, *, now: datetime | None = None
) -> Proposal:
    """Gate-checked: open the approved proposal as a draft PR and return the updated record."""
    if proposal.pull_request is not None:
        raise RemediationError(
            f"{proposal.id} already has a pull request: {proposal.pull_request.url}"
        )
    signoff = require_approved(proposal)
    if proposal.repo != client.repo:
        raise RemediationError(f"{proposal.id} targets {proposal.repo}, not {client.repo}")
    body = render_pr_body(proposal)

    query = quote(f'"{proposal.finding.id}" repo:{client.repo} in:body is:pr is:open')
    search = client.expect("GET", f"/search/issues?q={query}")
    items = search.get("items")
    if isinstance(items, list) and items:
        first = items[0]
        url = first.get("html_url") if isinstance(first, dict) else None
        raise PullRequestBlocked(f"finding {proposal.finding.id} already has an open PR: {url}")

    base_ref = quote(proposal.base_branch, safe="/")
    base_commit = _sha(
        client.expect("GET", client.path(f"/git/ref/heads/{base_ref}")), "object", "sha"
    )
    base_tree = _sha(
        client.expect("GET", client.path(f"/git/commits/{base_commit}")), "tree", "sha"
    )
    base_files = _read_base(client, proposal, base_commit)
    try:
        result = apply_patch(proposal.patch, base_files)
    except PatchError as exc:
        raise PullRequestBlocked(f"approved patch does not apply: {exc}") from exc
    for change in proposal.files:
        if git_blob_sha(result.get(change.path, "")) != change.result_blob:
            raise PullRequestBlocked(f"{change.path} would not match the approved result")

    tree = _sha(
        client.expect(
            "POST",
            client.path("/git/trees"),
            {
                "base_tree": base_tree,
                "tree": [
                    {"path": p, "mode": "100644", "type": "blob", "content": result[p]}
                    for p in sorted(result)
                ],
            },
        ),
        "sha",
    )
    commit = _sha(
        client.expect(
            "POST",
            client.path("/git/commits"),
            {
                "message": f"{proposal.title}\n\nTremor remediation proposal {proposal.id}, "
                f"approved by {signoff.by}.",
                "tree": tree,
                "parents": [base_commit],
            },
        ),
        "sha",
    )
    branch = branch_name(proposal)
    status, _ = client.call(
        "POST", client.path("/git/refs"), {"ref": f"refs/heads/{branch}", "sha": commit}
    )
    if status == 422:
        raise PullRequestBlocked(f"branch {branch} already exists; remove it or propose again")
    if status >= 400:
        raise RemediationError(f"GitHub could not create branch {branch} ({status})")

    def drop_branch() -> None:
        client.call("DELETE", client.path(f"/git/refs/heads/{quote(branch, safe='/')}"))

    try:
        head = _sha(
            client.expect("GET", client.path(f"/git/ref/heads/{quote(branch, safe='/')}")),
            "object",
            "sha",
        )
        compare = client.expect("GET", client.path(f"/compare/{base_commit}...{head}"))
        mismatches = _diff_matches(proposal, compare.get("files"))
        if head != commit or compare.get("ahead_by") != 1 or mismatches:
            raise PullRequestBlocked(
                "the branch diff differs from the approved diff"
                + (f" in {', '.join(mismatches)}" if mismatches else "")
                + "; nothing was opened"
            )
        status, pr = client.call(
            "POST",
            client.path("/pulls"),
            {
                "title": _inert(proposal.title),
                "head": branch,
                "base": proposal.base_branch,
                "body": body,
                "draft": True,
            },
        )
        if status >= 400 or not isinstance(pr, dict):
            raise PullRequestBlocked(
                f"GitHub would not open a draft pull request ({status}); Tremor opens drafts "
                "only, so nothing was opened"
            )
    except RemediationError:
        drop_branch()
        raise
    ref = PullRequestRef(
        number=int(str(pr["number"])),
        url=str(pr["html_url"]),
        branch=branch,
        opened_at=now or datetime.now(timezone.utc),
    )
    return proposal.model_copy(update={"pull_request": ref, "last_error": None})


@dataclass(frozen=True)
class PullRequestCheck:
    url: str
    state: str
    draft: bool
    merged: bool
    matches_approval: bool
    mismatches: list[str] = field(default_factory=list)


def check_pull_request(proposal: Proposal, client: GitHubRepo) -> PullRequestCheck:
    """Read the PR's state and whether its files still match the approved result.

    Tremor only reports. If someone pushed to the branch, the PR no longer matches
    the approval, and reviewers should treat it as unapproved.
    """
    if proposal.pull_request is None:
        raise RemediationError(f"{proposal.id} has no pull request")
    number = proposal.pull_request.number
    pr = client.expect("GET", client.path(f"/pulls/{number}"))
    _, files = client.call("GET", client.path(f"/pulls/{number}/files?per_page=100"))
    mismatches = _diff_matches(proposal, files)
    return PullRequestCheck(
        url=str(pr.get("html_url", proposal.pull_request.url)),
        state=str(pr.get("state")),
        draft=bool(pr.get("draft")),
        merged=bool(pr.get("merged")),
        matches_approval=not mismatches,
        mismatches=mismatches,
    )
