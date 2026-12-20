"""``tremor remediate``: proposals, sign-off and draft PRs from the command line.

Remediation is off unless ``TREMOR_REMEDIATION=1`` is set. ``list``, ``show`` and
``schema`` only read, and work either way. This is what the console's remediation
mode calls, so the commands that return a record have ``--json``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from tremor.findings import FINDINGS_FILE, Finding
from tremor.patches import PatchError, parse_patch
from tremor.remediation import (
    DEFAULT_PROPOSALS_DIR,
    MIN_REPLICAS,
    CommandPatchAuthor,
    Proposal,
    RemediationError,
    RunFn,
    approve,
    default_template_for,
    edit_patch,
    list_proposals,
    load_proposal,
    proposal_schema,
    propose_from_agent,
    propose_from_template,
    read_base_files,
    reject,
    save_proposal,
)
from tremor.remediation_github import (
    GitHubRepo,
    PullRequestBlocked,
    branch_name,
    check_pull_request,
    open_draft_pr,
    render_pr_body,
)

ENABLE_ENV = "TREMOR_REMEDIATION"
TOKEN_ENV = "TREMOR_REMEDIATION_TOKEN"  # noqa: S105 (env var name, not a secret)
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

#: Replaced in tests so no real repository is ever reached.
fix_runner: RunFn | None = None


def build_client(repo: str, token: str) -> GitHubRepo:
    return GitHubRepo(repo, token)


def _err(message: str) -> int:
    print(f"remediate: {message}", file=sys.stderr)
    return EXIT_USAGE


def _enabled() -> bool:
    return os.environ.get(ENABLE_ENV) == "1"


def _emit(args: argparse.Namespace, proposal: Proposal, line: str) -> None:
    if args.json:
        print(json.dumps(proposal.summary(), indent=2))
    else:
        print(line)


def _load_finding(findings_dir: str, finding_id: str) -> Finding:
    path = Path(findings_dir) / FINDINGS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        findings = [Finding.model_validate(f) for f in data["findings"]]
    except (OSError, ValueError, KeyError) as exc:
        raise RemediationError(f"cannot read findings from {path}: {exc}") from exc
    for finding in findings:
        if finding.id == finding_id:
            return finding
    raise RemediationError(f"no finding {finding_id} in {path}; run tremor findings first")


def _propose(args: argparse.Namespace) -> int:
    finding = _load_finding(args.findings_dir, args.finding)
    base_files = read_base_files(args.source_dir, args.file)
    if args.fix_command:
        author = CommandPatchAuthor(args.fix_command, run=fix_runner)
        proposal = propose_from_agent(
            author,
            finding,
            repo=args.repo,
            base_branch=args.base,
            proposed_by=args.by,
            base_files=base_files,
        )
    else:
        template = args.template or default_template_for(finding.kind)
        if template is None:
            return _err(
                f"no template fits {finding.kind.value}; choose --template or --fix-command"
            )
        proposal = propose_from_template(
            template,
            finding,
            repo=args.repo,
            base_branch=args.base,
            proposed_by=args.by,
            base_files=base_files,
            replicas=args.replicas,
        )
    path = Path(args.proposals_dir) / f"{proposal.id}.json"
    if path.exists():
        existing = load_proposal(args.proposals_dir, proposal.id)
        return _err(f"{proposal.id} already exists ({existing.status.value}): {path}")
    save_proposal(proposal, args.proposals_dir)
    _emit(args, proposal, f"proposed {proposal.id}: {proposal.title} ({path})")
    return EXIT_OK


def _approve(args: argparse.Namespace) -> int:
    proposal = approve(load_proposal(args.proposals_dir, args.id), by=args.by, note=args.note)
    save_proposal(proposal, args.proposals_dir)
    _emit(args, proposal, f"approved {proposal.id} by {args.by} ({proposal.content_hash()})")
    return EXIT_OK


def _reject(args: argparse.Namespace) -> int:
    proposal = reject(load_proposal(args.proposals_dir, args.id), by=args.by, reason=args.reason)
    save_proposal(proposal, args.proposals_dir)
    _emit(args, proposal, f"rejected {proposal.id} by {args.by}: {args.reason}")
    return EXIT_OK


def _edit(args: argparse.Namespace) -> int:
    proposal = load_proposal(args.proposals_dir, args.id)
    try:
        patch = Path(args.patch_file).read_text(encoding="utf-8")
    except OSError as exc:
        return _err(f"cannot read {args.patch_file}: {exc}")
    try:
        paths = [fp.path for fp in parse_patch(patch)]
    except PatchError as exc:
        return _err(f"patch is not usable: {exc}")
    base_files = read_base_files(args.source_dir, paths)
    edited = edit_patch(proposal, patch, by=args.by, base_files=base_files)
    save_proposal(edited, args.proposals_dir)
    _emit(args, edited, f"edited {edited.id}; approval cleared, it needs a fresh approval")
    return EXIT_OK


def _open_pr(args: argparse.Namespace) -> int:
    proposal = load_proposal(args.proposals_dir, args.id)
    if args.dry_run:
        body = render_pr_body(proposal)
        print(f"would open a draft PR on {proposal.repo} from {branch_name(proposal)}")
        print(f"into {proposal.base_branch}: {proposal.title}\n\n{body}")
        return EXIT_OK
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        return _err(f"opening a pull request needs {TOKEN_ENV}; nothing was sent")
    try:
        opened = open_draft_pr(proposal, build_client(proposal.repo, token))
    except PullRequestBlocked as exc:
        save_proposal(proposal.model_copy(update={"last_error": str(exc)}), args.proposals_dir)
        print(f"remediate: blocked: {exc}", file=sys.stderr)
        return EXIT_FAILED
    save_proposal(opened, args.proposals_dir)
    url = opened.pull_request.url if opened.pull_request else ""
    _emit(args, opened, f"opened draft PR {url}")
    return EXIT_OK


def _status(args: argparse.Namespace) -> int:
    proposal = load_proposal(args.proposals_dir, args.id)
    data: dict[str, Any] = proposal.summary()
    check = None
    if proposal.pull_request is not None:
        token = os.environ.get(TOKEN_ENV, "")
        if not token:
            return _err(f"reading the pull request needs {TOKEN_ENV}")
        check = check_pull_request(proposal, build_client(proposal.repo, token))
        data["pullRequestState"] = {
            "url": check.url,
            "state": check.state,
            "draft": check.draft,
            "merged": check.merged,
            "matchesApproval": check.matches_approval,
            "mismatches": check.mismatches,
        }
    if args.json:
        print(json.dumps(data, indent=2))
        return EXIT_OK
    print(f"{proposal.id}  {proposal.status.value}  {proposal.title}")
    if check is not None:
        merged = "merged" if check.merged else check.state
        print(f"PR {check.url}: {merged}{' (draft)' if check.draft else ''}")
        if not check.matches_approval:
            print(
                "warning: the PR's files no longer match the approved diff: "
                + ", ".join(check.mismatches)
            )
    return EXIT_OK


def _list(args: argparse.Namespace) -> int:
    proposals = list_proposals(args.proposals_dir)
    if args.json:
        print(json.dumps({"proposals": [p.summary() for p in proposals]}, indent=2))
        return EXIT_OK
    for p in proposals:
        print(f"{p.id}  {p.status.value}  {p.finding.id}  {p.repo}  {p.title}")
    print(f"{len(proposals)} proposals in {args.proposals_dir}")
    return EXIT_OK


def _show(args: argparse.Namespace) -> int:
    p = load_proposal(args.proposals_dir, args.id)
    if args.json:
        print(json.dumps(p.summary(), indent=2))
        return EXIT_OK
    print(f"{p.id}  {p.status.value}  {p.title}")
    print(f"finding {p.finding.id} ({p.finding.kind.value} in {p.finding.experiment})")
    print(f"target {p.repo} {p.base_branch}, from {p.source}, by {', '.join(p.authors)}")
    print(f"content {p.content_hash()}")
    if p.approval is not None:
        valid = "" if p.approval_valid() else " (no longer valid: content changed)"
        print(f"approved by {p.approval.by} at {p.approval.at.isoformat()}{valid}")
    if p.rejection is not None:
        print(f"rejected by {p.rejection.by}: {p.rejection.reason}")
    if p.last_error:
        print(f"last error: {p.last_error}")
    print(f"\n{p.problem}\n\n{p.patch}", end="")
    return EXIT_OK


def _schema(_: argparse.Namespace) -> int:
    print(json.dumps(proposal_schema(), indent=2))
    return EXIT_OK


_HANDLERS = {
    "schema": _schema,
    "propose": _propose,
    "approve": _approve,
    "reject": _reject,
    "edit": _edit,
    "open-pr": _open_pr,
    "status": _status,
    "list": _list,
    "show": _show,
}
_READ_ONLY = {"list", "show", "schema"}


def run(args: argparse.Namespace) -> int:
    action = str(args.remediate_command)
    if action not in _READ_ONLY and not _enabled():
        return _err(f"remediation is off; set {ENABLE_ENV}=1 to enable it")
    try:
        return _HANDLERS[action](args)
    except RemediationError as exc:
        return _err(str(exc))


def add_parser(sub: Any, findings_dir: str) -> None:
    """Register ``tremor remediate`` on the main parser's subparsers."""
    rem = sub.add_parser(
        "remediate",
        help="propose fixes as diffs, sign them off, open draft PRs (off unless enabled)",
    )
    rem.set_defaults(func=run)
    actions = rem.add_subparsers(dest="remediate_command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--proposals-dir", default=DEFAULT_PROPOSALS_DIR, help="default: %(default)s"
        )
        p.add_argument("--json", action="store_true", help="print the result as JSON")

    propose = actions.add_parser("propose", help="draft a proposal for one finding")
    propose.add_argument("--finding", required=True, help="finding id from tremor findings")
    propose.add_argument("--repo", required=True, help="owner/name of the workload repository")
    propose.add_argument(
        "--file",
        action="append",
        required=True,
        help="path in the workload repository; repeat for more files",
    )
    propose.add_argument(
        "--source-dir", default=".", help="local checkout of the workload repository"
    )
    propose.add_argument("--base", default="main", help="base branch, default: %(default)s")
    propose.add_argument("--by", required=True, help="name of the person proposing")
    how = propose.add_mutually_exclusive_group()
    how.add_argument("--template", choices=["replicas", "pdb"], help="deterministic patch")
    how.add_argument(
        "--fix-command",
        metavar="CMD",
        help="your own command that writes the fix: JSON on stdin, "
        '{"title","problem","patch"} on stdout',
    )
    propose.add_argument(
        "--replicas", type=int, default=MIN_REPLICAS, help="for --template replicas"
    )
    propose.add_argument("--findings-dir", default=findings_dir, help="default: %(default)s")
    common(propose)

    approve_p = actions.add_parser("approve", help="sign off a proposal's exact content")
    approve_p.add_argument("id")
    approve_p.add_argument("--by", required=True, help="approver, not an author")
    approve_p.add_argument("--note")
    common(approve_p)

    reject_p = actions.add_parser("reject", help="decline a proposal with a reason")
    reject_p.add_argument("id")
    reject_p.add_argument("--by", required=True)
    reject_p.add_argument("--reason", required=True)
    common(reject_p)

    edit = actions.add_parser("edit", help="replace the diff; clears any approval")
    edit.add_argument("id")
    edit.add_argument("--patch-file", required=True)
    edit.add_argument("--by", required=True, help="name of the person editing")
    edit.add_argument("--source-dir", default=".", help="local checkout of the workload repo")
    common(edit)

    open_pr = actions.add_parser("open-pr", help="open an approved proposal as a draft PR")
    open_pr.add_argument("id")
    open_pr.add_argument("--dry-run", action="store_true", help="print it; send nothing")
    common(open_pr)

    status = actions.add_parser("status", help="show a proposal and its PR state")
    status.add_argument("id")
    common(status)

    list_p = actions.add_parser("list", help="list proposals")
    common(list_p)

    schema = actions.add_parser("schema", help="print the JSON Schema of a proposal")
    schema.set_defaults(json=False)

    show = actions.add_parser("show", help="show a proposal with its diff")
    show.add_argument("id")
    common(show)
