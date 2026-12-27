"""Read the live ARTEXXETRA backlog, sync in-scope items, and flag new ones for review.

Every run reads all open ARTEXXETRA issues, because that backlog keeps changing.
Items on the in-scope list in attack-backlog-scope.yaml become Tremor issues, with
only publishable fields (see tremor.attack_backlog). Items on neither list are
flagged in one Tremor review issue, and nothing is synced from them until a person
adds them to the in-scope list. The script never writes to ARTEXXETRA.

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
    issue_title,
    plan_new_issues,
    sanitise_issues,
    split_backlog,
)

OWNER = os.environ["GITHUB_REPOSITORY_OWNER"]
ARTEX_REPO = f"{OWNER}/artexxetra"
TREMOR_REPO = os.environ["GITHUB_REPOSITORY"]
LABEL = "tremor-scope"
REVIEW_TITLE = "Review new ARTEXXETRA backlog items"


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


def main() -> int:
    scope = yaml.safe_load(Path("attack-backlog-scope.yaml").read_text(encoding="utf-8"))
    in_scope = {int(n) for n in scope["artexxetra_issues"]}
    reviewed_out = {int(n) for n in scope["reviewed_out"]}
    # Both repositories are public, so reading their issues needs no extra token.
    token = os.environ["GH_TOKEN"]

    live = json.loads(
        gh(
            [
                "api",
                f"repos/{ARTEX_REPO}/issues?state=open&per_page=100",
                "--paginate",
                "--jq",
                "[.[] | select(.pull_request | not)]",
            ],
            token,
        ).replace("][", ",")
        or "[]"
    )
    matched, unreviewed = split_backlog(live, in_scope=in_scope, reviewed_out=reviewed_out)
    # Every matched item is in scope by the reviewed list, so tag it with the label.
    tagged = [{**issue, "labels": [{"name": LABEL}]} for issue in matched]
    entries = sanitise_issues(tagged, label=LABEL)

    listing = gh(
        [
            "api",
            f"repos/{TREMOR_REPO}/issues?state=all&per_page=100",
            "--paginate",
            "--jq",
            ".[].title",
        ],
        token,
    )
    titles = {line for line in listing.splitlines() if line}
    created = 0
    for entry in plan_new_issues(entries, existing_titles=titles):
        body = (
            f"Synced from ARTEXXETRA backlog item {entry.number}. "
            f"ATT&CK: {', '.join(entry.techniques) or 'none listed'}.\n\n"
            "Scope: an attack Tremor can run from inside a Kubernetes cluster. "
            "Not built yet. It needs a built-in attack step, and must be testable "
            "on a Kubernetes cluster before it is built."
        )
        gh(
            [
                "api",
                "-X",
                "POST",
                f"repos/{TREMOR_REPO}/issues",
                "-f",
                f"title={issue_title(entry)}",
                "-f",
                f"body={body}",
            ],
            token,
        )
        created += 1

    if unreviewed and REVIEW_TITLE not in titles:
        listed = ", ".join(f"#{n}" for n in unreviewed)
        body = (
            f"New open ARTEXXETRA backlog items, not yet reviewed: {listed}.\n\n"
            "Review each one. Add it to the in-scope list, or to the reviewed-out list, "
            "in attack-backlog-scope.yaml, by a reviewed PR."
        )
        gh(
            [
                "api",
                "-X",
                "POST",
                f"repos/{TREMOR_REPO}/issues",
                "-f",
                f"title={REVIEW_TITLE}",
                "-f",
                f"body={body}",
            ],
            token,
        )

    print(f"in scope {len(entries)}, created {created}, unreviewed {len(unreviewed)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
