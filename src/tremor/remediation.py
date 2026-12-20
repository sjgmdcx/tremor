"""Remediation proposals: a finding, a diff for the workload's repository, and a sign-off.

A proposal is a record in ``tremor-proposals/<id>.json``. It carries the finding it
answers, the target repository and branch, a unified diff, and the Git blob ids of
every file before and after the diff. Its content hash covers all of that and the
title and problem text, so the approval is bound to exactly what the approver read.

Two rules are enforced here and nowhere else:

1. The approver must be named and must not be one of the proposal's authors. An
   author is whoever proposed it or later edited the diff.
2. Editing the diff clears the approval. Approval is checked by recomputing the
   hash, so a record changed by hand also stops counting as approved.

A run shows symptoms, not causes. Templates only cover known, mechanical patterns
(more replicas, a PodDisruptionBudget). Anything else comes from an agent the
operator configures, through the same stdin and stdout JSON contract as
``--draft-command``. Either way the result is only a proposal until a person
approves it. Tremor never merges.

Like experiment approvals, names here are records of a claim, not authentication.
Keep the proposals directory where only reviewers can write, such as a protected
branch.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
from collections.abc import Callable
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from tremor.findings import Finding, FindingKind
from tremor.patches import (
    PatchError,
    apply_patch,
    check_path,
    git_blob_sha,
    make_patch,
    parse_patch,
)

PROPOSAL_SCHEMA_VERSION = 1
DEFAULT_PROPOSALS_DIR = "tremor-proposals"
AGENT_TIMEOUT_SECONDS = 120.0
MAX_PATCH_CHARS = 64_000
MIN_REPLICAS = 2
MAX_REPLICAS = 10
_ID = re.compile(r"^p-[0-9a-f]{12}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_WORKLOAD_KINDS = ("Deployment", "StatefulSet")

RunFn = Callable[[list[str], bytes, float], tuple[int, bytes]]


class RemediationError(RuntimeError):
    """A proposal is invalid, or an action on it is not allowed."""


class _Model(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)


class FileChange(_Model):
    path: str
    #: Git blob id of the file before the change, or None for a new file.
    base_blob: str | None
    result_blob: str


class SignOff(_Model):
    by: str
    at: datetime
    content_hash: str
    note: str | None = None


class Rejection(_Model):
    by: str
    at: datetime
    reason: str


class PullRequestRef(_Model):
    number: int
    url: str
    branch: str
    opened_at: datetime


class ProposalStatus(str, Enum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    PR_OPEN = "pr_open"


class Proposal(_Model):
    schema_version: int = PROPOSAL_SCHEMA_VERSION
    id: str
    finding: Finding
    repo: str
    base_branch: str
    #: ``template:<name>`` or ``agent``.
    source: str
    authors: list[str]
    title: str
    problem: str
    patch: str
    files: list[FileChange]
    created_at: datetime
    approval: SignOff | None = None
    rejection: Rejection | None = None
    pull_request: PullRequestRef | None = None
    last_error: str | None = None

    def content_hash(self) -> str:
        """SHA-256 over everything an approver signs off."""
        body = {
            "schemaVersion": self.schema_version,
            "id": self.id,
            "findingId": self.finding.id,
            "repo": self.repo,
            "baseBranch": self.base_branch,
            "source": self.source,
            "authors": self.authors,
            "title": self.title,
            "problem": self.problem,
            "patch": self.patch,
            "files": [f.model_dump(by_alias=True) for f in self.files],
        }
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def is_author(self, name: str) -> bool:
        return name.strip().casefold() in {a.casefold() for a in self.authors}

    def approval_valid(self) -> bool:
        return (
            self.rejection is None
            and self.approval is not None
            and not self.is_author(self.approval.by)
            and self.approval.content_hash == self.content_hash()
        )

    @property
    def status(self) -> ProposalStatus:
        if self.rejection is not None:
            return ProposalStatus.REJECTED
        if self.pull_request is not None:
            return ProposalStatus.PR_OPEN
        if self.approval_valid():
            return ProposalStatus.APPROVED
        return ProposalStatus.PROPOSED

    def summary(self) -> dict[str, Any]:
        """The record plus derived fields, for ``--json`` output and the console."""
        data = self.model_dump(mode="json", by_alias=True)
        data["status"] = self.status.value
        data["contentHash"] = self.content_hash()
        data["approvalValid"] = self.approval_valid()
        return data


def proposal_schema() -> dict[str, Any]:
    """JSON Schema of a proposal as ``--json`` prints it: the record plus derived fields."""
    schema = Proposal.model_json_schema(by_alias=True, mode="serialization")
    props = schema["properties"]
    props["status"] = {"enum": [s.value for s in ProposalStatus], "title": "Status"}
    props["contentHash"] = {"type": "string", "title": "Contenthash"}
    props["approvalValid"] = {"type": "boolean", "title": "Approvalvalid"}
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **schema}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _name(value: str, what: str) -> str:
    name = value.strip()
    if not name:
        raise RemediationError(f"{what} name is required")
    return name


def _file_changes(base_files: dict[str, str], patch: str) -> list[FileChange]:
    try:
        result = apply_patch(patch, base_files)
    except PatchError as exc:
        raise RemediationError(f"patch does not apply to the base files: {exc}") from exc
    changes: list[FileChange] = []
    for path in sorted(result):
        before = base_files.get(path)
        if before is not None and before == result[path]:
            raise RemediationError(f"{path}: patch makes no change")
        changes.append(
            FileChange(
                path=path,
                base_blob=git_blob_sha(before) if before is not None else None,
                result_blob=git_blob_sha(result[path]),
            )
        )
    return changes


def create_proposal(
    finding: Finding,
    *,
    repo: str,
    base_branch: str,
    source: str,
    proposed_by: str,
    title: str,
    problem: str,
    base_files: dict[str, str],
    patch: str,
    now: datetime | None = None,
) -> Proposal:
    """Check that the patch applies to ``base_files`` and build a proposed record."""
    if not _REPO.match(repo):
        raise RemediationError("repo must be written as owner/name")
    if not base_branch.strip():
        raise RemediationError("a base branch is required")
    author = _name(proposed_by, "proposer")
    files = _file_changes(base_files, patch)
    key = "\x1f".join([finding.id, repo, base_branch, patch])
    return Proposal(
        id="p-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12],
        finding=finding,
        repo=repo,
        base_branch=base_branch,
        source=source,
        authors=[author],
        title=title,
        problem=problem,
        patch=patch,
        files=files,
        created_at=now or _now(),
    )


def approve(
    proposal: Proposal, *, by: str, note: str | None = None, now: datetime | None = None
) -> Proposal:
    """Gate 1: a named approver who is not an author signs off this exact content."""
    approver = _name(by, "an approver")
    if proposal.rejection is not None:
        raise RemediationError(f"{proposal.id} was rejected and cannot be approved")
    if proposal.pull_request is not None:
        raise RemediationError(f"{proposal.id} already has a pull request")
    if proposal.is_author(approver):
        raise RemediationError(
            f"{approver} wrote or edited this proposal; the approver must be someone who "
            "differs from every author"
        )
    signoff = SignOff(
        by=approver, at=now or _now(), content_hash=proposal.content_hash(), note=note
    )
    return proposal.model_copy(update={"approval": signoff, "last_error": None})


def reject(proposal: Proposal, *, by: str, reason: str, now: datetime | None = None) -> Proposal:
    who = _name(by, "a reviewer")
    if not reason.strip():
        raise RemediationError("a reason is required to reject a proposal")
    if proposal.pull_request is not None:
        raise RemediationError(f"{proposal.id} already has a pull request; close it there")
    rejection = Rejection(by=who, at=now or _now(), reason=reason.strip())
    return proposal.model_copy(update={"rejection": rejection, "approval": None})


def edit_patch(proposal: Proposal, patch: str, *, by: str, base_files: dict[str, str]) -> Proposal:
    """Replace the diff. The editor becomes an author and any approval is cleared."""
    editor = _name(by, "an editor")
    if proposal.rejection is not None:
        raise RemediationError(f"{proposal.id} was rejected; propose a new fix instead")
    if proposal.pull_request is not None:
        raise RemediationError(f"{proposal.id} already has a pull request; change it there")
    files = _file_changes(base_files, patch)
    authors = list(proposal.authors)
    if not proposal.is_author(editor):
        authors.append(editor)
    return proposal.model_copy(
        update={
            "patch": patch,
            "files": files,
            "authors": authors,
            "approval": None,
            "last_error": None,
        }
    )


def require_approved(proposal: Proposal) -> SignOff:
    """Return the sign-off if it still matches the content, else raise."""
    if proposal.rejection is not None:
        raise RemediationError(f"{proposal.id} was rejected by {proposal.rejection.by}")
    if proposal.approval is None:
        raise RemediationError(f"{proposal.id} is not approved")
    if proposal.is_author(proposal.approval.by):
        raise RemediationError(
            f"{proposal.id} is signed off by {proposal.approval.by}, who is an author"
        )
    if proposal.approval.content_hash != proposal.content_hash():
        raise RemediationError(
            f"{proposal.id} has changed since {proposal.approval.by} approved it; "
            "it needs a fresh approval"
        )
    return proposal.approval


# Storage


def _proposal_path(proposals_dir: Path | str, proposal_id: str) -> Path:
    if not _ID.match(proposal_id):
        raise RemediationError(f"not a proposal id: {proposal_id!r}")
    return Path(proposals_dir) / f"{proposal_id}.json"


def save_proposal(proposal: Proposal, proposals_dir: Path | str) -> Path:
    path = _proposal_path(proposals_dir, proposal.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = proposal.model_dump_json(indent=2, by_alias=True) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def load_proposal(proposals_dir: Path | str, proposal_id: str) -> Proposal:
    path = _proposal_path(proposals_dir, proposal_id)
    try:
        proposal = Proposal.model_validate_json(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RemediationError(f"no proposal {proposal_id} in {proposals_dir}") from exc
    except ValidationError as exc:
        raise RemediationError(f"proposal {path} is unreadable: {exc}") from exc
    if proposal.schema_version != PROPOSAL_SCHEMA_VERSION:
        raise RemediationError(f"proposal {path} has unknown schemaVersion")
    if proposal.id != proposal_id:
        raise RemediationError(f"proposal {path} holds a different id")
    return proposal


def list_proposals(proposals_dir: Path | str) -> list[Proposal]:
    root = Path(proposals_dir)
    if not root.is_dir():
        return []
    out: list[Proposal] = []
    for path in sorted(root.glob("p-*.json")):
        try:
            out.append(load_proposal(root, path.stem))
        except RemediationError:
            continue
    return out


def read_base_files(source_dir: Path | str, paths: list[str]) -> dict[str, str]:
    """Read files from a local checkout of the workload repository.

    A path that does not exist is left out, so a template or agent may create it.
    """
    root = Path(source_dir).resolve()
    files: dict[str, str] = {}
    for rel in paths:
        try:
            check_path(rel)
        except PatchError as exc:
            raise RemediationError(str(exc)) from exc
        full = (root / rel).resolve()
        if not full.is_relative_to(root):
            raise RemediationError(f"{rel} resolves outside {source_dir}")
        if full.is_file():
            files[rel] = full.read_text(encoding="utf-8")
    return files


# Templates


def default_template_for(kind: FindingKind) -> str | None:
    """The template that fits a finding kind, if any. Most kinds need a person to choose."""
    return "replicas" if kind is FindingKind.SINGLE_REPLICA else None


def _one_file(base_files: dict[str, str]) -> tuple[str, str]:
    if len(base_files) != 1:
        raise RemediationError("a template works on exactly one file: the workload manifest")
    return next(iter(base_files.items()))


def _one_workload(path: str, text: str) -> dict[str, Any]:
    try:
        docs = [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]
    except yaml.YAMLError as exc:
        raise RemediationError(f"{path} is not valid YAML: {exc}") from exc
    workloads = [d for d in docs if d.get("kind") in _WORKLOAD_KINDS]
    if not workloads:
        raise RemediationError(f"{path} has no Deployment or StatefulSet")
    if len(workloads) != 1:
        raise RemediationError(f"{path} must hold exactly one Deployment or StatefulSet")
    return workloads[0]


def _replicas_change(path: str, text: str, count: int) -> tuple[str, str, str]:
    if not MIN_REPLICAS <= count <= MAX_REPLICAS:
        raise RemediationError(f"replicas must be between {MIN_REPLICAS} and {MAX_REPLICAS}")
    workload = _one_workload(path, text)
    spec = workload.get("spec") or {}
    if spec.get("replicas") != 1:
        raise RemediationError(f"{path}: the template only changes an explicit replicas: 1")
    pattern = re.compile(r"^(\s+)replicas:\s*1\s*$", re.MULTILINE)
    matches = pattern.findall(text)
    if len(matches) != 1:
        raise RemediationError(f"{path}: expected exactly one 'replicas: 1' line")
    after = pattern.sub(lambda m: f"{m.group(1)}replicas: {count}", text, count=1)
    name = str((workload.get("metadata") or {}).get("name", "workload"))
    title = f"Run {count} replicas of {name}"
    problem = (
        f"Tremor saw {name} running as a single replica, so losing one pod left no pod to "
        f"serve. This raises spec.replicas from 1 to {count}. Check that the workload is "
        "safe to run more than once (sessions, leader election, jobs) before approving."
    )
    return title, problem, after


def _pdb_change(path: str, text: str) -> tuple[str, str, str, str]:
    workload = _one_workload(path, text)
    meta = workload.get("metadata") or {}
    name = str(meta.get("name", "workload"))
    labels = ((workload.get("spec") or {}).get("selector") or {}).get("matchLabels")
    if not isinstance(labels, dict) or not labels:
        raise RemediationError(f"{path}: the workload has no spec.selector.matchLabels")
    pdb: dict[str, Any] = {
        "apiVersion": "policy/v1",
        "kind": "PodDisruptionBudget",
        "metadata": {"name": f"{name}-pdb"},
        "spec": {"minAvailable": 1, "selector": {"matchLabels": labels}},
    }
    if "namespace" in meta:
        pdb["metadata"]["namespace"] = meta["namespace"]
    pure = PurePosixPath(path)
    new_path = str(pure.with_name(f"{pure.stem}-pdb{pure.suffix or '.yaml'}"))
    title = f"Add a PodDisruptionBudget for {name}"
    problem = (
        f"This keeps at least one {name} pod during voluntary disruptions such as node "
        "drains and evictions. It does not stop a direct pod delete, so it will not change "
        "the result of a pod-delete experiment on its own. With one replica it can block "
        "drains entirely."
    )
    return title, problem, new_path, yaml.safe_dump(pdb, sort_keys=False)


def propose_from_template(
    template: str,
    finding: Finding,
    *,
    repo: str,
    base_branch: str,
    proposed_by: str,
    base_files: dict[str, str],
    replicas: int = MIN_REPLICAS,
    now: datetime | None = None,
) -> Proposal:
    """Build a proposal from a deterministic template."""
    if template not in ("replicas", "pdb"):
        raise RemediationError(f"unknown template {template!r}; known: replicas, pdb")
    path, text = _one_file(base_files)
    if template == "replicas":
        title, problem, after = _replicas_change(path, text, replicas)
        patch = make_patch({path: (text, after)})
    else:
        title, problem, new_path, content = _pdb_change(path, text)
        if new_path in base_files:
            raise RemediationError(f"{new_path} already exists")
        patch = make_patch({new_path: (None, content)})
    return create_proposal(
        finding,
        repo=repo,
        base_branch=base_branch,
        source=f"template:{template}",
        proposed_by=proposed_by,
        title=title,
        problem=problem,
        base_files=base_files,
        patch=patch,
        now=now,
    )


# Agent-written fixes


class FixDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    problem: str = Field(min_length=1, max_length=2000)
    patch: str = Field(min_length=1, max_length=MAX_PATCH_CHARS)


class PatchAuthor(Protocol):
    def write_fix(self, finding: Finding, repo: str, files: dict[str, str]) -> FixDraft: ...


def _default_run(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes]:
    try:
        completed = subprocess.run(  # noqa: S603 (argv from the operator's own command, no shell)
            argv, input=stdin, capture_output=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RemediationError(f"fix command failed to run: {exc}") from exc
    return completed.returncode, completed.stdout


class CommandPatchAuthor:
    """Runs the operator's own command, as ``--draft-command`` does for tracker items.

    Input on stdin: the finding (no report paths), the repository, and the files the
    operator named. Output on stdout: ``{"title", "problem", "patch"}``. The command
    is split with shlex and run without a shell. Tremor does not name a provider.
    """

    def __init__(self, command: str, run: RunFn | None = None) -> None:
        argv = shlex.split(command)
        if not argv:
            raise RemediationError("fix command is empty")
        self._argv = argv
        self._run = run or _default_run

    def write_fix(self, finding: Finding, repo: str, files: dict[str, str]) -> FixDraft:
        payload = {
            "finding": {
                "id": finding.id,
                "kind": finding.kind.value,
                "experiment": finding.experiment,
                "context": finding.context,
                "occurrences": finding.occurrences,
                "firstSeen": finding.first_seen,
                "lastSeen": finding.last_seen,
            },
            "repo": repo,
            "files": [{"path": p, "content": files[p]} for p in sorted(files)],
            "note": "Tremor observed symptoms, not causes. Return a unified diff.",
        }
        code, out = self._run(
            self._argv, json.dumps(payload).encode("utf-8"), AGENT_TIMEOUT_SECONDS
        )
        if code != 0:
            raise RemediationError(f"fix command exited with {code}")
        text = out.decode("utf-8", errors="replace")
        try:
            return FixDraft.model_validate_json(text)
        except ValidationError as exc:
            errors = exc.errors()
            if errors and errors[0]["type"] == "json_invalid":
                raise RemediationError("fix command output is not valid JSON") from exc
            raise RemediationError(f"fix failed validation: {errors[0]['msg']}") from exc


def _refuse_secrets(files: dict[str, str]) -> None:
    for path, text in files.items():
        try:
            docs = list(yaml.safe_load_all(text))
        except yaml.YAMLError:
            continue
        if any(isinstance(d, dict) and d.get("kind") == "Secret" for d in docs):
            raise RemediationError(f"{path} holds a Kubernetes Secret and is never sent")


def propose_from_agent(
    author: PatchAuthor,
    finding: Finding,
    *,
    repo: str,
    base_branch: str,
    proposed_by: str,
    base_files: dict[str, str],
    now: datetime | None = None,
) -> Proposal:
    """Ask the configured agent for a fix and turn it into a proposal.

    The agent may change only the files it was given, and may add new files only in
    the same directories. A failure is raised, never replaced by a template.
    """
    if not base_files:
        raise RemediationError("name at least one existing file for the agent to work on")
    _refuse_secrets(base_files)
    draft = author.write_fix(finding, repo, dict(base_files))
    try:
        touched = parse_patch(draft.patch)
    except PatchError as exc:
        raise RemediationError(f"agent patch is not usable: {exc}") from exc
    dirs = {str(PurePosixPath(p).parent) for p in base_files}
    for fp in touched:
        allowed = str(PurePosixPath(fp.path).parent) in dirs if fp.is_new else fp.path in base_files
        if not allowed:
            raise RemediationError(f"agent patch changes {fp.path}, which it was not given")
    return create_proposal(
        finding,
        repo=repo,
        base_branch=base_branch,
        source="agent",
        proposed_by=proposed_by,
        title=draft.title,
        problem=draft.problem,
        base_files=base_files,
        patch=draft.patch,
        now=now,
    )
