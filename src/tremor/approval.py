"""Hash-bound approval records.

An approval says that a named person reviewed one exact version of an experiment
file and agreed it may run. The record stores the SHA-256 of the file's bytes, so
any edit, however small, invalidates it and the file must be approved again.

The in-cluster runner uses signed approvals instead; see :mod:`tremor.signed_approval`.

This is a record of a claim, not authentication: ``approvedBy`` is whatever name was
passed to ``tremor approve``. The protection comes from keeping approvals in a place
only reviewers can write to, such as a protected branch, and from ``tremor run
--approved`` refusing any file whose hash does not match.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.alias_generators import to_camel

from tremor.schema import ExperimentLoadError, load_experiment

APPROVAL_SCHEMA_VERSION = 1


class ApprovalError(Exception):
    """An approval is missing, unreadable, stale, or could not be written."""


class Approval(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)

    schema_version: int = APPROVAL_SCHEMA_VERSION
    experiment: str
    file_hash: str
    approved_by: str
    approved_at: datetime
    note: str | None = None


def file_hash(path: Path | str) -> str:
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()


def approval_path(approvals_dir: Path | str, experiment_name: str) -> Path:
    return Path(approvals_dir) / f"{experiment_name}.json"


def read_approval(path: Path | str) -> Approval:
    try:
        return Approval.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValidationError, json.JSONDecodeError) as exc:
        raise ApprovalError(f"approval {path} is unreadable: {exc}") from exc


def write_approval(
    file: Path | str,
    approvals_dir: Path | str,
    *,
    approved_by: str,
    note: str | None = None,
) -> Path:
    """Validate the experiment, then record an approval of its current bytes."""
    if not approved_by.strip():
        raise ApprovalError("an approver name is required")
    try:
        exp = load_experiment(file)
    except (ExperimentLoadError, ValidationError) as exc:
        raise ApprovalError(f"{file}: invalid experiment, not approved\n{exc}") from exc
    record = Approval(
        experiment=exp.metadata.name,
        file_hash=file_hash(file),
        approved_by=approved_by.strip(),
        approved_at=datetime.now(timezone.utc),
        note=note,
    )
    path = approval_path(approvals_dir, exp.metadata.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record.model_dump_json(indent=2, by_alias=True) + "\n", encoding="utf-8")
    return path


def require_approval(file: Path | str, approvals_dir: Path | str) -> Approval:
    """Return the approval for the file's current bytes or raise :class:`ApprovalError`."""
    try:
        exp = load_experiment(file)
    except (ExperimentLoadError, ValidationError) as exc:
        raise ApprovalError(f"{file}: invalid experiment\n{exc}") from exc
    path = approval_path(approvals_dir, exp.metadata.name)
    if not path.exists():
        raise ApprovalError(
            f"no approval for {exp.metadata.name!r} in {approvals_dir}; run tremor approve first"
        )
    record = read_approval(path)
    if record.file_hash != file_hash(file):
        raise ApprovalError(
            f"{file} has changed since it was approved by {record.approved_by}; "
            "review it and run tremor approve again"
        )
    return record
