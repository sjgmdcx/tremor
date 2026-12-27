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
