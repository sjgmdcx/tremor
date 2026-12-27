"""Turn ARTEXXETRA's scoped issues into backlog entries that are safe to publish.

The feed sync reads ARTEXXETRA issues that carry the scope label and keeps only what
Tremor can publish: a number, a short title and the ATT&CK technique IDs. The issue
body is never passed on, so no payloads, commands or addresses reach this repository.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

TITLE_LIMIT = 120
_TECHNIQUE = re.compile(r"\bT\d{4}(?:\.\d{3})?\b")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_URL = re.compile(r"https?://\S+", re.IGNORECASE)


@dataclass(frozen=True)
class BacklogEntry:
    number: int
    title: str
    techniques: tuple[str, ...]


def _clean_title(raw: str) -> str:
    title = _URL.sub("", _CONTROL.sub(" ", raw))
    title = " ".join(title.split())
    return title[:TITLE_LIMIT].rstrip()


def sanitise_issues(issues: Iterable[Mapping[str, object]], *, label: str) -> list[BacklogEntry]:
    """Keep the issues carrying ``label``, with only publishable fields."""
    entries: list[BacklogEntry] = []
    for issue in issues:
        raw_labels: Iterable[object] = issue.get("labels") or []  # type: ignore[assignment]
        names = {str(item.get("name")) for item in raw_labels if isinstance(item, Mapping)}
        if label not in names:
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


TITLE_PREFIX = "Attack: "


def issue_title(entry: BacklogEntry) -> str:
    """The title of the Tremor issue for one backlog entry."""
    return f"{TITLE_PREFIX}{entry.title}"


def plan_new_issues(
    entries: Iterable[BacklogEntry], *, existing_titles: set[str]
) -> list[BacklogEntry]:
    """The entries that have no Tremor issue yet, so a sync never duplicates one."""
    return [e for e in entries if issue_title(e) not in existing_titles]


def split_backlog(
    issues: Iterable[Mapping[str, object]],
    *,
    in_scope: set[int],
    reviewed_out: set[int],
) -> tuple[list[Mapping[str, object]], list[int]]:
    """Split the live backlog into in-scope items and new items that need a review.

    An item already reviewed out is never flagged again. A new item is listed, not
    synced, until a person adds it to the in-scope list.
    """
    matched: list[Mapping[str, object]] = []
    unreviewed: list[int] = []
    for issue in issues:
        number = int(str(issue["number"]))
        if number in in_scope:
            matched.append(issue)
        elif number not in reviewed_out:
            unreviewed.append(number)
    return matched, sorted(unreviewed)
