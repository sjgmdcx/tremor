"""The ARTEXXETRA feed sync keeps only what Tremor can test, and nothing sensitive."""

from __future__ import annotations

from tremor.attack_backlog import BacklogEntry, sanitise_issues

LABEL = "tremor-scope"


def _issue(number: int, title: str, body: str, labels: list[str]) -> dict[str, object]:
    return {"number": number, "title": title, "body": body, "labels": [{"name": n} for n in labels]}


def test_only_issues_with_the_scope_label_are_kept() -> None:
    issues = [
        _issue(1, "Detect port scanning", "T1046", [LABEL]),
        _issue(2, "Watch Azure activity", "T1078", []),
    ]
    assert [e.number for e in sanitise_issues(issues, label=LABEL)] == [1]


def test_the_body_is_never_passed_on() -> None:
    body = "http://callback.example.test/payload and a pasted credential"
    entries = sanitise_issues([_issue(1, "Detect shells", body, [LABEL])], label=LABEL)
    assert entries == [BacklogEntry(number=1, title="Detect shells", techniques=())]


def test_attack_technique_ids_are_taken_from_the_body_only() -> None:
    body = "ATT&CK: T1059.004 Unix Shell; T1505.003; T1046. Also see T1046."
    (entry,) = sanitise_issues([_issue(3, "Server takeover", body, [LABEL])], label=LABEL)
    assert entry.techniques == ("T1046", "T1059.004", "T1505.003")


def test_titles_are_cut_and_stripped_of_control_characters() -> None:
    title = "Detect\x00 " + "x" * 300
    (entry,) = sanitise_issues([_issue(4, title, "", [LABEL])], label=LABEL)
    assert "\x00" not in entry.title
    assert len(entry.title) <= 120


def test_nothing_in_the_output_is_a_url() -> None:
    body = "see https://example.test/attack and http://10.0.0.1/x"
    (entry,) = sanitise_issues(
        [_issue(5, "Check https://example.test", body, [LABEL])], label=LABEL
    )
    assert "http" not in repr(entry)


def test_only_entries_without_an_existing_issue_are_planned() -> None:
    from tremor.attack_backlog import BacklogEntry, plan_new_issues

    entries = [
        BacklogEntry(number=27, title="Detect path guessing", techniques=("T1595.003",)),
        BacklogEntry(number=38, title="Detect unexpected outbound calls", techniques=()),
    ]
    existing = {"Attack: Detect path guessing"}
    planned = plan_new_issues(entries, existing_titles=existing)
    assert [e.number for e in planned] == [38]


def test_the_issue_title_has_the_attack_prefix() -> None:
    from tremor.attack_backlog import BacklogEntry, issue_title

    assert (
        issue_title(BacklogEntry(number=1, title="Detect x", techniques=())) == "Attack: Detect x"
    )


def test_split_separates_in_scope_from_new_items() -> None:
    from tremor.attack_backlog import split_backlog

    issues = [
        _issue(1, "a", "", []),
        _issue(2, "b", "", []),
        _issue(3, "c", "", []),
    ]
    in_scope, unreviewed = split_backlog(issues, in_scope={1}, reviewed_out={2})
    assert [i["number"] for i in in_scope] == [1]
    assert unreviewed == [3]


def test_a_reviewed_out_item_is_not_flagged_again() -> None:
    from tremor.attack_backlog import split_backlog

    issues = [_issue(2, "b", "", [])]
    _, unreviewed = split_backlog(issues, in_scope=set(), reviewed_out={2})
    assert unreviewed == []
