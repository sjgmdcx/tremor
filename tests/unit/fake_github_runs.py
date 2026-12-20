"""An in-memory stand-in for the GitHub REST routes that GitHub-hosted runs use.

Covers the repository, issues, workflow dispatch, workflow runs, deployment reviews
and Projects. It never touches the network, so it is safe in public CI.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

REPO = "acme/chaos"
WORKFLOW = "tremor-run.yml"
PROJECT_OWNER = "acme"
PROJECT_NUMBER = 7
STATUS_FIELD_ID = 101
STATUS_OPTIONS = [
    "Awaiting approval",
    "Running",
    "Held",
    "Refuted",
    "Aborted",
    "Failed",
    "Rejected",
    "Cancelled",
]


class FakeGitHubRuns:
    def __init__(self, *, private: bool = True, dispatch_details: bool = True) -> None:
        self.private = private
        self.dispatch_details = dispatch_details
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[str]] = {}
        self.dispatches: list[dict[str, Any]] = []
        self.runs: dict[int, dict[str, Any]] = {}
        self.approvals: dict[int, list[dict[str, Any]]] = {}
        self.pending: dict[int, list[dict[str, Any]]] = {}
        self.project_items: dict[int, dict[str, Any]] = {}
        self.status_options = list(STATUS_OPTIONS)
        self.requests: list[tuple[str, str]] = []
        self.hosts: set[str] = set()
        self.fail_dispatch = False
        self._next_issue = 1
        self._next_run = 9001
        self._next_item = 500

    # Test helpers

    def option_id(self, name: str) -> str:
        return f"opt-{self.status_options.index(name)}"

    def item_status(self, issue_number: int) -> str | None:
        issue_id = self.issues[issue_number]["id"]
        for item in self.project_items.values():
            if item["content_id"] == issue_id:
                value = item["fields"].get(STATUS_FIELD_ID)
                for name in self.status_options:
                    if self.option_id(name) == value:
                        return name
        return None

    def set_run(self, run_id: int, status: str, conclusion: str | None = None) -> None:
        self.runs[run_id]["status"] = status
        self.runs[run_id]["conclusion"] = conclusion

    def review(self, run_id: int, state: str, login: str, env: str = "tremor-chaos") -> None:
        self.approvals.setdefault(run_id, []).append(
            {
                "state": state,
                "user": {"login": login},
                "comment": "",
                "environments": [{"name": env}],
            }
        )
        self.pending[run_id] = []

    # Transport

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        parts = urlsplit(url)
        self.hosts.add(parts.netloc)
        path = parts.path
        self.requests.append((method, path))
        assert headers.get("Authorization", "").startswith("Bearer ")
        payload = json.loads(body) if body else {}
        status, data = self._route(method, path, payload)
        return status, json.dumps(data).encode() if data is not None else b""

    def _route(self, method: str, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        repo = f"/repos/{REPO}"
        if method == "GET" and path == repo:
            return 200, {"full_name": REPO, "private": self.private}
        if method == "POST" and path == f"{repo}/issues":
            number = self._next_issue
            self._next_issue += 1
            self.issues[number] = {
                "id": 70000 + number,
                "number": number,
                "title": payload["title"],
                "body": payload["body"],
                "labels": [{"name": n} for n in payload.get("labels", [])],
                "state": "open",
                "state_reason": None,
                "html_url": f"https://github.com/{REPO}/issues/{number}",
            }
            return 201, self.issues[number]
        if path.startswith(f"{repo}/issues/"):
            number_text, _, tail = path.removeprefix(f"{repo}/issues/").partition("/")
            number = int(number_text)
            if number not in self.issues:
                return 404, {"message": "Not Found"}
            issue = self.issues[number]
            if method == "GET" and not tail:
                return 200, issue
            if method == "PATCH" and not tail:
                for key in ("body", "state", "state_reason", "title"):
                    if key in payload:
                        issue[key] = payload[key]
                if "labels" in payload:
                    issue["labels"] = [{"name": n} for n in payload["labels"]]
                return 200, issue
            if method == "POST" and tail == "comments":
                self.comments.setdefault(number, []).append(payload["body"])
                return 201, {"id": 1}
        if method == "POST" and path == f"{repo}/actions/workflows/{WORKFLOW}/dispatches":
            if self.fail_dispatch:
                return 422, {"message": "Unexpected inputs provided"}
            run_id = self._next_run
            self._next_run += 1
            self.dispatches.append(payload)
            self.runs[run_id] = {
                "id": run_id,
                "status": "waiting",
                "conclusion": None,
                "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
                "run_attempt": 1,
            }
            self.pending[run_id] = [{"environment": {"name": "tremor-chaos"}}]
            if not self.dispatch_details or not payload.get("return_run_details"):
                return 204, None
            return 200, {
                "workflow_run_id": run_id,
                "run_url": f"https://api.github.com{repo}/actions/runs/{run_id}",
                "html_url": self.runs[run_id]["html_url"],
            }
        if path.startswith(f"{repo}/actions/runs/"):
            run_text, _, tail = path.removeprefix(f"{repo}/actions/runs/").partition("/")
            run_id = int(run_text)
            if run_id not in self.runs:
                return 404, {"message": "Not Found"}
            if method == "GET" and not tail:
                return 200, self.runs[run_id]
            if method == "GET" and tail == "approvals":
                return 200, self.approvals.get(run_id, [])
            if method == "GET" and tail == "pending_deployments":
                return 200, self.pending.get(run_id, [])
        project = f"/orgs/{PROJECT_OWNER}/projectsV2/{PROJECT_NUMBER}"
        if method == "GET" and path == f"{project}/fields":
            return 200, [
                {"id": 100, "name": "Title", "data_type": "title"},
                {
                    "id": STATUS_FIELD_ID,
                    "name": "Status",
                    "data_type": "single_select",
                    "options": [
                        {"id": self.option_id(n), "name": {"raw": n, "html": n}}
                        for n in self.status_options
                    ],
                },
            ]
        if method == "POST" and path == f"{project}/items":
            assert payload["type"] == "Issue"
            item_id = self._next_item
            self._next_item += 1
            self.project_items[item_id] = {"content_id": payload["id"], "fields": {}}
            return 201, {"id": item_id}
        if method == "PATCH" and path.startswith(f"{project}/items/"):
            item_id = int(path.removeprefix(f"{project}/items/"))
            if item_id not in self.project_items:
                return 404, {"message": "Not Found"}
            for field in payload["fields"]:
                self.project_items[item_id]["fields"][field["id"]] = field["value"]
            return 200, {"id": item_id}
        return 404, {"message": f"no route {method} {path}"}


class FakeLabelGate(FakeGitHubRuns):
    """Adds issue authorship, closing and label events for the label gate."""

    def __init__(self, *, agent: str = "tremor-agent[bot]", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.agent = agent
        self.events: dict[int, list[dict[str, Any]]] = {}

    def add_label(self, number: int, label: str, actor: str) -> None:
        self.issues[number]["labels"].append({"name": label})
        self.events.setdefault(number, []).append(
            {"event": "labeled", "label": {"name": label}, "actor": {"login": actor}}
        )

    def close(self, number: int, actor: str, reason: str = "not_planned") -> None:
        self.issues[number].update(
            {"state": "closed", "state_reason": reason, "closed_by": {"login": actor}}
        )

    def _route(self, method: str, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        repo = f"/repos/{REPO}"
        if method == "POST" and path == f"{repo}/issues":
            status, issue = super()._route(method, path, payload)
            issue["user"] = {"login": self.agent}
            return status, issue
        if method == "GET" and path.startswith(f"{repo}/issues/") and path.endswith("/events"):
            number = int(path.removeprefix(f"{repo}/issues/").split("/")[0])
            return 200, self.events.get(number, [])
        return super()._route(method, path, payload)
