from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.findings import FindingKind, derive_findings, load_records, write_findings


def _record(
    name: str = "demo",
    *,
    verdict: str = "held",
    symptoms: list[str] | None = None,
    dry_run: bool = False,
    context: str | None = None,
    started_at: str = "2026-12-19T10:00:00Z",
    schema_version: int = 1,
) -> dict[str, Any]:
    return {
        "schemaVersion": schema_version,
        "experiment": {"metadata": {"name": name}},
        "context": context,
        "verdict": verdict,
        "symptoms": symptoms or [],
        "dryRun": dry_run,
        "startedAt": started_at,
        "abortReason": "internal detail",
    }


def _kinds(findings: list[Any]) -> dict[str, int]:
    return {f.kind.value: f.occurrences for f in findings}


def test_held_run_without_symptoms_has_no_findings() -> None:
    assert derive_findings([_record()]) == []


def test_refuted_run_is_a_finding() -> None:
    findings = derive_findings([_record(verdict="refuted")])

    assert _kinds(findings) == {"refuted": 1}


def test_repeated_refutation_counts_refuted_runs_of_the_same_experiment() -> None:
    records = [
        _record(verdict="refuted", started_at="2026-12-19T10:00:00Z"),
        _record(verdict="refuted", started_at="2026-12-19T11:00:00Z"),
    ]

    kinds = _kinds(derive_findings(records))

    assert kinds == {"refuted": 2, "repeated_refutation": 2}


@pytest.mark.parametrize(
    ("symptom", "kind"),
    [
        ("abort_tripped", FindingKind.ABORT_TRIPPED),
        ("restore_slow", FindingKind.RESTORE_SLOW),
        ("restore_failed", FindingKind.RESTORE_FAILED),
        ("single_replica", FindingKind.SINGLE_REPLICA),
    ],
)
def test_symptom_becomes_a_finding(symptom: str, kind: FindingKind) -> None:
    findings = derive_findings([_record(symptoms=[symptom])])

    assert [f.kind for f in findings] == [kind]


def test_dry_runs_are_ignored() -> None:
    records = [_record(verdict="refuted", dry_run=True, symptoms=["single_replica"])]

    assert derive_findings(records) == []


def test_findings_keep_their_id_across_runs() -> None:
    first = derive_findings([_record(verdict="refuted", started_at="2026-12-19T10:00:00Z")])
    second = derive_findings([_record(verdict="refuted", started_at="2026-12-20T10:00:00Z")])

    assert first[0].id == second[0].id
    assert first[0].id.startswith("f-")


def test_ids_differ_by_experiment_kind_and_context() -> None:
    findings = derive_findings(
        [
            _record("a", verdict="refuted"),
            _record("b", verdict="refuted"),
            _record("a", verdict="refuted", context="prod"),
            _record("a", symptoms=["single_replica"]),
        ]
    )

    assert len({f.id for f in findings}) == len(findings) == 4


def test_occurrences_and_seen_times_are_tracked() -> None:
    records = [
        _record(symptoms=["single_replica"], started_at="2026-12-19T09:00:00Z"),
        _record(symptoms=["single_replica"], started_at="2026-12-19T12:00:00Z"),
        _record(started_at="2026-12-19T15:00:00Z"),
    ]

    (finding,) = derive_findings(records)

    assert finding.occurrences == 2
    assert finding.first_seen == "2026-12-19T09:00:00Z"
    assert finding.last_seen == "2026-12-19T12:00:00Z"


def test_output_omits_internal_fields() -> None:
    findings = derive_findings([_record(verdict="refuted", symptoms=["abort_tripped"])])
    text = json.dumps([f.model_dump(by_alias=True) for f in findings])

    assert "abortReason" not in text
    assert "internal detail" not in text


def test_load_records_reads_report_tree_and_skips_unknown_versions(tmp_path: Path) -> None:
    good = tmp_path / "demo" / "20261219T100000.000000Z"
    good.mkdir(parents=True)
    (good / "report.json").write_text(json.dumps(_record(verdict="refuted")), encoding="utf-8")
    old = tmp_path / "demo" / "20261218T100000.000000Z"
    old.mkdir(parents=True)
    (old / "report.json").write_text(json.dumps(_record(schema_version=0)), encoding="utf-8")

    records, skipped = load_records(tmp_path)

    assert len(records) == 1
    assert skipped == 1


def test_write_findings_writes_a_stable_file(tmp_path: Path) -> None:
    findings = derive_findings([_record(verdict="refuted")])

    path = write_findings(findings, tmp_path / "tremor-findings")

    assert path.name == "findings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schemaVersion"] == 1
    assert data["findings"][0]["kind"] == "refuted"


def test_cli_findings_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    reports = tmp_path / "reports" / "demo" / "20261219T100000.000000Z"
    reports.mkdir(parents=True)
    (reports / "report.json").write_text(
        json.dumps(_record(verdict="refuted")), encoding="utf-8"
    )

    code = cli.main(
        [
            "findings",
            "--report-dir",
            str(tmp_path / "reports"),
            "--findings-dir",
            str(tmp_path / "tremor-findings"),
            "--json",
        ]
    )

    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["findings"][0]["kind"] == "refuted"
    assert (tmp_path / "tremor-findings" / "findings.json").exists()
