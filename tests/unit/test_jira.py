from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit.fake_jira import SITE, FakeJira, _field, adf_text, default_fields
from tests.unit.test_tracker import _finding
from tremor import cli
from tremor.drafting import Draft
from tremor.findings import findings_document
from tremor.jira import (
    JIRA_EMAIL_ENV,
    JIRA_TOKEN_ENV,
    JiraTracker,
    adf_description,
    finding_label,
    load_extra_fields,
)
from tremor.tracker import ItemRef, TrackerError, track_findings


def _tracker(fake: FakeJira, **kwargs: Any) -> JiraTracker:
    return JiraTracker(SITE, "OPS", "me@example.test", "s3cret-token", transport=fake, **kwargs)


def _created(fake: FakeJira) -> dict[str, Any]:
    (issue,) = fake.issues.values()
    fields: dict[str, Any] = issue["fields"]
    return fields


def _walk(node: Any) -> list[dict[str, Any]]:
    if not isinstance(node, dict):
        return []
    found = [node]
    for child in node.get("content", []):
        found.extend(_walk(child))
    return found


# Description in Atlassian Document Format


def test_description_is_an_adf_document() -> None:
    doc = adf_description(_finding())

    assert doc["type"] == "doc"
    assert doc["version"] == 1
    assert isinstance(doc["content"], list)
    assert doc["content"]


def test_adf_has_no_empty_text_nodes_and_only_known_node_types() -> None:
    doc = adf_description(
        _finding(context="prod"),
        Draft(title="T", problem="Problem.", approaches=["Try A", "Try B"]),
    )
    allowed = {"doc", "paragraph", "text", "bulletList", "listItem", "heading"}

    for node in _walk(doc):
        assert node["type"] in allowed
        if node["type"] == "text":
            assert node["text"] != ""


def test_adf_carries_the_evidence_and_the_finding_id() -> None:
    text = adf_text(adf_description(_finding()))

    assert "f-demo-refuted" in text
    assert "Runs in which it was seen: 2" in text
    assert "2026-12-19T09:00:00Z" in text
    assert "Proposed" in text


def test_adf_draft_cannot_replace_the_evidence() -> None:
    draft = Draft(
        title="Pods restart slowly",
        problem="Restore took longer than expected.",
        approaches=["Add a replica"],
    )
    text = adf_text(adf_description(_finding(), draft))

    assert "Restore took longer than expected." in text
    assert "Add a replica" in text
    assert "Runs in which it was seen: 2" in text


# Create, fields and labels


def test_create_sends_summary_adf_description_and_labels() -> None:
    fake = FakeJira()
    track_findings([_finding()], _tracker(fake))

    fields = _created(fake)
    assert fields["project"] == {"key": "OPS"}
    assert fields["issuetype"] == {"id": "10001"}
    assert fields["summary"].startswith("[Tremor] ")
    assert fields["description"]["type"] == "doc"
    assert set(fields["labels"]) == {"tremor", "proposed", finding_label("f-demo-refuted")}


def test_issue_type_is_chosen_by_name_case_insensitively() -> None:
    fake = FakeJira()
    track_findings([_finding()], _tracker(fake, issue_type="bug"))

    assert _created(fake)["issuetype"] == {"id": "10002"}


def test_unknown_issue_type_lists_the_available_ones() -> None:
    fake = FakeJira()

    with pytest.raises(TrackerError, match="Task") as info:
        track_findings([_finding()], _tracker(fake, issue_type="Story"))

    assert "Story" in str(info.value)
    assert fake.issues == {}


def test_createmeta_is_read_across_pages() -> None:
    extra = [_field(f"customfield_1{n:04d}", f"Extra {n}") for n in range(10)]
    fake = FakeJira(fields=[*default_fields(), *extra], page_size=2)
    fake.issue_types = [{"id": str(20000 + n), "name": f"Type {n}"} for n in range(5)]
    fake.issue_types.append({"id": "10001", "name": "Task"})

    track_findings([_finding()], _tracker(fake))

    assert _created(fake)["issuetype"] == {"id": "10001"}


def test_required_field_without_default_is_refused_before_create() -> None:
    fields = [*default_fields(), _field("customfield_10050", "Team", required=True)]
    fake = FakeJira(fields=fields)

    with pytest.raises(TrackerError, match=r"Team \(customfield_10050\)"):
        track_findings([_finding()], _tracker(fake))

    assert not any(m == "POST" for m, _ in fake.requests)


def test_required_field_with_a_default_is_left_to_jira() -> None:
    fake = FakeJira()
    track_findings([_finding()], _tracker(fake))

    assert "reporter" not in _created(fake)


def test_extra_fields_fill_required_fields() -> None:
    fields = [*default_fields(), _field("customfield_10050", "Team", required=True)]
    fake = FakeJira(fields=fields)
    extra = {"customfield_10050": {"value": "Platform"}}

    track_findings([_finding()], _tracker(fake, extra_fields=extra))

    assert _created(fake)["customfield_10050"] == {"value": "Platform"}


def test_extra_fields_not_on_the_create_screen_are_refused() -> None:
    fake = FakeJira()

    with pytest.raises(TrackerError, match="customfield_99999"):
        track_findings([_finding()], _tracker(fake, extra_fields={"customfield_99999": "x"}))


@pytest.mark.parametrize("name", ["summary", "description", "labels", "project", "issuetype"])
def test_extra_fields_cannot_override_tremor_fields(name: str) -> None:
    with pytest.raises(TrackerError, match=name):
        _tracker(FakeJira(), extra_fields={name: "x"})


def test_missing_labels_field_is_refused_because_dedupe_needs_it() -> None:
    fake = FakeJira(fields=[f for f in default_fields() if f["fieldId"] != "labels"])

    with pytest.raises(TrackerError, match="labels"):
        track_findings([_finding()], _tracker(fake))


def test_missing_description_field_is_refused() -> None:
    fake = FakeJira(fields=[f for f in default_fields() if f["fieldId"] != "description"])

    with pytest.raises(TrackerError, match="description"):
        track_findings([_finding()], _tracker(fake))


def test_createmeta_is_fetched_once_per_tracker() -> None:
    fake = FakeJira()
    track_findings([_finding(), _finding(experiment="b"), _finding(experiment="c")], _tracker(fake))

    meta_calls = [u for m, u in fake.requests if "/createmeta/" in u]
    first_page_calls = [u for u in meta_calls if "startAt=0" in u]
    assert len(first_page_calls) == 2


# Search and dedupe


def test_dedupe_searches_by_finding_label_in_the_project() -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    track_findings([_finding()], tracker)

    assert tracker.find("f-demo-refuted") is not None
    assert tracker.find("f-demo-aborted") is None
    searches = [u for m, u in fake.requests if "/search/jql" in u]
    assert searches


def test_finding_label_has_no_spaces() -> None:
    assert finding_label("f-0123456789ab") == "tremor-f-0123456789ab"


@pytest.mark.parametrize("bad", ['f-1" OR project = X', "f 1", "", "f-1\n"])
def test_unsafe_finding_ids_are_refused(bad: str) -> None:
    with pytest.raises(TrackerError):
        _tracker(FakeJira()).find(bad)


# Status, comments and reopen


def _created_ref(fake: FakeJira, tracker: JiraTracker) -> ItemRef:
    (result,) = track_findings([_finding()], tracker)
    assert result.ref is not None
    return result.ref


def test_new_item_with_the_proposed_label_is_proposed() -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    ref = _created_ref(fake, tracker)

    assert tracker.read_status(ref) == "proposed"


def test_to_do_item_without_the_proposed_label_is_accepted() -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    ref = _created_ref(fake, tracker)
    fake.issues[ref.id]["fields"]["labels"].remove("proposed")

    assert tracker.read_status(ref) == "accepted"


def test_in_progress_item_is_accepted_even_with_the_label() -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    ref = _created_ref(fake, tracker)
    fake.issues[ref.id]["status"] = {
        "name": "In Progress",
        "statusCategory": {"key": "indeterminate"},
    }

    assert tracker.read_status(ref) == "accepted"


@pytest.mark.parametrize("resolution", ["Done", "Fixed", None])
def test_done_category_is_done(resolution: str | None) -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    ref = _created_ref(fake, tracker)
    fake.close(ref.id)
    fake.issues[ref.id]["resolution"] = {"name": resolution} if resolution else None

    assert tracker.read_status(ref) == "done"


@pytest.mark.parametrize(
    "resolution",
    ["Won't Do", "Won't Fix", "Duplicate", "Declined", "Cannot Reproduce", "won\u2019t do"],
)
def test_done_with_a_declining_resolution_is_rejected(resolution: str) -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    ref = _created_ref(fake, tracker)
    fake.close(ref.id, resolution=resolution)

    assert tracker.read_status(ref) == "rejected"


def test_status_read_asks_only_for_the_fields_it_needs() -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    ref = _created_ref(fake, tracker)

    tracker.read_status(ref)

    (url,) = [u for m, u in fake.requests if m == "GET" and u.split("?")[0].endswith(ref.id)]
    assert "fields=status%2Cresolution%2Clabels" in url


def test_comment_is_sent_as_adf() -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    (result,) = track_findings([_finding()], tracker)
    assert result.ref is not None

    tracker.comment(result.ref, "first line\nsecond line")

    (body,) = fake.comments[result.ref.id]
    assert body["type"] == "doc"
    assert body["version"] == 1
    assert adf_text(body) == "first line\nsecond line"


def test_reopen_on_an_open_item_changes_nothing() -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    (result,) = track_findings([_finding()], tracker)
    assert result.ref is not None

    tracker.reopen(result.ref)

    assert not any("/transitions" in u and m == "POST" for m, u in fake.requests)


def test_reopen_without_a_reopening_transition_is_an_error() -> None:
    fake = FakeJira()
    tracker = _tracker(fake)
    (result,) = track_findings([_finding()], tracker)
    assert result.ref is not None
    fake.close(result.ref.id)
    fake.reopen_transitions = False

    with pytest.raises(TrackerError, match="no transition"):
        tracker.reopen(result.ref)


def test_item_url_is_the_browse_link() -> None:
    fake = FakeJira()
    (result,) = track_findings([_finding()], _tracker(fake))

    assert result.ref is not None
    assert result.ref.url == f"{SITE}/browse/{result.ref.id}"


# Auth, site and errors


def test_basic_auth_uses_email_and_token() -> None:
    fake = FakeJira()
    track_findings([_finding()], _tracker(fake))

    expected = base64.b64encode(b"me@example.test:s3cret-token").decode()
    assert all(h["Authorization"] == f"Basic {expected}" for h in fake.headers)


@pytest.mark.parametrize(
    "site",
    [
        "http://example.atlassian.net",
        "https://user:pw@example.atlassian.net",
        "https://example.atlassian.net/jira",
        "https://example.atlassian.net?x=1",
        "example.atlassian.net",
    ],
)
def test_site_must_be_a_bare_https_origin(site: str) -> None:
    with pytest.raises(TrackerError):
        JiraTracker(site, "OPS", "e", "t", transport=FakeJira())


def test_trailing_slash_on_site_is_accepted() -> None:
    JiraTracker(SITE + "/", "OPS", "e", "t", transport=FakeJira())


@pytest.mark.parametrize("key", ["ops", "1OPS", 'OPS" OR x', ""])
def test_project_key_is_validated(key: str) -> None:
    with pytest.raises(TrackerError):
        JiraTracker(SITE, key, "e", "t", transport=FakeJira())


def test_jira_error_messages_are_reported_without_the_token() -> None:
    def refuse(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        return 400, json.dumps(
            {"errorMessages": ["Project is archived"], "errors": {"summary": "too long"}}
        ).encode()

    tracker = JiraTracker(SITE, "OPS", "me@example.test", "s3cret-token", transport=refuse)

    with pytest.raises(TrackerError) as info:
        tracker.find("f-demo-refuted")

    message = str(info.value)
    assert "400" in message
    assert "Project is archived" in message
    assert "s3cret-token" not in message


def test_default_transport_does_not_follow_redirects() -> None:
    from tremor.jira import _NoRedirect

    handler = _NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.test/") is None  # type: ignore[arg-type]


# Extra fields file


def test_load_extra_fields_reads_a_json_object(tmp_path: Path) -> None:
    path = tmp_path / "fields.json"
    path.write_text('{"customfield_10050": {"value": "Platform"}}', encoding="utf-8")

    assert load_extra_fields(path) == {"customfield_10050": {"value": "Platform"}}


@pytest.mark.parametrize("content", ["[1, 2]", "not json", '"x"'])
def test_load_extra_fields_refuses_anything_but_an_object(tmp_path: Path, content: str) -> None:
    path = tmp_path / "fields.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(TrackerError):
        load_extra_fields(path)


# CLI


def _findings_dir(tmp_path: Path) -> Path:
    findings_dir = tmp_path / "tremor-findings"
    findings_dir.mkdir()
    (findings_dir / "findings.json").write_text(
        json.dumps(findings_document([_finding()])), encoding="utf-8"
    )
    return findings_dir


def test_cli_jira_dry_run_needs_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(JIRA_EMAIL_ENV, raising=False)
    monkeypatch.delenv(JIRA_TOKEN_ENV, raising=False)

    code = cli.main(
        [
            "track",
            "--findings-dir",
            str(_findings_dir(tmp_path)),
            "--jira-site",
            SITE,
            "--jira-project",
            "OPS",
            "--dry-run",
        ]
    )

    assert code == 0
    assert "would create" in capsys.readouterr().out


def test_cli_jira_needs_both_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(JIRA_EMAIL_ENV, "me@example.test")
    monkeypatch.delenv(JIRA_TOKEN_ENV, raising=False)

    code = cli.main(
        [
            "track",
            "--findings-dir",
            str(_findings_dir(tmp_path)),
            "--jira-site",
            SITE,
            "--jira-project",
            "OPS",
        ]
    )

    assert code == 2
    err = capsys.readouterr().err
    assert JIRA_TOKEN_ENV in err
    assert JIRA_EMAIL_ENV in err


def test_cli_jira_project_needs_a_site(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(
        [
            "track",
            "--findings-dir",
            str(_findings_dir(tmp_path)),
            "--jira-project",
            "OPS",
            "--dry-run",
        ]
    )

    assert code == 2
    assert "--jira-site" in capsys.readouterr().err


def test_cli_repo_and_jira_are_exclusive(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(
            [
                "track",
                "--findings-dir",
                str(_findings_dir(tmp_path)),
                "--repo",
                "o/r",
                "--jira-project",
                "OPS",
                "--jira-site",
                SITE,
                "--dry-run",
            ]
        )
    assert info.value.code == 2


def test_cli_needs_a_tracker(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["track", "--findings-dir", str(_findings_dir(tmp_path)), "--dry-run"]) == 2
    assert "no tracker" in capsys.readouterr().err


def test_cli_jira_creates_items_through_the_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeJira()
    monkeypatch.setenv(JIRA_EMAIL_ENV, "me@example.test")
    monkeypatch.setenv(JIRA_TOKEN_ENV, "s3cret-token")
    monkeypatch.setattr("tremor.jira._default_transport", fake)

    code = cli.main(
        [
            "track",
            "--findings-dir",
            str(_findings_dir(tmp_path)),
            "--jira-site",
            SITE,
            "--jira-project",
            "OPS",
        ]
    )

    assert code == 0
    assert "created OPS-1" in capsys.readouterr().out
    assert len(fake.issues) == 1


def test_a_redirect_response_is_an_error_not_a_result() -> None:
    def redirect(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        return 302, b'{"issues": []}'

    tracker = JiraTracker(SITE, "OPS", "e", "t", transport=redirect)

    with pytest.raises(TrackerError, match="302"):
        tracker.find("f-demo-refuted")
