"""Sync in-scope ARTEXXETRA backlog items into Tremor issues, without duplicates.

Reads the numbers in attack-backlog-scope.yaml, fetches each ARTEXXETRA issue with a
read-only token, keeps only publishable fields (see tremor.attack_backlog), and
creates a Tremor issue for each entry that has none yet. It never writes to
ARTEXXETRA.

Needs: ARTEX_READ_TOKEN (read access to sjgmdcx/artexxetra issues) and GH_TOKEN
(issue write access to sjgmdcx/tremor).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import yaml

from tremor.attack_backlog import issue_title, plan_new_issues, sanitise_issues

ARTEX_REPO = "sjgmdcx/artexxetra"
TREMOR_REPO = "sjgmdcx/tremor"
LABEL = "tremor-scope"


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
    numbers = [int(n) for n in scope["artexxetra_issues"]]
    read_token = os.environ["ARTEX_READ_TOKEN"]
    write_token = os.environ["GH_TOKEN"]

    issues = []
    for n in numbers:
        issue = json.loads(gh(["api", f"repos/{ARTEX_REPO}/issues/{n}"], read_token))
        issue["labels"] = [{"name": LABEL}]  # in scope by the reviewed list above
        issues.append(issue)
    entries = sanitise_issues(issues, label=LABEL)

    listing = gh(
        [
            "api",
            f"repos/{TREMOR_REPO}/issues?state=all&per_page=100",
            "--paginate",
            "--jq",
            ".[].title",
        ],
        write_token,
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
            write_token,
        )
        created += 1
    print(f"checked {len(entries)} in-scope items, created {created}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
