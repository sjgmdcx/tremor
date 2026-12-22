"""Experiment lifecycle as contract states.

An experiment file moves through six states, like a contract: it is drafted, reviewed
and signed off, carried out, and closed with an outcome. Any change to the signed text
is an amendment that needs a new sign-off. Every transition is an existing command, so
Tremor keeps no separate state file. The state is derived from three things already on
disk: the file's SHA-256, its approval record and the run records.

- ``draft``: the file validates but has no approval. ``tremor validate`` and ``tremor
  plan`` work on drafts.
- ``review``: ``tremor approve --by`` recorded a named approval of the current bytes.
  The file may now run with ``tremor run --approved``.
- ``executed``: an approved run took place but reached no verdict (inconclusive), or
  is still in progress.
- ``completed``: the latest approved run held.
- ``refuted``: the latest approved run refuted the hypothesis.
- ``amended``: the file changed after its approval. It needs a new ``tremor approve``.

Only approved, non-dry runs of the approved bytes, started after the approval, move the
state. An unapproved run, a dry run or one refused by a change window leaves it where it
was. An approval is a record of
a claim, not a signature; see :mod:`tremor.approval`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from enum import Enum
from typing import Any, NamedTuple

from tremor.approval import Approval


class LifecycleState(str, Enum):
    DRAFT = "draft"
    REVIEW = "review"
    EXECUTED = "executed"
    COMPLETED = "completed"
    REFUTED = "refuted"
    AMENDED = "amended"


class Transition(NamedTuple):
    from_state: LifecycleState | None
    to_state: LifecycleState
    command: str
    when: str


_S = LifecycleState
_VALIDATE = "tremor validate / tremor plan"
_APPROVE = "tremor approve --by"
_RUN = "tremor run --approved"
_EDIT = "edit the file (new hash)"

#: Every allowed move. A ``None`` source is a new file.
TRANSITIONS: tuple[Transition, ...] = (
    Transition(None, _S.DRAFT, _VALIDATE, "the file validates and has no approval"),
    Transition(_S.DRAFT, _S.REVIEW, _APPROVE, "a named person approves the current bytes"),
    Transition(_S.AMENDED, _S.REVIEW, _APPROVE, "a named person approves the amended bytes"),
    *(
        Transition(src, dst, _RUN, when)
        for src in (_S.REVIEW, _S.EXECUTED, _S.COMPLETED, _S.REFUTED)
        for dst, when in (
            (_S.EXECUTED, "the approved run is inconclusive or still in progress"),
            (_S.COMPLETED, "the approved run holds"),
            (_S.REFUTED, "the approved run refutes the hypothesis"),
        )
    ),
    *(
        Transition(src, _S.AMENDED, _EDIT, "the file no longer matches its approval")
        for src in (_S.REVIEW, _S.EXECUTED, _S.COMPLETED, _S.REFUTED)
    ),
)

_BY_VERDICT = {
    "held": LifecycleState.COMPLETED,
    "refuted": LifecycleState.REFUTED,
    "inconclusive": LifecycleState.EXECUTED,
}


def state_after_run(
    before: LifecycleState, *, approved: bool, dry_run: bool, verdict: str
) -> LifecycleState:
    """The state a run leaves the file in. Only an approved, real run moves it."""
    if not approved or dry_run:
        return before
    return _BY_VERDICT.get(verdict, LifecycleState.EXECUTED)


def _started(record: Mapping[str, Any]) -> datetime | None:
    value = record.get("startedAt")
    if not isinstance(value, str):
        return None
    if value.endswith("Z"):
        # Pydantic writes UTC as "Z", which fromisoformat only accepts from Python 3.11.
        value = value[:-1] + "+00:00"
    try:
        started = datetime.fromisoformat(value)
    except ValueError:
        return None
    return started if started.tzinfo is not None else started.replace(tzinfo=timezone.utc)


def _record_name(record: Mapping[str, Any]) -> object:
    exp = record.get("experiment")
    meta = exp.get("metadata") if isinstance(exp, Mapping) else None
    return meta.get("name") if isinstance(meta, Mapping) else None


def current_state(
    experiment: str,
    current_hash: str,
    approval: Approval | None,
    records: Iterable[Mapping[str, Any]],
) -> LifecycleState:
    """Derive the file's state from its hash, its approval and past run records."""
    if approval is None:
        return LifecycleState.DRAFT
    if approval.file_hash != current_hash:
        return LifecycleState.AMENDED
    latest: tuple[datetime, str] | None = None
    for record in records:
        started = _started(record)
        if (
            started is None
            or _record_name(record) != experiment
            or record.get("fileHash") != current_hash
            or not record.get("approvedBy")
            or record.get("dryRun")
            or record.get("status") == "refused"
            or started < approval.approved_at
        ):
            continue
        if latest is None or started > latest[0]:
            latest = (started, str(record.get("verdict")))
    if latest is None:
        return LifecycleState.REVIEW
    return state_after_run(LifecycleState.REVIEW, approved=True, dry_run=False, verdict=latest[1])
