"""Helpers for running the tracker contract suite against a real GitHub repository.

The live suite is opt-in. It runs only when both ``TREMOR_LIVE_GITHUB_TOKEN`` and
``TREMOR_LIVE_GITHUB_REPO`` are set, never inside GitHub Actions, and only against a
private repository. The token is read from the environment and never written down.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from tremor.tracker import GITHUB_API, ItemRef, TrackerError, Transport, _default_transport

TOKEN_VAR = "TREMOR_LIVE_GITHUB_TOKEN"  # noqa: S105 (env var name, not a secret)
REPO_VAR = "TREMOR_LIVE_GITHUB_REPO"


class LiveConfigError(RuntimeError):
    """The live suite was asked to run somewhere it must not."""


@dataclass(frozen=True)
class LiveSettings:
    repo: str
    token: str = field(repr=False)


def skip_reason(env: Mapping[str, str]) -> str | None:
    """Return why the live suite must not run here, or None if it may."""
    if env.get("GITHUB_ACTIONS") == "true":
        return "live GitHub tests never run in GitHub Actions"
    if not env.get(TOKEN_VAR) or not env.get(REPO_VAR):
        return f"set {TOKEN_VAR} and {REPO_VAR} to run against a private throwaway repository"
    return None


def settings_from(env: Mapping[str, str]) -> LiveSettings:
    repo = env.get(REPO_VAR, "")
    owner, _, name = repo.partition("/")
    if not owner or not name or "/" in name:
        raise LiveConfigError(f"{REPO_VAR} must be written as owner/name")
    return LiveSettings(repo=repo, token=env.get(TOKEN_VAR, ""))


class CountingTransport:
    """Wraps a transport, counting requests and recording issues it saw created."""

    def __init__(self, inner: Transport, repo: str) -> None:
        self._inner = inner
        self._create_url = f"{GITHUB_API}/repos/{repo}/issues"
        self.requests = 0
        self.created: list[ItemRef] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        self.requests += 1
        status, data = self._inner(method, url, headers, body)
        if method == "POST" and url == self._create_url and status == 201:
            issue = json.loads(data)
            self.created.append(ItemRef(str(issue["number"]), str(issue["html_url"])))
        return status, data


class LiveRepo:
    """The few calls the suite makes itself: the checks and changes a person would make."""

    def __init__(self, settings: LiveSettings, transport: Transport | None = None) -> None:
        self._repo = settings.repo
        self._headers = {
            "Authorization": f"Bearer {settings.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tremor-live-tests",
        }
        self._send = transport or _default_transport

    def _call(self, method: str, path: str, payload: dict[str, str] | None = None) -> object:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = dict(self._headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, data = self._send(method, f"{GITHUB_API}{path}", headers, body)
        if status >= 400:
            raise TrackerError(f"GitHub {method} {path} returned {status}")
        parsed: object = json.loads(data) if data else {}
        return parsed

    def require_private(self) -> None:
        """Refuse to touch a repository that is public or that the token cannot read."""
        try:
            repo = self._call("GET", f"/repos/{self._repo}")
        except TrackerError as exc:
            raise LiveConfigError(f"the token cannot read {self._repo}: {exc}") from exc
        if not isinstance(repo, dict) or repo.get("private") is not True:
            raise LiveConfigError(f"refusing to run against {self._repo}: it is public")

    def close(self, ref: ItemRef, reason: str = "completed") -> None:
        self._call(
            "PATCH",
            f"/repos/{self._repo}/issues/{ref.id}",
            {"state": "closed", "state_reason": reason},
        )

    def comments(self, ref: ItemRef) -> list[str]:
        result = self._call("GET", f"/repos/{self._repo}/issues/{ref.id}/comments?per_page=100")
        items = result if isinstance(result, list) else []
        return [str(c.get("body", "")) for c in items if isinstance(c, dict)]

    def tidy(self, refs: Iterable[ItemRef]) -> None:
        """Close what a test created, as not planned. Issues cannot be deleted over REST."""
        for ref in refs:
            try:
                self.close(ref, reason="not_planned")
            except TrackerError:
                continue


def wait_until_found(
    find: Callable[[str], ItemRef | None],
    finding_id: str,
    *,
    timeout: float = 120.0,
    interval: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> ItemRef:
    """Poll until GitHub search returns the item, since its index lags behind a create."""
    deadline = clock() + timeout
    while True:
        ref = find(finding_id)
        if ref is not None:
            return ref
        if clock() >= deadline:
            raise TimeoutError(f"GitHub search did not return {finding_id} within {timeout:.0f}s")
        sleep(interval)
