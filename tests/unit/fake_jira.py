"""An in-memory stand-in for the Jira Cloud REST v3 routes the adapter uses.

Response shapes follow Atlassian's published v3 reference (createmeta split
endpoints, enhanced JQL search, create issue, comments and transitions). They
were written from the documentation, not recorded from a live site.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

SITE = "https://example.atlassian.net"

DEFAULT_ISSUE_TYPES: list[dict[str, Any]] = [
    {"id": "10001", "name": "Task", "subtask": False},
    {"id": "10002", "name": "Bug", "subtask": False},
]


def _field(
    field_id: str, name: str, *, required: bool = False, default: bool = False
) -> dict[str, Any]:
    return {
        "fieldId": field_id,
        "key": field_id,
        "name": name,
        "required": required,
        "hasDefaultValue": default,
        "operations": ["set"],
        "schema": {"type": "string"},
    }


def default_fields() -> list[dict[str, Any]]:
    return [
        _field("issuetype", "Issue Type", required=True),
        _field("project", "Project", required=True),
        _field("summary", "Summary", required=True),
        _field("description", "Description"),
        _field("labels", "Labels"),
        _field("reporter", "Reporter", required=True, default=True),
        _field("priority", "Priority", default=True),
    ]


STATUSES: dict[str, dict[str, Any]] = {
    "To Do": {"name": "To Do", "statusCategory": {"key": "new", "name": "To Do"}},
    "In Progress": {
        "name": "In Progress",
        "statusCategory": {"key": "indeterminate", "name": "In Progress"},
    },
    "Done": {"name": "Done", "statusCategory": {"key": "done", "name": "Done"}},
}


class FakeJira:
    """Routes keyed on method and path. Pages createmeta in small pages."""

    def __init__(
        self,
        *,
        fields: list[dict[str, Any]] | None = None,
        issue_types: list[dict[str, Any]] | None = None,
        page_size: int = 3,
    ) -> None:
        self.fields = fields if fields is not None else default_fields()
        self.issue_types = issue_types if issue_types is not None else list(DEFAULT_ISSUE_TYPES)
        self.page_size = page_size
        self.issues: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[tuple[str, str]] = []
        self.headers: list[dict[str, str]] = []
        self.reopen_transitions = True
        self._next = 1

    def close(self, key: str, resolution: str = "Done") -> None:
        self.issues[key]["status"] = STATUSES["Done"]
        self.issues[key]["resolution"] = {"name": resolution}

    def _page(self, items: list[dict[str, Any]], query: dict[str, list[str]], name: str) -> bytes:
        start = int(query.get("startAt", ["0"])[0])
        size = min(int(query.get("maxResults", ["50"])[0]), self.page_size)
        page = items[start : start + size]
        return json.dumps(
            {"startAt": start, "maxResults": size, "total": len(items), name: page}
        ).encode()

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        self.requests.append((method, url))
        self.headers.append(headers)
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}" == SITE
        path = unquote(parts.path)
        query = parse_qs(parts.query)
        payload: Any = json.loads(body) if body else {}

        meta = re.fullmatch(r"/rest/api/3/issue/createmeta/([^/]+)/issuetypes(?:/([^/]+))?", path)
        if method == "GET" and meta:
            if meta.group(1) != "OPS":
                return 404, b'{"errorMessages":["No project could be found"],"errors":{}}'
            if meta.group(2) is None:
                return 200, self._page(self.issue_types, query, "issueTypes")
            if meta.group(2) not in {t["id"] for t in self.issue_types}:
                return 404, b'{"errorMessages":["Issue type not found"],"errors":{}}'
            return 200, self._page(self.fields, query, "fields")

        if method == "GET" and path == "/rest/api/3/search/jql":
            jql = query["jql"][0]
            label = re.search(r'labels = "([^"]+)"', jql)
            assert label is not None, "search must match the finding label exactly"
            assert 'project = "OPS"' in jql
            hits = [
                {"id": i["id"], "key": k}
                for k, i in self.issues.items()
                if label.group(1) in i["fields"]["labels"]
            ]
            return 200, json.dumps({"issues": hits, "isLast": True}).encode()

        if method == "POST" and path == "/rest/api/3/issue":
            fields = payload["fields"]
            allowed = {f["fieldId"] for f in self.fields}
            unknown = [k for k in fields if k not in allowed]
            if unknown:
                errors = {k: f"Field '{k}' cannot be set." for k in unknown}
                return 400, json.dumps({"errorMessages": [], "errors": errors}).encode()
            key = f"OPS-{self._next}"
            issue_id = str(10000 + self._next)
            self._next += 1
            self.issues[key] = {"id": issue_id, "fields": fields, "status": STATUSES["To Do"]}
            return 201, json.dumps(
                {"id": issue_id, "key": key, "self": f"{SITE}/rest/api/3/issue/{issue_id}"}
            ).encode()

        issue = re.fullmatch(r"/rest/api/3/issue/([A-Z][A-Z0-9_]*-\d+)(?:/(\w+))?", path)
        if issue:
            key, tail = issue.group(1), issue.group(2)
            if key not in self.issues:
                return 404, b'{"errorMessages":["Issue does not exist"],"errors":{}}'
            record = self.issues[key]
            if method == "GET" and tail is None:
                return 200, json.dumps(
                    {
                        "id": record["id"],
                        "key": key,
                        "fields": {
                            "status": record["status"],
                            "resolution": record.get("resolution"),
                            "labels": record["fields"]["labels"],
                        },
                    }
                ).encode()
            if method == "POST" and tail == "comment":
                self.comments.setdefault(key, []).append(payload["body"])
                return 201, b'{"id":"1"}'
            if method == "GET" and tail == "transitions":
                done = record["status"]["statusCategory"]["key"] == "done"
                transitions = []
                if done and self.reopen_transitions:
                    transitions.append({"id": "31", "name": "Reopen", "to": STATUSES["To Do"]})
                transitions.append({"id": "41", "name": "Done", "to": STATUSES["Done"]})
                return 200, json.dumps({"transitions": transitions}).encode()
            if method == "POST" and tail == "transitions":
                target = {"31": "To Do", "41": "Done"}.get(payload["transition"]["id"])
                if target is None:
                    return 400, b'{"errorMessages":["Transition not valid"],"errors":{}}'
                record["status"] = STATUSES[target]
                if target != "Done":
                    record["resolution"] = None
                return 204, b""
        return 404, b"{}"


def adf_text(node: Any) -> str:
    """Flatten an ADF document to plain text, one line per block."""
    if isinstance(node, dict):
        if node.get("type") == "text":
            return str(node["text"])
        parts = [adf_text(c) for c in node.get("content", [])]
        sep = "\n" if node.get("type") in {"doc", "bulletList", "listItem"} else ""
        return sep.join(parts)
    return ""
