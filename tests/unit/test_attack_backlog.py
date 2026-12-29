"""The ARTEXXETRA sync logs every new open item once, and publishes nothing sensitive."""

from __future__ import annotations

import pytest

from tremor.attack_backlog import (
    BacklogEntry,
    backlog_key,
    issue_body,
    issue_title,
    known_keys,
    plan_new_issues,
    sanitise_issues,
)


def _issue(
    number: int,
    title: str,
    body: str = "",
    *,
    state: str = "open",
    pull_request: bool = False,
) -> dict[str, object]:
    issue: dict[str, object] = {"number": number, "title": title, "body": body, "state": state}
    if pull_request:
        issue["pull_request"] = {"url": "https://api.example.test/pulls/1"}
    return issue


def test_every_open_item_is_kept_without_a_label() -> None:
    issues = [
        _issue(1, "Detect port scanning", "T1046"),
        _issue(2, "Check threat reports: 2026-12-28"),
    ]
    assert [e.number for e in sanitise_issues(issues)] == [1, 2]


def test_pull_requests_are_skipped() -> None:
    issues = [_issue(7, "Some change", pull_request=True), _issue(8, "A feed item")]
    assert [e.number for e in sanitise_issues(issues)] == [8]


def test_the_body_is_never_passed_on() -> None:
    body = "http://callback.example.test/payload and a pasted credential"
    entries = sanitise_issues([_issue(1, "Detect shells", body)])
    assert entries == [BacklogEntry(number=1, title="Detect shells", techniques=())]


def test_attack_technique_ids_are_taken_from_the_body_only() -> None:
    body = "ATT&CK: T1059.004 Unix Shell; T1505.003; T1046. Also see T1046."
    (entry,) = sanitise_issues([_issue(3, "Server takeover", body)])
    assert entry.techniques == ("T1046", "T1059.004", "T1505.003")


def test_titles_are_cut_and_stripped_of_control_characters() -> None:
    title = "Detect\x00 " + "x" * 300
    (entry,) = sanitise_issues([_issue(4, title)])
    assert "\x00" not in entry.title
    assert len(entry.title) <= 120


def test_nothing_in_the_output_is_a_url() -> None:
    body = "see https://example.test/attack and http://10.0.0.1/x"
    (entry,) = sanitise_issues([_issue(5, "Check https://example.test", body)])
    assert "http" not in repr(entry)


def test_new_item_is_planned() -> None:
    entries = [BacklogEntry(number=38, title="Detect unexpected outbound calls", techniques=())]
    assert plan_new_issues(entries, existing_titles=set(), existing_keys=set(), reviewed_out=set()) == entries


def test_an_item_already_logged_is_not_planned_again() -> None:
    entry = BacklogEntry(number=27, title="Detect path guessing", techniques=())
    keys = {backlog_key(27)}
    assert plan_new_issues([entry], existing_titles=set(), existing_keys=keys, reviewed_out=set()) == []


def test_a_title_edited_upstream_is_not_logged_twice() -> None:
    # The key is the item number, so a new title does not create a second issue.
    logged = _issue(1, "Attack: Detect path guessing", issue_body(BacklogEntry(27, "x", ())))
    keys = known_keys([logged])
    edited = BacklogEntry(number=27, title="Detect guessed paths", techniques=())
    assert plan_new_issues([edited], existing_titles=set(), existing_keys=keys, reviewed_out=set()) == []


def test_a_closed_tremor_issue_still_blocks_a_second_log() -> None:
    closed = _issue(9, "Attack: Detect forged tokens", issue_body(BacklogEntry(43, "x", ())), state="closed")
    entry = BacklogEntry(number=43, title="Detect forged tokens", techniques=())
    assert plan_new_issues([entry], existing_titles=set(), existing_keys=known_keys([closed]), reviewed_out=set()) == []


def test_issues_logged_by_the_earlier_sync_are_recognised() -> None:
    legacy = _issue(
        10,
        "Attack: 1.3 Detect path guessing",
        "Synced from ARTEXXETRA backlog item 27. ATT&CK: none listed.",
    )
    entry = BacklogEntry(number=27, title="1.3 Detect path guessing", techniques=())
    assert plan_new_issues([entry], existing_titles=set(), existing_keys=known_keys([legacy]), reviewed_out=set()) == []


def test_a_reviewed_out_item_is_never_logged() -> None:
    entry = BacklogEntry(number=41, title="3.5 Add decoys", techniques=())
    assert plan_new_issues([entry], existing_titles=set(), existing_keys=set(), reviewed_out={41}) == []


def test_the_key_is_not_the_item_number() -> None:
    assert "27" not in backlog_key(27)
    assert len(backlog_key(27)) == 16


@pytest.mark.parametrize("forbidden", ["ARTEXXETRA", "artexxetra", "http", "backlog item", "github.com"])
def test_the_issue_body_has_no_cross_reference(forbidden: str) -> None:
    body = issue_body(BacklogEntry(number=27, title="x", techniques=("T1046",)))
    assert forbidden not in body


def test_the_issue_body_makes_no_scope_claim() -> None:
    body = issue_body(BacklogEntry(number=27, title="x", techniques=()))
    assert "Kubernetes" not in body
    assert "Scope:" not in body


def test_the_issue_title_has_the_attack_prefix() -> None:
    assert issue_title(BacklogEntry(number=1, title="Detect x", techniques=())) == "Attack: Detect x"
