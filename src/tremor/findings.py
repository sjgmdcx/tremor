"""Findings: what run history shows that a person may want to act on.

A finding is derived from ``report.json`` files already on disk. Nothing is sent
anywhere. Each finding has an id built from the experiment, the context and the
kind, so the same problem keeps the same id across runs.

Findings carry only observed facts. Internal fields (abort reasons, probe URLs,
error text) are never copied in.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tremor.symptoms import Symptom

FINDINGS_SCHEMA_VERSION = 1
RUN_RECORD_SCHEMA_VERSION = 1
REPORT_FILE = "report.json"
FINDINGS_FILE = "findings.json"

#: A context that has been refuted this many times gets a repeated_refutation finding.
#: This is a guess until there is real run history to calibrate against.
REPEATED_REFUTATION_MIN = 2


class FindingKind(str, Enum):
    REFUTED = "refuted"
    REPEATED_REFUTATION = "repeated_refutation"
    ABORT_TRIPPED = "abort_tripped"
    RESTORE_SLOW = "restore_slow"
    RESTORE_FAILED = "restore_failed"
    SINGLE_REPLICA = "single_replica"


_SYMPTOM_KINDS: dict[str, FindingKind] = {
    Symptom.ABORT_TRIPPED.value: FindingKind.ABORT_TRIPPED,
    Symptom.RESTORE_SLOW.value: FindingKind.RESTORE_SLOW,
    Symptom.RESTORE_FAILED.value: FindingKind.RESTORE_FAILED,
    Symptom.SINGLE_REPLICA.value: FindingKind.SINGLE_REPLICA,
}


class Finding(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    id: str
    kind: FindingKind
    experiment: str
    context: str | None
    occurrences: int
    first_seen: str
    last_seen: str
    latest_report: str | None = None


def _finding_id(experiment: str, context: str | None, kind: FindingKind) -> str:
    key = "\x1f".join([experiment, context or "", kind.value])
    return "f-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


class _Tally:
    def __init__(self) -> None:
        self.count = 0
        self.first = ""
        self.last = ""
        self.latest: str | None = None

    def add(self, started_at: str, report: str | None) -> None:
        if self.count == 0 or started_at < self.first:
            self.first = started_at
        if self.count == 0 or started_at >= self.last:
            self.last = started_at
            self.latest = report
        self.count += 1


def derive_findings(records: Iterable[dict[str, Any]]) -> list[Finding]:
    """Turn run records into findings. Dry runs are ignored."""
    tallies: dict[tuple[str, str | None, FindingKind], _Tally] = {}
    refuted_per_context: dict[tuple[str, str | None], int] = {}

    def tally(name: str, context: str | None, kind: FindingKind) -> _Tally:
        return tallies.setdefault((name, context, kind), _Tally())

    for record in records:
        if record.get("dryRun"):
            continue
        name = str(record["experiment"]["metadata"]["name"])
        context = record.get("context")
        started = str(record["startedAt"])
        report = record.get("_path")
        if record.get("verdict") == "refuted":
            tally(name, context, FindingKind.REFUTED).add(started, report)
            refuted_per_context[(name, context)] = refuted_per_context.get((name, context), 0) + 1
        for symptom in record.get("symptoms", []):
            kind = _SYMPTOM_KINDS.get(str(symptom))
            if kind is not None:
                tally(name, context, kind).add(started, report)

    for (name, context), count in refuted_per_context.items():
        if count >= REPEATED_REFUTATION_MIN:
            source = tallies[(name, context, FindingKind.REFUTED)]
            repeated = tally(name, context, FindingKind.REPEATED_REFUTATION)
            repeated.count = count
            repeated.first = source.first
            repeated.last = source.last
            repeated.latest = source.latest

    findings = [
        Finding(
            id=_finding_id(name, context, kind),
            kind=kind,
            experiment=name,
            context=context,
            occurrences=t.count,
            first_seen=t.first,
            last_seen=t.last,
            latest_report=t.latest,
        )
        for (name, context, kind), t in tallies.items()
    ]
    return sorted(findings, key=lambda f: (f.experiment, f.context or "", f.kind.value))


def load_records(report_dir: Path | str) -> tuple[list[dict[str, Any]], int]:
    """Read ``<report_dir>/<experiment>/<run>/report.json``.

    Returns the records and how many files were skipped because they are unreadable
    or use a run record schema version this build does not know.
    """
    root = Path(report_dir)
    records: list[dict[str, Any]] = []
    skipped = 0
    if not root.is_dir():
        return records, skipped
    for path in sorted(root.glob(f"*/*/{REPORT_FILE}")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            skipped += 1
            continue
        if not isinstance(data, dict) or data.get("schemaVersion") != RUN_RECORD_SCHEMA_VERSION:
            skipped += 1
            continue
        data["_path"] = str(path.parent)
        records.append(data)
    return records, skipped


def findings_document(findings: list[Finding]) -> dict[str, Any]:
    return {
        "schemaVersion": FINDINGS_SCHEMA_VERSION,
        "findings": [f.model_dump(by_alias=True) for f in findings],
    }


def write_findings(findings: list[Finding], findings_dir: Path | str) -> Path:
    out_dir = Path(findings_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / FINDINGS_FILE
    text = json.dumps(findings_document(findings), indent=2) + "\n"
    path.write_text(text, encoding="utf-8")
    return path
