"""Turn ARTEXXETRA's open issues into raw backlog entries that are safe to publish.

Every open ARTEXXETRA issue is logged once as a raw Tremor issue, except items on the
reviewed-out list. A raw item says nothing about whether Tremor can build or run it.
A feature in the feature list covers it, and then its Tremor issue is closed.

Only a number, a sanitised title and the ATT&CK technique IDs leave ARTEXXETRA. The
body is never passed on, so no payloads, commands, addresses or links reach this repository.
Each item is recognised by a key derived from its number, so a later title edit or a
closed Tremor issue never produces a second one. The key is not the number itself.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

TITLE_LIMIT = 120
TITLE_PREFIX = "Attack: "
_TECHNIQUE = re.compile(r"\bT\d{4}(?:\.\d{3})?\b")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_KEY_MARKER = re.compile(r"<!-- tremor-backlog-key: ([0-9a-f]{16}) -->")
# Issues logged by the earlier sync carry the number in this sentence. They stay recognised.
_LEGACY_NUMBER = re.compile(r"Synced from ARTEXXETRA backlog item (\d+)\.")


@dataclass(frozen=True)
class BacklogEntry:
    number: int
    title: str
    techniques: tuple[str, ...]


def _clean_title(raw: str) -> str:
    title = _URL.sub("", _CONTROL.sub(" ", raw))
    title = " ".join(title.split())
    return title[:TITLE_LIMIT].rstrip()


def backlog_key(number: int) -> str:
    """A stable key for one ARTEXXETRA item. It is a hash, so the number is not shown."""
    return hashlib.sha256(f"artexxetra-item:{number}".encode()).hexdigest()[:16]


def sanitise_issues(issues: Iterable[Mapping[str, object]]) -> list[BacklogEntry]:
    """Keep every open issue that is not a pull request, with only publishable fields."""
    entries: list[BacklogEntry] = []
    for issue in issues:
        if issue.get("pull_request") or issue.get("state", "open") != "open":
            continue
        body = str(issue.get("body") or "")
        techniques = tuple(sorted(set(_TECHNIQUE.findall(body))))
        entries.append(
            BacklogEntry(
                number=int(str(issue["number"])),
                title=_clean_title(str(issue.get("title") or "")),
                techniques=techniques,
            )
        )
    return sorted(entries, key=lambda e: e.number)


def issue_title(entry: BacklogEntry) -> str:
    """The title of the Tremor issue for one backlog entry."""
    return f"{TITLE_PREFIX}{entry.title}"


def issue_body(entry: BacklogEntry) -> str:
    """The body of a raw Tremor issue. It makes no claim about scope and names no source."""
    techniques = ", ".join(entry.techniques) or "none listed"
    return (
        "Raw item from the attack backlog. It is not a feature yet, and Tremor has not "
        "judged whether it can run here.\n\n"
        f"ATT&CK: {techniques}.\n\n"
        "Close this issue once a feature in the feature list covers it.\n\n"
        f"<!-- tremor-backlog-key: {backlog_key(entry.number)} -->"
    )


def known_keys(issues: Iterable[Mapping[str, object]]) -> set[str]:
    """The keys of every item already logged, open or closed, from this or the earlier sync."""
    keys: set[str] = set()
    for issue in issues:
        body = str(issue.get("body") or "")
        keys.update(_KEY_MARKER.findall(body))
        keys.update(backlog_key(int(n)) for n in _LEGACY_NUMBER.findall(body))
    return keys


def plan_new_issues(
    entries: Iterable[BacklogEntry],
    *,
    existing_keys: set[str],
    reviewed_out: set[int],
) -> list[BacklogEntry]:
    """The entries to log now: not reviewed out, and not logged before in any state."""
    return [
        e
        for e in entries
        if e.number not in reviewed_out and backlog_key(e.number) not in existing_keys
    ]
