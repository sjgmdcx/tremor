"""``tremor github-run``: the steps the run workflow calls, and a read-back.

``start`` and ``finish`` run inside the workflow job, after GitHub has let the job
through its protected environment. ``show`` reads a request from anywhere.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from tremor.approval import file_hash
from tremor.github_runs import (
    TOKEN_ENV,
    GitHubRunConfig,
    GitHubRunError,
    GitHubRuns,
    ProjectConfig,
)
from tremor.toolconfig import ToolConfig, ToolConfigError, allowed_names, load_tool_config

ALLOWED_CONTEXTS_ENV = "TREMOR_ALLOWED_CONTEXTS"
APPROVERS_ENV = "TREMOR_APPROVERS"
EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2


def add_parser(sub: Any) -> None:
    parser = sub.add_parser(
        "github-run", help="steps for GitHub-hosted runs behind a protected environment"
    )
    steps = parser.add_subparsers(dest="github_run_step", required=True)

    def common(step: argparse.ArgumentParser) -> None:
        step.add_argument("--repo", required=True, help="owner/name of the request repository")
        step.add_argument("--request", type=int, required=True, help="request issue number")
        step.add_argument("--project-owner", help="GitHub Project owner, if one is used")
        step.add_argument("--project-number", type=int, help="GitHub Project number")
        step.add_argument(
            "--project-owner-type", choices=["org", "user"], default="org", help="%(default)s"
        )

    start = steps.add_parser("start", help="check the request against this run, mark running")
    common(start)
    start.add_argument("--run-id", type=int, required=True, help="this workflow run's id")
    start.add_argument(
        "--gate",
        choices=["environment", "label"],
        default="environment",
        help="environment: the run was dispatched and a reviewer approved the deployment. "
        "label: an approver added the approve label (default: %(default)s)",
    )
    start.add_argument("--file", help="environment gate: the checked-out experiment file")
    start.add_argument("--context", help="environment gate: kubeconfig context for the run")
    start.add_argument("--file-hash", help="environment gate: the hash the request was for")
    start.add_argument("--approver", help="label gate: the login that added the label")
    start.add_argument(
        "--approvers",
        help="label gate: comma-separated logins allowed to approve "
        f"(default: ${APPROVERS_ENV}, else approvals.approvers in the tool config)",
    )
    start.add_argument(
        "--github-output",
        help="label gate: append file= and context= lines here for later steps",
    )
    start.add_argument(
        "--allow-context",
        action="append",
        default=[],
        metavar="CONTEXT",
        help=f"a context this workflow may target. Repeat for several. Default: the "
        f"comma-separated list in ${ALLOWED_CONTEXTS_ENV}, else allowedContexts in the tool config",
    )
    start.set_defaults(func=_cmd_start)

    finish = steps.add_parser("finish", help="record the outcome from tremor run --json")
    common(finish)
    finish.add_argument("--run-id", type=int, required=True, help="this workflow run's id")
    finish.add_argument(
        "--summary", help="file holding tremor run --json output. Missing means failed"
    )
    finish.set_defaults(func=_cmd_finish)

    show = steps.add_parser("show", help="read a request back as JSON")
    common(show)
    show.set_defaults(func=_cmd_show)


def _runs(args: argparse.Namespace) -> GitHubRuns | None:
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        print(f"set {TOKEN_ENV} to a token for {args.repo}", file=sys.stderr)
        return None
    project = None
    if args.project_owner or args.project_number:
        if not (args.project_owner and args.project_number):
            print("--project-owner and --project-number go together", file=sys.stderr)
            return None
        project = ProjectConfig(
            owner=args.project_owner,
            number=args.project_number,
            owner_type=args.project_owner_type,
        )
    try:
        return GitHubRuns(GitHubRunConfig(repo=args.repo, project=project), token)
    except GitHubRunError as exc:
        print(f"github-run: {exc}", file=sys.stderr)
        return None


def _tool_config() -> ToolConfig:
    """The tool config, or the empty defaults when it cannot be read (said on stderr)."""
    try:
        return load_tool_config()
    except ToolConfigError as exc:
        print(f"tool config ignored: {exc}", file=sys.stderr)
        return ToolConfig()


def _allowed(args: argparse.Namespace) -> list[str]:
    if args.allow_context:
        return list(args.allow_context)
    raw = os.environ.get(ALLOWED_CONTEXTS_ENV, "")
    names = [name.strip() for name in raw.split(",") if name.strip()]
    return names or allowed_names(_tool_config().allowed_contexts)


def _cmd_start(args: argparse.Namespace) -> int:
    runs = _runs(args)
    if runs is None:
        return EXIT_USAGE
    if args.gate == "label":
        return _start_on_label(args, runs)
    if not (args.file and args.context and args.file_hash):
        print("the environment gate needs --file, --context and --file-hash", file=sys.stderr)
        return EXIT_USAGE
    path = Path(args.file)
    try:
        actual = file_hash(path)
    except OSError as exc:
        print(f"github-run start: cannot read {path}: {exc}", file=sys.stderr)
        return EXIT_FAILED
    if actual != args.file_hash:
        print(
            "github-run start: the checked-out file does not have the requested hash",
            file=sys.stderr,
        )
        return EXIT_FAILED
    try:
        req = runs.start(
            args.request,
            run_id=args.run_id,
            file=args.file,
            context=args.context,
            file_hash=actual,
            allowed_contexts=_allowed(args),
        )
    except GitHubRunError as exc:
        print(f"github-run start refused: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(req.to_json(), sort_keys=True))
    return EXIT_OK


def _start_on_label(args: argparse.Namespace, runs: GitHubRuns) -> int:
    if not args.approver:
        print("the label gate needs --approver", file=sys.stderr)
        return EXIT_USAGE
    raw = args.approvers if args.approvers is not None else os.environ.get(APPROVERS_ENV, "")
    approvers = [name.strip() for name in raw.split(",") if name.strip()]
    if not approvers and args.approvers is None:
        approvers = list(_tool_config().approvals.approvers)
    if not approvers:
        print(
            f"no approvers: set --approvers, {APPROVERS_ENV} or approvals.approvers in the "
            "tool config",
            file=sys.stderr,
        )
        return EXIT_USAGE
    try:
        req = runs.start_on_label(
            args.request,
            run_id=args.run_id,
            approver=args.approver,
            approvers=approvers,
            hash_file=file_hash,
            allowed_contexts=_allowed(args),
        )
    except GitHubRunError as exc:
        print(f"github-run start refused: {exc}", file=sys.stderr)
        return EXIT_FAILED
    if args.github_output:
        # Both values were checked against plain-name patterns when the request was made.
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"file={req.file}\ncontext={req.context}\n")
    print(json.dumps(req.to_json(), sort_keys=True))
    return EXIT_OK


def _cmd_finish(args: argparse.Namespace) -> int:
    runs = _runs(args)
    if runs is None:
        return EXIT_USAGE
    summary: object = None
    if args.summary:
        try:
            lines = Path(args.summary).read_text(encoding="utf-8").splitlines()
            last = next((line for line in reversed(lines) if line.strip()), "")
            summary = json.loads(last) if last else None
        except (OSError, ValueError):
            summary = None
    try:
        req = runs.finish(args.request, run_id=args.run_id, summary=summary)
    except GitHubRunError as exc:
        print(f"github-run finish: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(req.to_json(), sort_keys=True))
    return EXIT_OK


def _cmd_show(args: argparse.Namespace) -> int:
    runs = _runs(args)
    if runs is None:
        return EXIT_USAGE
    try:
        req = runs.read(args.request)
    except GitHubRunError as exc:
        print(f"github-run show: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(req.to_json(), sort_keys=True))
    return EXIT_OK
