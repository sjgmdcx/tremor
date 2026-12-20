"""Status read-back and verification.

Tremor reads item status back for two reasons only. A finding the team rejected
is never proposed again (``track`` already skips any finding that has an item, and
``read_back`` reports why). And when an approved run of the same experiment
finishes, ``verify_run`` reports it on the items whose work is done: a run that
clears the finding adds a "verified" comment, a run in which it recurs reopens
the item with the new evidence.

Tremor never starts the verification run, never closes an item and never
reopens an item the team rejected. Comments carry only public run fields and
symptom tags, never probe detail, abort reasons or URLs from the run record.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from tremor.findings import RUN_RECORD_SCHEMA_VERSION, Finding, FindingKind
from tremor.symptoms import Symptom
from tremor.tracker import ItemRef, ItemStatus, Tracker

STATUS_SCHEMA_VERSION = 1
LEDGER_SCHEMA_VERSION = 1
STATUS_FILE = "tracker-status.json"
LEDGER_FILE = "verifications.json"

#: The symptom that shows each symptom-based finding recurring in a run.
_KIND_SYMPTOMS: dict[FindingKind, str] = {
    FindingKind.ABORT_TRIPPED: Symptom.ABORT_TRIPPED.value,
    FindingKind.RESTORE_SLOW: Symptom.RESTORE_SLOW.value,
    FindingKind.RESTORE_FAILED: Symptom.RESTORE_FAILED.value,
    FindingKind.SINGLE_REPLICA: Symptom.SINGLE_REPLICA.value,
}
_VERDICT_KINDS = frozenset({FindingKind.REFUTED, FindingKind.REPEATED_REFUTATION})


class VerificationError(ValueError):
    """The run record cannot be used to verify findings."""


class Outcome(str, Enum):
    VERIFIED = "verified"
    REOPENED = "reopened"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class ItemState:
    finding_id: str
    ref: ItemRef | None
    status: ItemStatus | None


@dataclass(frozen=True)
class VerifyResult:
    finding_id: str
    ref: ItemRef | None
    outcome: Outcome
    reason: str
    dry_run: bool = False


def read_back(findings: Iterable[Finding], tracker: Tracker) -> list[ItemState]:
    """Read the board status of each finding's item. Makes no changes."""
    states: list[ItemState] = []
    for finding in findings:
        ref = tracker.find(finding.id)
        status = None if ref is None else ItemStatus(tracker.read_status(ref))
        states.append(ItemState(finding.id, ref, status))
    return states


def last_outcomes(ledger_dir: Path | str) -> dict[str, str]:
    """The most recent verification outcome recorded for each finding."""
    latest: dict[str, str] = {}
    for entry in _read_ledger(Path(ledger_dir)):
        latest[str(entry["findingId"])] = str(entry["outcome"])
    return latest


def status_document(
    states: list[ItemState], checked_at: str, outcomes: dict[str, str]
) -> dict[str, Any]:
    return {
        "schemaVersion": STATUS_SCHEMA_VERSION,
        "checkedAt": checked_at,
        "items": [
            {
                "findingId": s.finding_id,
                "itemId": s.ref.id if s.ref else None,
                "itemUrl": s.ref.url if s.ref else None,
                "status": s.status.value if s.status else None,
                "verification": outcomes.get(s.finding_id),
            }
            for s in states
        ],
    }


def write_status(document: dict[str, Any], findings_dir: Path | str) -> Path:
    out = Path(findings_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / STATUS_FILE
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return path


def _check_record(record: dict[str, Any]) -> str:
    if record.get("schemaVersion") != RUN_RECORD_SCHEMA_VERSION:
        raise VerificationError(
            f"run record schemaVersion {record.get('schemaVersion')!r} is not known to this build"
        )
    if record.get("dryRun"):
        raise VerificationError("a dry run cannot verify anything")
    if not record.get("approvedBy"):
        raise VerificationError(
            "only an approved run can verify findings; run it with tremor run --approved"
        )
    verdict = str(record.get("verdict"))
    if verdict not in ("held", "refuted"):
        raise VerificationError(f"the run is {verdict}, so it neither verifies nor refutes")
    return verdict


def _recurs(finding: Finding, verdict: str, symptoms: set[str]) -> bool | None:
    """True if the finding shows again in the run, False if the run clears it.

    None means the run says nothing about it: a refuted run in which this
    finding's own symptom was not seen.
    """
    if finding.kind in _VERDICT_KINDS:
        return verdict == "refuted"
    if _KIND_SYMPTOMS[finding.kind] in symptoms:
        return True
    return False if verdict == "held" else None


def _where(record: dict[str, Any]) -> str:
    name = str(record["experiment"]["metadata"]["name"])
    context = record.get("context")
    return f"`{name}`" + (f" (context `{context}`)" if context else "")


def _evidence(record: dict[str, Any]) -> list[str]:
    symptoms = record.get("symptoms") or []
    return [
        f"- Verdict: {record['verdict']}",
        f"- Run started: {record.get('startedAt')}",
        f"- Approved by: {record.get('approvedBy')}",
        f"- File hash: {record.get('fileHash') or 'not recorded'}",
        "- Symptoms observed: " + (", ".join(f"`{s}`" for s in symptoms) or "none"),
        f"- Report: {record.get('_path') or 'not recorded'}",
    ]


def _marker(finding_id: str, run_key: str) -> str:
    return f"<!-- tremor-verification: {finding_id} {run_key} -->"


def verification_comment(finding: Finding, record: dict[str, Any], outcome: Outcome) -> str:
    if outcome is Outcome.VERIFIED:
        lead = (
            f"Verified by Tremor: an approved run of {_where(record)} did not show "
            f"`{finding.kind.value}` again. The item stays closed."
        )
    else:
        lead = (
            f"Reopened by Tremor: an approved run of {_where(record)} showed "
            f"`{finding.kind.value}` again. A person decides what to change next."
        )
    return "\n".join([lead, "", *_evidence(record), "", _marker(finding.id, _run_key(record))])


def _run_key(record: dict[str, Any]) -> str:
    return f"{record.get('startedAt')}/{record.get('fileHash') or '-'}"


def _read_ledger(ledger_dir: Path) -> list[dict[str, Any]]:
    path = ledger_dir / LEDGER_FILE
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schemaVersion") != LEDGER_SCHEMA_VERSION:
        raise VerificationError(f"{path} has a schemaVersion this build does not know")
    entries = data.get("entries", [])
    return [e for e in entries if isinstance(e, dict)]


def _write_ledger(ledger_dir: Path, entries: list[dict[str, Any]]) -> None:
    ledger_dir.mkdir(parents=True, exist_ok=True)
    doc = {"schemaVersion": LEDGER_SCHEMA_VERSION, "entries": entries}
    (ledger_dir / LEDGER_FILE).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def _skipped(finding_id: str, reason: str, ref: ItemRef | None, dry_run: bool) -> VerifyResult:
    return VerifyResult(finding_id, ref, Outcome.SKIPPED, reason, dry_run)


def verify_run(
    record: dict[str, Any],
    findings: Iterable[Finding],
    tracker: Tracker,
    *,
    ledger_dir: Path | str,
    dry_run: bool = False,
) -> list[VerifyResult]:
    """Report an approved run on the done items of the same experiment and context.

    Each outcome is recorded in ``<ledger_dir>/verifications.json``, so the same run
    is never reported twice and a finding that is already verified is not verified
    again until a later run reopens it. A dry run reads status but writes nothing.
    """
    verdict = _check_record(record)
    name = str(record["experiment"]["metadata"]["name"])
    context = record.get("context")
    symptoms = {str(s) for s in record.get("symptoms") or []}
    run_key = _run_key(record)
    ledger_path = Path(ledger_dir)
    ledger = _read_ledger(ledger_path)
    seen = {(str(e["findingId"]), str(e["runKey"])) for e in ledger}
    latest = {str(e["findingId"]): str(e["outcome"]) for e in ledger}

    results: list[VerifyResult] = []
    for finding in findings:
        if finding.experiment != name or finding.context != context:
            continue

        if (finding.id, run_key) in seen:
            results.append(
                _skipped(finding.id, "this run is already recorded for this finding", None, dry_run)
            )
            continue
        recurs = _recurs(finding, verdict, symptoms)
        if recurs is None:
            results.append(
                _skipped(
                    finding.id,
                    "the run was refuted, but this finding's symptom was not seen",
                    None,
                    dry_run,
                )
            )
            continue
        ref = tracker.find(finding.id)
        if ref is None:
            results.append(
                _skipped(finding.id, "no item is tracked for this finding", None, dry_run)
            )
            continue
        status = ItemStatus(tracker.read_status(ref))
        if status is ItemStatus.REJECTED:
            results.append(
                _skipped(
                    finding.id,
                    "the team rejected this item, so Tremor leaves it closed",
                    ref,
                    dry_run,
                )
            )
            continue
        if status is not ItemStatus.DONE:
            results.append(
                _skipped(finding.id, f"the item is {status.value}, not done", ref, dry_run)
            )
            continue
        if not recurs and latest.get(finding.id) == Outcome.VERIFIED.value:
            results.append(_skipped(finding.id, "already verified by an earlier run", ref, dry_run))
            continue

        outcome = Outcome.REOPENED if recurs else Outcome.VERIFIED
        if not dry_run:
            tracker.comment(ref, verification_comment(finding, record, outcome))
            if outcome is Outcome.REOPENED:
                tracker.reopen(ref)
            entry = {
                "findingId": finding.id,
                "runKey": run_key,
                "runStartedAt": record.get("startedAt"),
                "verdict": verdict,
                "outcome": outcome.value,
                "itemId": ref.id,
                "itemUrl": ref.url,
            }
            ledger.append(entry)
            seen.add((finding.id, run_key))
            latest[finding.id] = outcome.value
            _write_ledger(ledger_path, ledger)
        results.append(VerifyResult(finding.id, ref, outcome, f"the run {verdict}", dry_run))
    return results
