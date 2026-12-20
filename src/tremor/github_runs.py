"""GitHub-hosted runs: an agent asks, a person approves in GitHub, a workflow runs.

The agent never runs the experiment itself. It asks for a run, and Tremor:

1. opens a request issue in a private repository, with the experiment, file, context
   and file hash, and places it on a GitHub Project if one is configured;
2. dispatches a workflow whose job uses a protected environment, so GitHub holds the
   job until a required reviewer approves the deployment.

That review is the gate. GitHub checks who the reviewer is, which Tremor's own
approval records cannot. The issue and the Project item are only the view.

The workflow's first step (:meth:`GitHubRuns.start`) refuses unless the request
matches the run it is in, the checked-out file has the requested hash, the context
is on the workflow's own allowlist, and the run has an approving review and no
rejection. It marks the request running, so a request starts once. The last step
(:meth:`GitHubRuns.finish`) records the outcome. :meth:`GitHubRuns.read` reads it
back, and settles requests whose run ended without a result.

The state lives in a hidden marker in the issue body. Labels and the Project's
Status field mirror it. A final state is never changed.
"""

from __future__ import annotations

import contextlib
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

GITHUB_API = "https://api.github.com"
TOKEN_ENV = "TREMOR_GITHUB_TOKEN"  # noqa: S105 (a variable name, not a secret)
REQUEST_LABEL = "tremor-run"
STATE_LABEL_PREFIX = "tremor-run/"
#: The label gate: a named approver adds this label to the request issue.
APPROVE_LABEL = "tremor-run/approve"
GATES = ("environment", "label")
MARKER_VERSION = 1

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]

_MARKER = re.compile(r"<!-- tremor-run-request: (\{[^\n]*?\}) -->")
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,255}$")
_SAFE_CONTEXT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:/-]{0,252}$")
_SAFE_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_SAFE_WHO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,99}$")
_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_SUMMARY_WORD = re.compile(r"^[a-z][a-z-]{0,39}$")
_WAITING = frozenset({"queued", "waiting", "requested", "pending"})


class GitHubRunError(Exception):
    """A request could not be made, read or moved on, with the reason."""


class RequestState(str, Enum):
    AWAITING_APPROVAL = "awaiting-approval"
    RUNNING = "running"
    HELD = "held"
    REFUTED = "refuted"
    ABORTED = "aborted"
    FAILED = "failed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


FINAL_STATES = frozenset(
    {
        RequestState.HELD,
        RequestState.REFUTED,
        RequestState.ABORTED,
        RequestState.FAILED,
        RequestState.REJECTED,
        RequestState.CANCELLED,
    }
)

#: The Project's Status field must have an option with each of these names.
PROJECT_OPTIONS: dict[RequestState, str] = {
    RequestState.AWAITING_APPROVAL: "Awaiting approval",
    RequestState.RUNNING: "Running",
    RequestState.HELD: "Held",
    RequestState.REFUTED: "Refuted",
    RequestState.ABORTED: "Aborted",
    RequestState.FAILED: "Failed",
    RequestState.REJECTED: "Rejected",
    RequestState.CANCELLED: "Cancelled",
}

#: Issues for runs that went ahead close as completed. The rest close as not planned.
_CLOSED_COMPLETED = frozenset({RequestState.HELD, RequestState.REFUTED, RequestState.ABORTED})


@dataclass(frozen=True)
class ProjectConfig:
    owner: str
    number: int
    owner_type: str = "org"  # "org" or "user"
    status_field: str = "Status"

    def base(self) -> str:
        kind = {"org": "orgs", "user": "users"}.get(self.owner_type)
        if kind is None:
            raise GitHubRunError("project owner type must be org or user")
        return f"/{kind}/{self.owner}/projectsV2/{self.number}"


@dataclass(frozen=True)
class GitHubRunConfig:
    repo: str
    workflow: str = "tremor-run.yml"
    ref: str = "main"
    project: ProjectConfig | None = None
    #: "environment": dispatch now, a required reviewer approves the deployment.
    #: "label": a named approver adds APPROVE_LABEL, which starts the workflow.
    gate: str = "environment"


@dataclass
class RunRequest:
    number: int
    issue_url: str
    state: RequestState
    experiment: str
    file: str
    context: str
    file_hash: str
    run_id: int | None = None
    run_url: str | None = None
    approved_by: list[str] = field(default_factory=list)
    rejected_by: list[str] = field(default_factory=list)
    waiting_on: list[str] = field(default_factory=list)
    verdict: str | None = None
    note: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "request": self.number,
            "issueUrl": self.issue_url,
            "state": self.state.value,
            "experiment": self.experiment,
            "file": self.file,
            "fileHash": self.file_hash,
            "runId": self.run_id,
            "runUrl": self.run_url,
            "approvedBy": self.approved_by,
            "rejectedBy": self.rejected_by,
            "waitingOn": self.waiting_on,
            "verdict": self.verdict,
            "note": self.note,
        }


def parse_request(body: str | None) -> dict[str, Any] | None:
    """Return the request marker in an issue body, or None if there is not exactly one."""
    found = _MARKER.findall(body or "")
    if len(found) != 1:
        return None
    try:
        data = json.loads(found[0])
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("v") != MARKER_VERSION:
        return None
    return data


def check_repo_path(path: str) -> str:
    """A repository-relative path with no traversal and nothing a shell would act on."""
    parts = path.split("/")
    if not _SAFE_PATH.match(path) or any(p in ("", ".", "..") for p in parts):
        raise GitHubRunError(f"file path {path!r} must be a plain path inside the repository")
    return path


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect, so the token is only ever sent to GITHUB_API."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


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
            raise GitHubRunError(f"GitHub answered {exc.code} with a redirect; refused") from exc
        return exc.code, exc.read()
    except OSError as exc:
        raise GitHubRunError(f"could not reach GitHub: {exc}") from exc


def _logins(reviews: object, state: str) -> list[str]:
    found: list[str] = []
    if isinstance(reviews, list):
        for review in reviews:
            if not isinstance(review, dict) or review.get("state") != state:
                continue
            user = review.get("user")
            login = user.get("login") if isinstance(user, dict) else None
            if isinstance(login, str) and login not in found:
                found.append(login)
    return found


def _option_name(option: dict[str, Any]) -> str | None:
    name = option.get("name")
    if isinstance(name, dict):
        name = name.get("raw") or name.get("name")
    return name if isinstance(name, str) else None


def _outcome(summary: object) -> tuple[RequestState, str | None]:
    if not isinstance(summary, dict):
        return RequestState.FAILED, None
    status, verdict = summary.get("status"), summary.get("verdict")
    verdict_text = verdict if isinstance(verdict, str) else None
    if status == "aborted":
        return RequestState.ABORTED, verdict_text
    if status == "completed" and verdict == "held":
        return RequestState.HELD, verdict_text
    if status == "completed" and verdict == "refuted":
        return RequestState.REFUTED, verdict_text
    return RequestState.FAILED, verdict_text


class GitHubRuns:
    """Requests, starts, finishes and reads GitHub-hosted runs in one repository."""

    def __init__(
        self, config: GitHubRunConfig, token: str, transport: Transport | None = None
    ) -> None:
        if config.repo.count("/") != 1 or not all(config.repo.split("/")):
            raise GitHubRunError("repo must be written as owner/name")
        if not token:
            raise GitHubRunError(f"a token is needed; set {TOKEN_ENV}")
        if config.gate not in GATES:
            raise GitHubRunError("gate must be environment or label")
        self.config = config
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tremor",
        }
        self._send = transport or _default_transport
        self._options: dict[str, str] | None = None
        self._status_field_id: int | None = None

    # HTTP

    def _call(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> tuple[int, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = dict(self._headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, data = self._send(method, f"{GITHUB_API}{path}", headers, body)
        try:
            parsed: Any = json.loads(data) if data else None
        except ValueError:
            parsed = None
        return status, parsed

    def _expect(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        status, data = self._call(method, path, payload)
        if status >= 400:
            raise GitHubRunError(f"GitHub {method} {path} returned {status}")
        return data

    def _repo(self, tail: str = "") -> str:
        return f"/repos/{self.config.repo}{tail}"

    # Project

    def _resolve_options(self) -> dict[str, str]:
        project = self.config.project
        if project is None:
            raise GitHubRunError("no project is configured")
        if self._options is not None:
            return self._options
        fields = self._expect("GET", f"{project.base()}/fields")
        status_field = next(
            (
                f
                for f in fields or []
                if isinstance(f, dict)
                and f.get("name") == project.status_field
                and f.get("data_type") == "single_select"
            ),
            None,
        )
        if status_field is None:
            raise GitHubRunError(
                f"project {project.owner}/{project.number} has no single-select field "
                f"named {project.status_field!r}"
            )
        options = {
            name: str(opt["id"])
            for opt in status_field.get("options") or []
            if isinstance(opt, dict) and (name := _option_name(opt)) is not None
        }
        missing = [name for name in PROJECT_OPTIONS.values() if name not in options]
        if missing:
            raise GitHubRunError(
                f"project field {project.status_field!r} needs options named: " + ", ".join(missing)
            )
        self._options = options
        self._status_field_id = int(status_field["id"])
        return options

    def _set_project_status(self, marker: dict[str, Any], state: RequestState) -> None:
        project = self.config.project
        item = marker.get("projectItemId")
        if project is None or not isinstance(item, int):
            return
        option = self._resolve_options()[PROJECT_OPTIONS[state]]
        self._expect(
            "PATCH",
            f"{project.base()}/items/{item}",
            {"fields": [{"id": self._status_field_id, "value": option}]},
        )

    # Issue

    def _render(self, marker: dict[str, Any]) -> str:
        run = marker.get("runUrl")
        if marker.get("gate") == "label":
            how = (
                "Nothing runs until a named approver adds the label "
                f"`{APPROVE_LABEL}` to this issue. Close the issue to reject the request."
            )
        else:
            how = (
                "Nothing runs until a required reviewer approves the deployment on the "
                "workflow run. That review is the gate. This issue only tracks it."
            )
        lines = [
            "**Tremor run request.** An agent asked to run an approved experiment. " + how,
            "",
            f"- Experiment: `{marker['experiment']}`",
            f"- File: `{marker['file']}`",
            f"- Context: `{marker['context']}`",
            f"- File hash: `{marker['fileHash']}`",
            f"- Requested by: `{marker['requestedBy']}`",
            f"- Workflow run: {run if isinstance(run, str) else 'not dispatched yet'}",
            f"- State: **{marker['state']}**",
        ]
        if marker.get("approvedBy"):
            lines.append("- Approved by: " + ", ".join(marker["approvedBy"]))
        if marker.get("rejectedBy"):
            lines.append("- Rejected by: " + ", ".join(marker["rejectedBy"]))
        # Escape ">" so no value can close the comment early. JSON reads it back as ">".
        encoded = json.dumps(marker, sort_keys=True).replace(">", "\\u003e")
        lines += ["", f"<!-- tremor-run-request: {encoded} -->"]
        return "\n".join(lines)

    def _labels(self, issue: dict[str, Any], state: RequestState) -> list[str]:
        keep = [
            name
            for label in issue.get("labels") or []
            if isinstance(label, dict)
            and isinstance(name := label.get("name"), str)
            and name != REQUEST_LABEL
            and not name.startswith(STATE_LABEL_PREFIX)
        ]
        return [*keep, REQUEST_LABEL, STATE_LABEL_PREFIX + state.value]

    def _save(self, number: int, issue: dict[str, Any], marker: dict[str, Any]) -> None:
        state = RequestState(marker["state"])
        payload: dict[str, Any] = {
            "body": self._render(marker),
            "labels": self._labels(issue, state),
        }
        if state in FINAL_STATES:
            payload["state"] = "closed"
            payload["state_reason"] = "completed" if state in _CLOSED_COMPLETED else "not_planned"
        self._expect("PATCH", self._repo(f"/issues/{number}"), payload)
        self._set_project_status(marker, state)

    def _comment(self, number: int, text: str) -> None:
        self._expect("POST", self._repo(f"/issues/{number}/comments"), {"body": text})

    def _load(self, number: int) -> tuple[dict[str, Any], dict[str, Any]]:
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise GitHubRunError("request must be a positive issue number")
        issue = self._expect("GET", self._repo(f"/issues/{number}"))
        marker = parse_request(issue.get("body") if isinstance(issue, dict) else None)
        if marker is None:
            raise GitHubRunError(f"issue {number} is not a Tremor run request")
        try:
            RequestState(marker.get("state"))
        except ValueError as exc:
            raise GitHubRunError(f"issue {number} has an unknown request state") from exc
        return issue, marker

    def _request(self, issue: dict[str, Any], marker: dict[str, Any], **extra: Any) -> RunRequest:
        return RunRequest(
            number=int(issue["number"]),
            issue_url=str(issue.get("html_url", "")),
            state=RequestState(marker["state"]),
            experiment=marker["experiment"],
            file=marker["file"],
            context=marker["context"],
            file_hash=marker["fileHash"],
            run_id=marker.get("runId"),
            run_url=marker.get("runUrl"),
            approved_by=list(marker.get("approvedBy") or []),
            rejected_by=list(marker.get("rejectedBy") or []),
            verdict=marker.get("verdict"),
            note=marker.get("note"),
            **extra,
        )

    # Steps

    def request_run(
        self,
        *,
        experiment: str,
        file: str,
        context: str,
        file_hash: str,
        requested_by: str,
    ) -> RunRequest:
        """Open the request issue and dispatch the workflow. Nothing runs until approval."""
        check_repo_path(file)
        if not _HASH.match(file_hash):
            raise GitHubRunError("file hash must be sha256: followed by 64 hex digits")
        if not _SAFE_CONTEXT.match(context):
            raise GitHubRunError(f"context {context!r} is not a plain context name")
        if not _SAFE_NAME.match(experiment):
            raise GitHubRunError(f"experiment name {experiment!r} is not a DNS label")
        if not _SAFE_WHO.match(requested_by):
            raise GitHubRunError("requested_by must be a plain name")
        repo = self._expect("GET", self._repo())
        if not isinstance(repo, dict) or repo.get("private") is not True:
            raise GitHubRunError(
                f"{self.config.repo} is public or its visibility is unknown; run requests "
                "name kube contexts, so they go only to a private repository"
            )
        if self.config.project is not None:
            self._resolve_options()
        marker: dict[str, Any] = {
            "v": MARKER_VERSION,
            "experiment": experiment,
            "file": file,
            "context": context,
            "fileHash": file_hash,
            "requestedBy": requested_by,
            "runId": None,
            "runUrl": None,
            "state": RequestState.AWAITING_APPROVAL.value,
            "gate": self.config.gate,
        }
        issue = self._expect(
            "POST",
            self._repo("/issues"),
            {
                "title": f"Run request: {experiment} in {context}",
                "body": self._render(marker),
                "labels": [REQUEST_LABEL, STATE_LABEL_PREFIX + marker["state"]],
            },
        )
        number = int(issue["number"])
        try:
            if self.config.project is not None:
                item = self._expect(
                    "POST",
                    f"{self.config.project.base()}/items",
                    {"type": "Issue", "id": issue["id"]},
                )
                marker["projectItemId"] = int(item["id"])
                self._set_project_status(marker, RequestState.AWAITING_APPROVAL)
            if self.config.gate == "label":
                self._save(number, issue, marker)
                return self._request(issue, marker)
            run_id, run_url = self._dispatch(file, context, file_hash, number)
        except GitHubRunError as exc:
            marker["state"] = RequestState.FAILED.value
            marker["note"] = f"not dispatched: {exc}"
            # The original error is the one to report.
            with contextlib.suppress(GitHubRunError):
                self._save(number, issue, marker)
            raise
        marker["runId"] = run_id
        marker["runUrl"] = run_url
        self._save(number, issue, marker)
        return self._request(issue, marker)

    def _dispatch(self, file: str, context: str, file_hash: str, number: int) -> tuple[int, str]:
        status, data = self._call(
            "POST",
            self._repo(f"/actions/workflows/{self.config.workflow}/dispatches"),
            {
                "ref": self.config.ref,
                "inputs": {
                    "file": file,
                    "context": context,
                    "file_hash": file_hash,
                    "request": str(number),
                },
                "return_run_details": True,
            },
        )
        if status >= 400:
            raise GitHubRunError(f"workflow dispatch failed: GitHub returned {status}")
        run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
        if not isinstance(run_id, int):
            raise GitHubRunError(
                "GitHub accepted the dispatch but returned no run id, so the request "
                "cannot be bound to its run"
            )
        html = data.get("html_url")
        run_url = html if isinstance(html, str) else self._run_url(run_id)
        return run_id, run_url

    def _run_url(self, run_id: int) -> str:
        return f"https://github.com/{self.config.repo}/actions/runs/{run_id}"

    def _reviews(self, run_id: int) -> tuple[list[str], list[str]]:
        reviews = self._expect("GET", self._repo(f"/actions/runs/{run_id}/approvals"))
        return _logins(reviews, "approved"), _logins(reviews, "rejected")

    def read(self, number: int) -> RunRequest:
        """Read a request back. Settles one whose run ended without a recorded result."""
        issue, marker = self._load(number)
        state = RequestState(marker["state"])
        run_id = marker.get("runId")
        if (
            state is RequestState.AWAITING_APPROVAL
            and marker.get("gate") == "label"
            and issue.get("state") == "closed"
        ):
            closer = issue.get("closed_by")
            login = closer.get("login") if isinstance(closer, dict) else None
            marker["state"] = RequestState.REJECTED.value
            marker["rejectedBy"] = [login] if isinstance(login, str) else []
            marker["note"] = "the request issue was closed before approval"
            self._save(number, issue, marker)
            return self._request(issue, marker)
        if state in FINAL_STATES or not isinstance(run_id, int):
            return self._request(issue, marker)
        run = self._expect("GET", self._repo(f"/actions/runs/{run_id}"))
        approved, rejected = self._reviews(run_id)
        marker["approvedBy"] = approved or marker.get("approvedBy") or []
        marker["rejectedBy"] = rejected
        status = run.get("status") if isinstance(run, dict) else None
        conclusion = run.get("conclusion") if isinstance(run, dict) else None
        if status in _WAITING:
            waiting: list[str] = []
            if state is RequestState.AWAITING_APPROVAL:
                pending = self._expect(
                    "GET", self._repo(f"/actions/runs/{run_id}/pending_deployments")
                )
                for entry in pending or []:
                    env = entry.get("environment") if isinstance(entry, dict) else None
                    name = env.get("name") if isinstance(env, dict) else None
                    if isinstance(name, str):
                        waiting.append(name)
            return self._request(issue, marker, waiting_on=waiting)
        if status != "completed":
            return self._request(issue, marker)
        if state is RequestState.AWAITING_APPROVAL:
            if rejected:
                new, note = RequestState.REJECTED, "a reviewer rejected the deployment"
            elif conclusion == "cancelled":
                new, note = RequestState.CANCELLED, "the run was cancelled before it started"
            else:
                new, note = RequestState.FAILED, "the run ended before Tremor started"
        elif conclusion == "cancelled":
            new = RequestState.CANCELLED
            note = (
                "the run was cancelled while the experiment ran; restore may be incomplete, "
                "so check the target"
            )
        else:
            new = RequestState.FAILED
            note = (
                "the run ended without recording a result; check its log and that the "
                "target was restored"
            )
        marker["state"] = new.value
        marker["note"] = note
        self._save(number, issue, marker)
        return self._request(issue, marker)

    def start(
        self,
        number: int,
        *,
        run_id: int,
        file: str,
        context: str,
        file_hash: str,
        allowed_contexts: Iterable[str],
    ) -> RunRequest:
        """The workflow's first step. Refuses unless everything matches the request."""
        issue, marker = self._load(number)
        state = RequestState(marker["state"])
        if state is not RequestState.AWAITING_APPROVAL:
            raise GitHubRunError(
                f"request {number} has already started or finished ({state.value})"
            )
        if marker.get("runId") != run_id:
            raise GitHubRunError(
                f"workflow run {run_id} is not the run request {number} dispatched"
            )
        if marker.get("file") != file:
            raise GitHubRunError("the file does not match the request")
        if marker.get("fileHash") != file_hash:
            raise GitHubRunError("the file hash does not match the request")
        if marker.get("context") != context:
            raise GitHubRunError("the context does not match the request")
        if context not in set(allowed_contexts):
            raise GitHubRunError(f"context {context!r} is not on this workflow's allowlist")
        approved, rejected = self._reviews(run_id)
        if rejected or not approved:
            raise GitHubRunError("the run has no approving review, or a reviewer rejected it")
        marker["state"] = RequestState.RUNNING.value
        marker["approvedBy"] = approved
        self._save(number, issue, marker)
        self._comment(number, f"Approved by {', '.join(approved)}. The run has started.")
        return self._request(issue, marker)

    def start_on_label(
        self,
        number: int,
        *,
        run_id: int,
        approver: str,
        approvers: Iterable[str],
        hash_file: Callable[[str], str],
        allowed_contexts: Iterable[str],
    ) -> RunRequest:
        """The label-triggered workflow's first step.

        ``approver`` is the login GitHub gave as the event's sender. It must be on the
        operator's approver list, must not be the identity that opened the request, and
        must match the label event GitHub recorded on the issue. A label from anyone
        else is removed and the request keeps waiting. A file whose bytes changed, or a
        context off the allowlist, fails the request.
        """
        issue, marker = self._load(number)
        if marker.get("gate") != "label":
            raise GitHubRunError(f"request {number} does not use the label gate")
        state = RequestState(marker["state"])
        if state is not RequestState.AWAITING_APPROVAL:
            raise GitHubRunError(
                f"request {number} has already started or finished ({state.value})"
            )
        if issue.get("state") != "open":
            raise GitHubRunError(f"request {number} is closed")
        names = {name.strip().lower() for name in approvers if name.strip()}
        creator = issue.get("user")
        creator_login = creator.get("login") if isinstance(creator, dict) else None
        refusal = None
        if approver.lower() not in names:
            refusal = f"{approver} is not on the approver list"
        elif isinstance(creator_login, str) and creator_login.lower() == approver.lower():
            refusal = f"{approver} opened this request and cannot approve its own request"
        elif self._last_labeller(number) != approver:
            refusal = f"the {APPROVE_LABEL} label was not added by {approver}"
        if refusal is not None:
            self._drop_approve_label(number, issue)
            self._comment(number, f"Approval ignored: {refusal}. The request is still waiting.")
            raise GitHubRunError(refusal)
        problem = None
        try:
            check_repo_path(str(marker.get("file", "")))
            if not _SAFE_CONTEXT.match(str(marker.get("context", ""))):
                raise GitHubRunError("the request's context is not a plain context name")
        except GitHubRunError as exc:
            problem = f"the request is malformed: {exc}"
        try:
            if problem is None and hash_file(marker["file"]) != marker["fileHash"]:
                problem = "the file hash no longer matches the request; ask for a new run"
        except OSError as exc:
            problem = f"cannot read {marker['file']}: {exc}"
        if problem is None and marker["context"] not in set(allowed_contexts):
            problem = f"context {marker['context']!r} is not on this workflow's allowlist"
        marker["runId"] = run_id
        marker["runUrl"] = self._run_url(run_id)
        if problem is not None:
            marker["state"] = RequestState.FAILED.value
            marker["note"] = problem
            self._save(number, issue, marker)
            self._comment(number, f"Not run: {problem}.")
            raise GitHubRunError(problem)
        marker["state"] = RequestState.RUNNING.value
        marker["approvedBy"] = [approver]
        self._save(number, issue, marker)
        self._comment(number, f"Approved by {approver}. The run has started: {marker['runUrl']}")
        return self._request(issue, marker)

    def _last_labeller(self, number: int) -> str | None:
        events = self._expect("GET", self._repo(f"/issues/{number}/events?per_page=100"))
        login = None
        for event in events or []:
            if not isinstance(event, dict) or event.get("event") != "labeled":
                continue
            label = event.get("label")
            if not isinstance(label, dict) or label.get("name") != APPROVE_LABEL:
                continue
            actor = event.get("actor")
            found = actor.get("login") if isinstance(actor, dict) else None
            login = found if isinstance(found, str) else None
        return login

    def _drop_approve_label(self, number: int, issue: dict[str, Any]) -> None:
        labels = [
            name
            for label in issue.get("labels") or []
            if isinstance(label, dict)
            and isinstance(name := label.get("name"), str)
            and name != APPROVE_LABEL
        ]
        self._expect("PATCH", self._repo(f"/issues/{number}"), {"labels": labels})

    def finish(self, number: int, *, run_id: int, summary: object) -> RunRequest:
        """The workflow's last step. Records the outcome from ``tremor run --json``."""
        issue, marker = self._load(number)
        if marker.get("gate") == "label" and marker.get("runId") is None:
            # The start step ignored an approval. The request is still waiting.
            return self._request(issue, marker)
        if marker.get("runId") != run_id:
            raise GitHubRunError(
                f"workflow run {run_id} is not the run request {number} dispatched"
            )
        state = RequestState(marker["state"])
        if state in FINAL_STATES:
            return self._request(issue, marker)
        if state is RequestState.RUNNING:
            new, verdict = _outcome(summary)
            note = None if new is not RequestState.FAILED else "the run did not complete"
        else:
            new, verdict, note = RequestState.FAILED, None, "the start step refused the run"
        marker["state"] = new.value
        marker["verdict"] = verdict
        marker["note"] = note
        self._save(number, issue, marker)
        facts = [f"Result: **{new.value}**."]
        if isinstance(summary, dict):
            for key in ("status", "verdict", "restoreOk"):
                value = summary.get(key)
                if isinstance(value, bool) or (
                    isinstance(value, str) and _SUMMARY_WORD.match(value)
                ):
                    facts.append(f"{key}: `{value}`")
        if note:
            facts.append(note.capitalize() + ".")
        self._comment(number, " ".join(facts))
        return self._request(issue, marker)
