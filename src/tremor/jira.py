"""Jira Cloud tracker: proposed issues for findings, through the REST API v3.

The adapter keeps the same contract as the GitHub one. Items are created in a
proposed state, labelled ``tremor`` and ``proposed``, and deduplicated by a
third label built from the finding id. Jira has no hidden comments in rich
text, so the label is the dedupe key and the finding id is also written into
the description, where people can see it.

Fields the project requires are read from the create metadata of the chosen
issue type before the first issue is created. A required field without a
default must be given as an extra field, or nothing is created.

Credentials come only from ``JIRA_EMAIL`` and ``JIRA_API_TOKEN`` and are sent
as Basic auth. Requests do not follow redirects, so the credentials never go
to another host.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Any
from urllib.parse import quote, urlencode, urlsplit

from tremor.drafting import Draft
from tremor.findings import Finding
from tremor.tracker import (
    PROPOSED_LABEL,
    TREMOR_LABEL,
    ItemRef,
    ItemStatus,
    TrackerError,
    Transport,
    render_item,
)

JIRA_EMAIL_ENV = "JIRA_EMAIL"
JIRA_TOKEN_ENV = "JIRA_API_TOKEN"  # noqa: S105 (env var name, not a secret)
API = "/rest/api/3"
DEFAULT_ISSUE_TYPE = "Task"
TREMOR_FIELDS = ("project", "issuetype", "summary", "description", "labels")
_PAGE = 50
_MAX_PAGES = 40
_PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,254}")
_FINDING_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,200}")
_ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")


def finding_label(finding_id: str) -> str:
    """The label that marks an item as belonging to one finding."""
    if not _FINDING_ID.fullmatch(finding_id):
        raise TrackerError("finding id has characters that cannot go in a Jira label")
    return f"{TREMOR_LABEL}-{finding_id}"


# Atlassian Document Format. Text nodes must not be empty.


def _text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def _paragraph(value: str) -> dict[str, Any]:
    if not value:
        return {"type": "paragraph", "content": []}
    return {"type": "paragraph", "content": [_text(value)]}


def _bullets(items: list[str]) -> dict[str, Any]:
    return {
        "type": "bulletList",
        "content": [{"type": "listItem", "content": [_paragraph(i)]} for i in items if i],
    }


def _doc(content: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": content}


def adf_text_document(text: str) -> dict[str, Any]:
    """Plain text as an ADF document, one paragraph per non-empty line."""
    lines = [line for line in text.splitlines() if line.strip()]
    return _doc([_paragraph(line) for line in lines] or [_paragraph("")])


def adf_description(finding: Finding, draft: Draft | None = None) -> dict[str, Any]:
    """The item description, with the same facts as the GitHub body.

    A draft adds the problem statement and approaches. The evidence block is
    always written from the finding.
    """
    where = finding.experiment + (f" (context {finding.context})" if finding.context else "")
    content: list[dict[str, Any]] = []
    if draft is None:
        content.append(_paragraph(f"Tremor observed {finding.kind.value} in {where}."))
    else:
        content.append(_paragraph(draft.problem))
        if draft.approaches:
            content.append(_paragraph("Possible approaches (drafted, not verified):"))
            content.append(_bullets(draft.approaches))
    content.append(_paragraph("Evidence observed by Tremor:"))
    content.append(
        _bullets(
            [
                f"Runs in which it was seen: {finding.occurrences}",
                f"First seen: {finding.first_seen}",
                f"Last seen: {finding.last_seen}",
                f"Latest report: {finding.latest_report or 'not recorded'}",
            ]
        )
    )
    content.append(
        _paragraph("Status: Proposed. A person decides whether this matters and what to change.")
    )
    content.append(_paragraph("Tremor records what it observed. It does not say why."))
    content.append(_paragraph(f"Tremor finding id: {finding.id}"))
    return _doc(content)


def load_extra_fields(path: Path) -> dict[str, Any]:
    """Read extra create fields from a JSON object, such as a required custom field."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TrackerError(f"cannot read Jira fields from {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TrackerError(f"Jira fields in {path} must be a JSON object of field id to value")
    return data


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _default_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes]:
    # The URL is always the validated https site plus an API path.
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    try:
        with _opener.open(request, timeout=10) as response:
            data: bytes = response.read()
            return int(response.status), data
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except OSError as exc:
        raise TrackerError(f"could not reach Jira: {exc}") from exc


def _validate_site(site: str) -> str:
    parts = urlsplit(site.strip())
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise TrackerError(
            "Jira site must be an https origin such as https://example.atlassian.net"
        )
    return f"https://{parts.netloc}"


def _error_detail(data: bytes) -> str:
    try:
        parsed = json.loads(data)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    messages = [str(m) for m in parsed.get("errorMessages") or []]
    errors = parsed.get("errors") or {}
    if isinstance(errors, dict):
        messages.extend(f"{k}: {v}" for k, v in errors.items())
    detail = "; ".join(messages)
    return f": {detail[:300]}" if detail else ""


REJECTED_RESOLUTIONS = frozenset(
    {"won't do", "won't fix", "duplicate", "declined", "cannot reproduce"}
)


def _category(fields: dict[str, Any]) -> str:
    try:
        return str(fields["status"]["statusCategory"]["key"])
    except (KeyError, TypeError) as exc:
        raise TrackerError("Jira returned an issue without a status category") from exc


def jira_issue_status(fields: dict[str, Any]) -> ItemStatus:
    """Map a Jira issue's status, resolution and labels to a board status.

    The done category with a declining resolution (won't do, won't fix,
    duplicate, declined, cannot reproduce) is rejected, and any other done is
    done. The to-do category still labelled ``proposed`` is waiting for a
    decision. Once the label is removed, or the item is in progress, it counts as
    accepted, as on GitHub. Resolution names are per site, so others count as done.
    """
    category = _category(fields)
    if category == "done":
        resolution = fields.get("resolution") or {}
        name = str(resolution.get("name", "")) if isinstance(resolution, dict) else ""
        if name.replace("\u2019", "'").strip().casefold() in REJECTED_RESOLUTIONS:
            return ItemStatus.REJECTED
        return ItemStatus.DONE
    labels = fields.get("labels") or []
    if category == "new" and PROPOSED_LABEL in labels:
        return ItemStatus.PROPOSED
    return ItemStatus.ACCEPTED


class JiraTracker:
    """Creates Jira Cloud issues in one project, of one issue type."""

    def __init__(
        self,
        site: str,
        project: str,
        email: str,
        token: str,
        *,
        issue_type: str = DEFAULT_ISSUE_TYPE,
        extra_fields: dict[str, Any] | None = None,
        transport: Transport | None = None,
    ) -> None:
        self._site = _validate_site(site)
        if not _PROJECT_KEY.fullmatch(project):
            raise TrackerError("Jira project key must be upper case, such as OPS")
        clash = sorted(set(extra_fields or {}) & set(TREMOR_FIELDS))
        if clash:
            raise TrackerError(f"extra Jira fields cannot set {', '.join(clash)}; Tremor sets them")
        self._project = project
        self._issue_type = issue_type
        self._extra = dict(extra_fields or {})
        credentials = base64.b64encode(f"{email}:{token}".encode()).decode("ascii")
        self._headers = {
            "Authorization": f"Basic {credentials}",
            "Accept": "application/json",
            "User-Agent": "tremor",
        }
        self._transport = transport
        self._issue_type_id: str | None = None

    def _send(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        if self._transport is not None:
            return self._transport(method, url, headers, body)
        return _default_transport(method, url, headers, body)

    def _call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        query: dict[str, str | int] | None = None,
    ) -> Any:
        url = f"{self._site}{API}{path}"
        if query:
            url += "?" + urlencode(query)
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = dict(self._headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, data = self._send(method, url, headers, body)
        if status >= 300:
            # Redirects are not followed, so a 3xx is an error here too.
            raise TrackerError(f"Jira {method} {path} returned {status}{_error_detail(data)}")
        if not data:
            return {}
        try:
            return json.loads(data)
        except ValueError as exc:
            raise TrackerError(f"Jira {method} {path} returned a body that is not JSON") from exc

    def _paged(self, path: str, *names: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        start = 0
        for _ in range(_MAX_PAGES):
            page = self._call("GET", path, query={"startAt": start, "maxResults": _PAGE})
            if not isinstance(page, dict):
                raise TrackerError(f"Jira GET {path} returned an unexpected body")
            batch: list[Any] = next((page[n] for n in names if isinstance(page.get(n), list)), [])
            items.extend(b for b in batch if isinstance(b, dict))
            start += len(batch)
            total = page.get("total")
            if not batch or page.get("isLast") is True:
                break
            if isinstance(total, int) and start >= total:
                break
        return items

    def _ref(self, key: str) -> ItemRef:
        if not _ISSUE_KEY.fullmatch(key):
            raise TrackerError("Jira returned an issue key Tremor does not recognise")
        return ItemRef(key, f"{self._site}/browse/{key}")

    def _issue_path(self, ref: ItemRef) -> str:
        if not _ISSUE_KEY.fullmatch(ref.id):
            raise TrackerError(f"not a Jira issue key: {ref.id!r}")
        return f"/issue/{quote(ref.id)}"

    def _prepare(self) -> str:
        """Resolve the issue type and check the create screen. Done once."""
        if self._issue_type_id is not None:
            return self._issue_type_id
        base = f"/issue/createmeta/{quote(self._project)}/issuetypes"
        types = self._paged(base, "issueTypes", "values", "results")
        wanted = self._issue_type.casefold()
        match = next((t for t in types if str(t.get("name", "")).casefold() == wanted), None)
        if match is None:
            names = ", ".join(sorted(str(t.get("name")) for t in types)) or "none"
            raise TrackerError(
                f"Jira project {self._project} has no issue type {self._issue_type!r}; "
                f"available: {names}"
            )
        type_id = str(match["id"])
        fields = self._paged(f"{base}/{quote(type_id)}", "fields", "results", "values")
        by_id = {str(f.get("fieldId") or f.get("key")): f for f in fields}
        for needed in ("labels", "description"):
            if needed not in by_id:
                raise TrackerError(
                    f"the {self._issue_type} create screen in {self._project} has no {needed} "
                    "field; Tremor needs it"
                )
        unknown = sorted(k for k in self._extra if k not in by_id)
        if unknown:
            raise TrackerError(
                f"extra Jira fields not on the {self._issue_type} create screen: "
                + ", ".join(unknown)
            )
        filled = set(TREMOR_FIELDS) | set(self._extra)
        missing = sorted(
            f"{f.get('name', fid)} ({fid})"
            for fid, f in by_id.items()
            if f.get("required") and not f.get("hasDefaultValue") and fid not in filled
        )
        if missing:
            raise TrackerError(
                f"Jira project {self._project} requires fields Tremor cannot fill: "
                + ", ".join(missing)
                + "; give them with --jira-fields"
            )
        self._issue_type_id = type_id
        return type_id

    def find(self, finding_id: str) -> ItemRef | None:
        label = finding_label(finding_id)
        jql = f'project = "{self._project}" AND labels = "{label}" ORDER BY created ASC'
        result = self._call(
            "GET", "/search/jql", query={"jql": jql, "fields": "key", "maxResults": 1}
        )
        issues = result.get("issues", []) if isinstance(result, dict) else []
        if not issues:
            return None
        return self._ref(str(issues[0]["key"]))

    def create_item(self, finding: Finding, draft: Draft | None = None) -> ItemRef:
        type_id = self._prepare()
        title, _ = render_item(finding, draft)
        fields: dict[str, Any] = {
            **self._extra,
            "project": {"key": self._project},
            "issuetype": {"id": type_id},
            "summary": title[:255],
            "description": adf_description(finding, draft),
            "labels": [TREMOR_LABEL, PROPOSED_LABEL, finding_label(finding.id)],
        }
        issue = self._call("POST", "/issue", {"fields": fields})
        if not isinstance(issue, dict) or "key" not in issue:
            raise TrackerError("Jira returned an unexpected issue body")
        return self._ref(str(issue["key"]))

    def _issue_status(self, ref: ItemRef) -> dict[str, Any]:
        issue = self._call(
            "GET", self._issue_path(ref), query={"fields": "status,resolution,labels"}
        )
        fields = issue.get("fields") if isinstance(issue, dict) else None
        if not isinstance(fields, dict):
            raise TrackerError("Jira returned an issue without fields")
        return fields

    def _status_category(self, ref: ItemRef) -> str:
        return _category(self._issue_status(ref))

    def read_status(self, ref: ItemRef) -> str:
        """Return one of the ``ItemStatus`` values. See ``jira_issue_status``."""
        return jira_issue_status(self._issue_status(ref)).value

    def comment(self, ref: ItemRef, text: str) -> None:
        self._call("POST", f"{self._issue_path(ref)}/comment", {"body": adf_text_document(text)})

    def reopen(self, ref: ItemRef) -> None:
        """Move a done item back to a not-done status. An open item is left alone.

        Workflows differ, so Tremor picks the first available transition into
        the to-do category, then any into the in-progress category.
        """
        if self._status_category(ref) != "done":
            return
        result = self._call("GET", f"{self._issue_path(ref)}/transitions")
        transitions = result.get("transitions", []) if isinstance(result, dict) else []

        def category(t: dict[str, Any]) -> str:
            to = t.get("to") or {}
            return str((to.get("statusCategory") or {}).get("key", ""))

        chosen = next((t for t in transitions if category(t) == "new"), None) or next(
            (t for t in transitions if category(t) == "indeterminate"), None
        )
        if chosen is None:
            raise TrackerError(f"{ref.id} has no transition out of done; reopen it by hand")
        self._call(
            "POST",
            f"{self._issue_path(ref)}/transitions",
            {"transition": {"id": str(chosen["id"])}},
        )
