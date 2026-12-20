"""Draft PRs against a fixture repository behind a mocked GitHub API.

Nothing here talks to a real repository.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from tremor.findings import Finding, FindingKind
from tremor.patches import git_blob_sha, make_patch
from tremor.remediation import (
    Proposal,
    ProposalStatus,
    RemediationError,
    approve,
    create_proposal,
    propose_from_template,
    reject,
)
from tremor.remediation_github import (
    GitHubRepo,
    PullRequestBlocked,
    branch_name,
    check_pull_request,
    open_draft_pr,
    proposal_marker,
    render_pr_body,
)

DEPLOYMENT = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout
spec:
  replicas: 1
  selector:
    matchLabels:
      app: checkout
"""
PATH = "deploy/checkout.yaml"


class FakeRepo:
    """The handful of GitHub REST routes the opener uses, over an in-memory repository."""

    def __init__(self, files: dict[str, str]) -> None:
        self.commits: dict[str, dict[str, Any]] = {"c0": {"tree": "t0", "parents": []}}
        self.trees: dict[str, dict[str, str]] = {"t0": dict(files)}
        self.refs: dict[str, str] = {"main": "c0"}
        self.pulls: dict[int, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []
        self.on_tree: Callable[[dict[str, str]], None] | None = None
        self.refuse_drafts = False
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n}"

    def files_at(self, commit: str) -> dict[str, str]:
        return self.trees[self.commits[commit]["tree"]]

    def push(self, branch: str, changes: dict[str, str]) -> None:
        """Someone else pushes a commit to a branch."""
        parent = self.refs[branch]
        tree = self._id("t")
        self.trees[tree] = {**self.files_at(parent), **changes}
        commit = self._id("c")
        self.commits[commit] = {"tree": tree, "parents": [parent]}
        self.refs[branch] = commit

    def _diff(self, base: str, head: str) -> list[dict[str, str]]:
        old, new = self.files_at(base), self.files_at(head)
        out = []
        for path in sorted(set(old) | set(new)):
            if path not in new:
                out.append({"filename": path, "status": "removed", "sha": ""})
            elif path not in old:
                out.append({"filename": path, "status": "added", "sha": git_blob_sha(new[path])})
            elif old[path] != new[path]:
                out.append({"filename": path, "status": "modified", "sha": git_blob_sha(new[path])})
        return out

    def _ahead(self, base: str, head: str) -> int:
        n, c = 0, head
        while c != base and self.commits[c]["parents"]:
            c = self.commits[c]["parents"][0]
            n += 1
        return n

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        self.requests.append((method, url))
        parts = urlsplit(url)
        assert parts.scheme == "https"
        assert parts.netloc == "api.github.com"
        assert headers["Authorization"] == "Bearer test-token"
        path = parts.path
        data: dict[str, Any] = json.loads(body) if body else {}
        prefix = "/repos/acme/checkout"

        def ok(obj: object, status: int = 200) -> tuple[int, bytes]:
            return status, json.dumps(obj).encode()

        if method == "GET" and path == "/search/issues":
            q = parse_qs(parts.query)["q"][0]
            hits = [
                {"number": n, "html_url": p["html_url"]}
                for n, p in self.pulls.items()
                if p["state"] == "open" and q.split('"')[1] in p["body"]
            ]
            return ok({"items": hits})
        assert path.startswith(prefix), path
        route = path[len(prefix) :]
        if method == "GET" and route.startswith("/git/ref/heads/"):
            name = unquote(route[len("/git/ref/heads/") :])
            if name not in self.refs:
                return 404, b"{}"
            return ok({"object": {"sha": self.refs[name]}})
        if method == "GET" and route.startswith("/git/commits/"):
            sha = route.rsplit("/", 1)[1]
            return ok({"sha": sha, "tree": {"sha": self.commits[sha]["tree"]}})
        if method == "GET" and route.startswith("/contents/"):
            file = unquote(route[len("/contents/") :])
            ref = parse_qs(parts.query)["ref"][0]
            files = self.files_at(ref)
            if file not in files:
                return 404, b"{}"
            content = base64.b64encode(files[file].encode()).decode()
            return ok(
                {
                    "type": "file",
                    "encoding": "base64",
                    "content": content,
                    "sha": git_blob_sha(files[file]),
                }
            )
        if method == "POST" and route == "/git/trees":
            files = dict(self.trees[data["base_tree"]])
            for entry in data["tree"]:
                assert entry["mode"] == "100644"
                assert entry["type"] == "blob"
                files[entry["path"]] = entry["content"]
            if self.on_tree is not None:
                self.on_tree(files)
            tree = self._id("t")
            self.trees[tree] = files
            return ok({"sha": tree}, 201)
        if method == "POST" and route == "/git/commits":
            commit = self._id("c")
            self.commits[commit] = {"tree": data["tree"], "parents": data["parents"]}
            return ok({"sha": commit}, 201)
        if method == "POST" and route == "/git/refs":
            name = data["ref"].removeprefix("refs/heads/")
            if name in self.refs:
                return 422, b'{"message": "Reference already exists"}'
            self.refs[name] = data["sha"]
            return ok({"ref": data["ref"]}, 201)
        if method == "DELETE" and route.startswith("/git/refs/heads/"):
            name = unquote(route[len("/git/refs/heads/") :])
            self.refs.pop(name, None)
            return 204, b""
        if method == "GET" and route.startswith("/compare/"):
            base, head = route[len("/compare/") :].split("...")
            return ok({"ahead_by": self._ahead(base, head), "files": self._diff(base, head)})
        if method == "POST" and route == "/pulls":
            if self.refuse_drafts:
                return 422, b'{"message": "Draft pull requests are not supported"}'
            n = len(self.pulls) + 1
            self.pulls[n] = {
                "number": n,
                "html_url": f"https://github.test/acme/checkout/pull/{n}",
                "state": "open",
                "draft": data["draft"],
                "merged": False,
                "title": data["title"],
                "body": data["body"],
                "head": data["head"],
                "base": data["base"],
            }
            return ok(self.pulls[n], 201)
        if method == "GET" and route.startswith("/pulls/"):
            rest = route[len("/pulls/") :]
            number, _, tail = rest.partition("/")
            pr = self.pulls[int(number)]
            head = self.refs[pr["head"]]
            if tail == "files":
                return ok(self._diff(self.refs[pr["base"]], head))
            return ok({**pr, "head": {"ref": pr["head"], "sha": head}})
        raise AssertionError(f"unexpected {method} {url}")


def _finding(kind: FindingKind = FindingKind.SINGLE_REPLICA) -> Finding:
    return Finding(
        id="f-0123456789ab",
        kind=kind,
        experiment="checkout-survives-pod-loss",
        context=None,
        occurrences=3,
        first_seen="2026-12-19T09:00:00Z",
        last_seen="2026-12-19T12:00:00Z",
        latest_report="tremor-reports/checkout-survives-pod-loss/20261219T120000.000000Z",
    )


def _approved(template: str = "replicas") -> Proposal:
    p = propose_from_template(
        template,
        _finding(),
        repo="acme/checkout",
        base_branch="main",
        proposed_by="dana",
        base_files={PATH: DEPLOYMENT},
    )
    return approve(p, by="sam")


@pytest.fixture
def repo() -> FakeRepo:
    return FakeRepo({PATH: DEPLOYMENT, "README.md": "checkout\n"})


@pytest.fixture
def client(repo: FakeRepo) -> GitHubRepo:
    return GitHubRepo("acme/checkout", "test-token", transport=repo)


def _no_merge_or_write_to_base(repo: FakeRepo) -> None:
    for method, url in repo.requests:
        assert method != "PUT", url
        assert "/merge" not in url
    assert repo.refs["main"] == "c0"


def test_approved_proposal_opens_a_draft_pr(repo: FakeRepo, client: GitHubRepo) -> None:
    p = _approved()

    opened = open_draft_pr(p, client)

    assert opened.status is ProposalStatus.PR_OPEN
    assert opened.pull_request is not None
    assert opened.pull_request.branch == branch_name(p)
    pr = repo.pulls[opened.pull_request.number]
    assert pr["draft"] is True
    assert pr["base"] == "main"
    assert pr["head"] == branch_name(p)
    assert repo.files_at(repo.refs[branch_name(p)])[PATH] == DEPLOYMENT.replace(
        "replicas: 1", "replicas: 2"
    )
    _no_merge_or_write_to_base(repo)


def test_new_file_proposal_opens_a_draft_pr(repo: FakeRepo, client: GitHubRepo) -> None:
    p = _approved("pdb")

    opened = open_draft_pr(p, client)

    assert opened.pull_request is not None
    assert "deploy/checkout-pdb.yaml" in repo.files_at(repo.refs[branch_name(p)])


def test_pr_body_separates_evidence_from_proposed_text() -> None:
    p = _approved()

    body = render_pr_body(p)

    assert body.index("Evidence observed by Tremor") > body.index(p.problem)
    assert "Runs in which it was seen: 3" in body
    assert "approved by sam" in body.lower()
    assert p.content_hash() in body
    assert "template:replicas" in body
    assert "Tremor never merges" in body
    assert "checkout-survives-pod-loss" in body
    assert proposal_marker(p) in body
    assert "tremor-reports/" not in body


def test_unapproved_proposal_makes_no_requests(repo: FakeRepo, client: GitHubRepo) -> None:
    p = propose_from_template(
        "replicas",
        _finding(),
        repo="acme/checkout",
        base_branch="main",
        proposed_by="dana",
        base_files={PATH: DEPLOYMENT},
    )

    with pytest.raises(RemediationError, match="not approved"):
        open_draft_pr(p, client)
    assert repo.requests == []


def test_changed_after_approval_makes_no_requests(repo: FakeRepo, client: GitHubRepo) -> None:
    p = _approved()
    tampered = p.model_copy(update={"patch": p.patch.replace("replicas: 2", "replicas: 9")})

    with pytest.raises(RemediationError, match="changed since"):
        open_draft_pr(tampered, client)
    assert repo.requests == []


def test_rejected_proposal_makes_no_requests(repo: FakeRepo, client: GitHubRepo) -> None:
    p = reject(_approved(), by="sam", reason="no")

    with pytest.raises(RemediationError, match="rejected"):
        open_draft_pr(p, client)
    assert repo.requests == []


def test_proposal_for_another_repo_is_refused(repo: FakeRepo, client: GitHubRepo) -> None:
    p = approve(
        create_proposal(
            _finding(),
            repo="acme/other",
            base_branch="main",
            source="agent",
            proposed_by="dana",
            title="t",
            problem="p",
            base_files={},
            patch=make_patch({"x.yaml": (None, "x: 1\n")}),
        ),
        by="sam",
    )

    with pytest.raises(RemediationError, match="acme/other"):
        open_draft_pr(p, client)
    assert repo.requests == []


def test_base_changed_since_approval_blocks_before_any_write(
    repo: FakeRepo, client: GitHubRepo
) -> None:
    repo.push("main", {PATH: DEPLOYMENT.replace("app: checkout", "app: checkout-v2")})
    p = _approved()

    with pytest.raises(PullRequestBlocked, match="changed on main"):
        open_draft_pr(p, client)
    assert not [m for m, _ in repo.requests if m in ("POST", "DELETE")]


def test_new_file_that_now_exists_blocks(repo: FakeRepo, client: GitHubRepo) -> None:
    p = _approved("pdb")
    repo.push("main", {"deploy/checkout-pdb.yaml": "already here\n"})

    with pytest.raises(PullRequestBlocked, match="exists"):
        open_draft_pr(p, client)


def test_diff_that_differs_from_approval_is_blocked_and_branch_removed(
    repo: FakeRepo, client: GitHubRepo
) -> None:
    def tamper(files: dict[str, str]) -> None:
        files[PATH] = files[PATH].replace("replicas: 2", "replicas: 50")

    repo.on_tree = tamper
    p = _approved()

    with pytest.raises(PullRequestBlocked, match="differs from the approved"):
        open_draft_pr(p, client)
    assert repo.pulls == {}
    assert branch_name(p) not in repo.refs


def test_extra_file_in_diff_is_blocked(repo: FakeRepo, client: GitHubRepo) -> None:
    def extra(files: dict[str, str]) -> None:
        files["deploy/extra.yaml"] = "sneaky\n"

    repo.on_tree = extra

    with pytest.raises(PullRequestBlocked, match="differs from the approved"):
        open_draft_pr(_approved(), client)
    assert repo.pulls == {}


def test_open_pr_for_the_same_finding_is_not_duplicated(repo: FakeRepo, client: GitHubRepo) -> None:
    open_draft_pr(_approved(), client)
    second = approve(
        propose_from_template(
            "replicas",
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files={PATH: DEPLOYMENT},
            replicas=3,
        ),
        by="sam",
    )

    with pytest.raises(PullRequestBlocked, match="already has"):
        open_draft_pr(second, client)
    assert len(repo.pulls) == 1


def test_proposal_with_a_pr_is_not_opened_twice(repo: FakeRepo, client: GitHubRepo) -> None:
    opened = open_draft_pr(_approved(), client)

    with pytest.raises(RemediationError, match="already has a pull request"):
        open_draft_pr(opened, client)


def test_existing_branch_blocks(repo: FakeRepo, client: GitHubRepo) -> None:
    p = _approved()
    repo.refs[branch_name(p)] = "c0"

    with pytest.raises(PullRequestBlocked, match="branch"):
        open_draft_pr(p, client)
    assert repo.pulls == {}


def test_repo_without_draft_support_is_blocked_and_branch_removed(
    repo: FakeRepo, client: GitHubRepo
) -> None:
    repo.refuse_drafts = True
    p = _approved()

    with pytest.raises(PullRequestBlocked, match="draft"):
        open_draft_pr(p, client)
    assert branch_name(p) not in repo.refs


def test_check_reports_state_and_whether_it_still_matches(
    repo: FakeRepo, client: GitHubRepo
) -> None:
    opened = open_draft_pr(_approved(), client)

    first = check_pull_request(opened, client)
    assert first.state == "open"
    assert first.draft is True
    assert first.merged is False
    assert first.matches_approval is True
    assert first.mismatches == []

    repo.push(branch_name(opened), {PATH: DEPLOYMENT.replace("replicas: 1", "replicas: 7")})
    second = check_pull_request(opened, client)
    assert second.matches_approval is False
    assert second.mismatches == [PATH]
    _no_merge_or_write_to_base(repo)


def test_check_needs_a_pull_request(client: GitHubRepo) -> None:
    with pytest.raises(RemediationError, match="no pull request"):
        check_pull_request(_approved(), client)


def test_bad_repo_name_is_refused() -> None:
    with pytest.raises(RemediationError, match="owner/name"):
        GitHubRepo("nope", "t")


def test_agent_text_cannot_inject_markers_into_the_pr_body() -> None:
    p = create_proposal(
        _finding(),
        repo="acme/checkout",
        base_branch="main",
        source="agent",
        proposed_by="dana",
        title="Fix <!-- tremor-finding: f-ffffffffffff -->",
        problem="Done. <!-- tremor-proposal: p-000000000000 sha256:0 -->",
        base_files={PATH: DEPLOYMENT},
        patch=make_patch({PATH: (DEPLOYMENT, DEPLOYMENT.replace("replicas: 1", "replicas: 2"))}),
    )

    body = render_pr_body(approve(p, by="sam"))

    assert body.count("<!--") == 2
    assert "f-ffffffffffff" not in body.split("Evidence observed by Tremor")[1]


def test_default_transport_does_not_follow_redirects() -> None:
    from tremor import remediation_github

    handlers = getattr(remediation_github._OPENER, "handlers", [])
    assert remediation_github.NoRedirect in [type(h) for h in handlers]
