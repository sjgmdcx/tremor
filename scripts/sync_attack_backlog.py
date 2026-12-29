"""Log every new open ARTEXXETRA issue as a raw Tremor issue, once.

Each run reads all open ARTEXXETRA issues, skips the ones on the reviewed-out list in
attack-backlog-scope.yaml, and creates a Tremor issue for every other item not logged
before. "Logged before" covers open and closed Tremor issues, so closing a raw item never
brings it back. The script never writes to ARTEXXETRA and never links to it.

Needs: GH_TOKEN with issue write access to this repository. Both repositories are public,
so the same token can read ARTEXXETRA issues. The owner comes from the workflow context.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import yaml

from tremor.attack_backlog import (
    issue_body,
    issue_title,
    known_keys,
    plan_new_issues,
    sanitise_issues,
)

OWNER = os.environ["GITHUB_REPOSITORY_OWNER"]
ARTEX_REPO = f"{OWNER}/artexxetra"
TREMOR_REPO = os.environ["GITHUB_REPOSITORY"]


def gh(args: list[str], token: str) -> str:
    env = {**os.environ, "GH_TOKEN": token}
    # The arguments are fixed in this script, not taken from the feed.
    result = subprocess.run(  # noqa: S603
        ["gh", *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return result.stdout


def paged(path: str, token: str) -> list[dict[str, object]]:
    """All items from a paginated list. gh prints one JSON array per page, back to back."""
    raw = gh(["api", path, "--paginate"], token)
    decoder = json.JSONDecoder()
    items: list[dict[str, object]] = []
    index = 0
    while index < len(raw):
        if raw[index].isspace():
            index += 1
            continue
        page, index = decoder.raw_decode(raw, index)
        items.extend(page)
    return items


def main() -> int:
    scope = yaml.safe_load(Path("attack-backlog-scope.yaml").read_text(encoding="utf-8"))
    reviewed_out = {int(n) for n in scope["reviewed_out"]}
    token = os.environ["GH_TOKEN"]

    live = paged(f"repos/{ARTEX_REPO}/issues?state=open&per_page=100", token)
    entries = sanitise_issues(live)

    ours = paged(f"repos/{TREMOR_REPO}/issues?state=all&per_page=100", token)
    ours = [issue for issue in ours if not issue.get("pull_request")]
    planned = plan_new_issues(entries, existing_keys=known_keys(ours), reviewed_out=reviewed_out)

    for entry in planned:
        gh(
            [
                "api",
                "-X",
                "POST",
                f"repos/{TREMOR_REPO}/issues",
                "-f",
                f"title={issue_title(entry)}",
                "-f",
                f"body={issue_body(entry)}",
            ],
            token,
        )

    open_numbers = {e.number for e in entries}
    print(
        f"open items {len(entries)}, reviewed out {len(open_numbers & reviewed_out)}, "
        f"logged now {len(planned)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
