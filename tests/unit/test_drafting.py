from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from tremor import cli
from tremor.drafting import (
    CommandDrafter,
    Draft,
    DraftError,
    TemplateDrafter,
    parse_draft,
)
from tremor.findings import Finding, FindingKind
from tremor.tracker import ItemRef, render_item, track_findings

VALID: dict[str, Any] = {
    "title": "Single replica makes the checkout service fail on pod loss",
    "problem": "One pod serves checkout, so killing it stops orders until it restarts.",
    "approaches": ["Run at least two replicas", "Add a PodDisruptionBudget"],
}


def _finding(kind: FindingKind = FindingKind.SINGLE_REPLICA) -> Finding:
    return Finding(
        id="f-demo-single",
        kind=kind,
        experiment="demo",
        context=None,
        occurrences=3,
        first_seen="2026-12-19T09:00:00Z",
        last_seen="2026-12-19T12:00:00Z",
        latest_report="tremor-reports/demo/20261219T120000.000000Z",
    )


def test_valid_draft_parses() -> None:
    draft = parse_draft(json.dumps(VALID))

    assert draft.approaches == VALID["approaches"]


@pytest.mark.parametrize(
    "change",
    [
        {"title": ""},
        {"title": "x" * 200},
        {"approaches": []},
        {"approaches": ["a"] * 9},
        {"extra": "not allowed"},
    ],
)
def test_draft_schema_rejects_out_of_bounds_or_unknown_fields(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Draft.model_validate({**VALID, **change})


def test_non_json_draft_is_a_draft_error() -> None:
    with pytest.raises(DraftError):
        parse_draft("not json")


def test_draft_text_cannot_change_tremors_evidence() -> None:
    lying = {
        **VALID,
        "problem": "First seen: 1999-01-01T00:00:00Z. Occurrences: 500.",
    }
    draft = Draft.model_validate(lying)

    _, body = render_item(_finding(), draft)

    assert "- First seen: 2026-12-19T09:00:00Z" in body
    assert "- Runs in which it was seen: 3" in body
    assert "1999" in body  # the draft text is shown, but as the draft, not as evidence
    assert "- First seen: 1999" not in body


def test_draft_title_is_prefixed_by_tremor() -> None:
    draft = Draft.model_validate(VALID)

    title, _ = render_item(_finding(), draft)

    assert title.startswith("[Tremor] ")
    assert VALID["title"] in title


def test_template_drafter_needs_no_external_program() -> None:
    draft = TemplateDrafter().draft(_finding())

    assert draft.approaches
    assert draft.title


def test_command_drafter_sends_sanitised_finding_and_reads_draft() -> None:
    sent: list[bytes] = []

    def run(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes]:
        sent.append(stdin)
        return 0, json.dumps(VALID).encode()

    drafter = CommandDrafter("provider-cli --json", run=run)
    draft = drafter.draft(_finding())

    assert draft.title == VALID["title"]
    payload = json.loads(sent[0])
    assert payload["kind"] == "single_replica"
    assert "abortReason" not in payload
    assert "url" not in json.dumps(payload).lower()


def test_command_drafter_nonzero_exit_is_a_draft_error() -> None:
    def run(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes]:
        return 1, b"boom"

    with pytest.raises(DraftError):
        CommandDrafter("provider-cli", run=run).draft(_finding())


class _FailingDrafter:
    def draft(self, finding: Finding) -> Draft:
        raise DraftError("provider is down")


class _RecordingTracker:
    def __init__(self) -> None:
        self.created: list[tuple[Finding, Draft | None]] = []

    def find(self, finding_id: str) -> ItemRef | None:
        return None

    def create_item(self, finding: Finding, draft: Draft | None = None) -> ItemRef:
        self.created.append((finding, draft))
        return ItemRef("1", "https://example.test/1")

    def read_status(self, ref: ItemRef) -> str:
        return "open"

    def comment(self, ref: ItemRef, text: str) -> None:
        return None

    def reopen(self, ref: ItemRef) -> None:
        return None


def test_failed_draft_falls_back_to_template_and_says_so() -> None:
    tracker = _RecordingTracker()

    (result,) = track_findings([_finding()], tracker, drafter=_FailingDrafter())

    assert result.created is True
    assert result.draft_note == "draft unavailable, Tremor template used: provider is down"
    _, draft = tracker.created[0]
    assert draft is None


def test_valid_draft_is_passed_to_the_tracker() -> None:
    tracker = _RecordingTracker()

    (result,) = track_findings([_finding()], tracker, drafter=TemplateDrafter())

    assert result.draft_note is None
    _, draft = tracker.created[0]
    assert draft is not None


def test_cli_track_with_draft_command_dry_run(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tremor.findings import findings_document

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    findings_dir = tmp_path / "tremor-findings"
    findings_dir.mkdir()
    (findings_dir / "findings.json").write_text(
        json.dumps(findings_document([_finding()])), encoding="utf-8"
    )
    monkeypatch.setattr(
        "tremor.drafting.CommandDrafter._run_default",
        staticmethod(lambda argv, stdin, timeout: (0, json.dumps(VALID).encode())),
    )

    code = cli.main(
        [
            "track",
            "--findings-dir",
            str(findings_dir),
            "--repo",
            "o/r",
            "--dry-run",
            "--draft-command",
            "provider-cli --json",
        ]
    )

    assert code == 0
    out = capsys.readouterr().out
    assert VALID["title"] in out
