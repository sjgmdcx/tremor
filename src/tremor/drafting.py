"""Agent drafting: an optional writer for the words of a tracker item.

A drafter turns a finding into a title, a problem statement and possible
approaches. It never supplies evidence. Tremor renders the evidence block itself
from the finding, so text written by a model cannot change a count, a date or a
report path.

Drafts are validated against a strict schema. If a drafter fails, times out or
returns something invalid, the item is created from Tremor's own template and the
reason is recorded on the result. Drafting is off unless a command is configured.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Callable
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tremor.findings import Finding

DRAFT_TIMEOUT_SECONDS = 60.0

RunFn = Callable[[list[str], bytes, float], tuple[int, bytes]]


class DraftError(RuntimeError):
    """A drafter could not produce a valid draft."""


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    problem: str = Field(min_length=1, max_length=1000)
    approaches: list[str] = Field(min_length=1, max_length=8)


def parse_draft(text: str) -> Draft:
    try:
        return Draft.model_validate_json(text)
    except ValidationError as exc:
        raise DraftError(f"draft failed validation: {exc.errors()[0]['msg']}") from exc
    except ValueError as exc:
        raise DraftError("draft is not valid JSON") from exc


class Drafter(Protocol):
    def draft(self, finding: Finding) -> Draft: ...


_TEMPLATES: dict[str, tuple[str, list[str]]] = {
    "refuted": (
        "Hypothesis refuted in {experiment}",
        ["Review the steady-state probes and the fault that refuted the hypothesis."],
    ),
    "repeated_refutation": (
        "Hypothesis refuted repeatedly in {experiment}",
        ["Decide whether the hypothesis or the system should change."],
    ),
    "abort_tripped": (
        "Abort condition tripped in {experiment}",
        ["Review the abort threshold and the behaviour that tripped it."],
    ),
    "restore_slow": (
        "Restore was slow in {experiment}",
        ["Review restore timeouts and how long recovery takes."],
    ),
    "restore_failed": (
        "Restore failed in {experiment}",
        ["Review how the fault is undone and check the target's state by hand."],
    ),
    "single_replica": (
        "Single replica in {experiment}",
        ["Consider running more than one replica for the affected workload."],
    ),
}


class TemplateDrafter:
    """Fixed text per finding kind. Needs no external program."""

    def draft(self, finding: Finding) -> Draft:
        title, approaches = _TEMPLATES[finding.kind.value]
        where = finding.experiment
        return Draft(
            title=title.format(experiment=where),
            problem=f"Tremor observed {finding.kind.value} in {where}.",
            approaches=list(approaches),
        )


def _default_run(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes]:
    try:
        completed = subprocess.run(  # noqa: S603 (argv from the operator's own command, no shell)
            argv, input=stdin, capture_output=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DraftError(f"draft command failed to run: {exc}") from exc
    return completed.returncode, completed.stdout


class CommandDrafter:
    """Runs the operator's own command: finding JSON on stdin, draft JSON on stdout.

    The command is split with shlex and run without a shell. Any provider can sit
    behind it, and Tremor does not name one.
    """

    def __init__(self, command: str, run: RunFn | None = None) -> None:
        argv = shlex.split(command)
        if not argv:
            raise DraftError("draft command is empty")
        self._argv = argv
        self._run = run or self._run_default

    @staticmethod
    def _run_default(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes]:
        return _default_run(argv, stdin, timeout)

    def draft(self, finding: Finding) -> Draft:
        payload: dict[str, Any] = {
            "kind": finding.kind.value,
            "experiment": finding.experiment,
            "context": finding.context,
            "occurrences": finding.occurrences,
            "firstSeen": finding.first_seen,
            "lastSeen": finding.last_seen,
        }
        code, out = self._run(
            self._argv, json.dumps(payload).encode("utf-8"), DRAFT_TIMEOUT_SECONDS
        )
        if code != 0:
            raise DraftError(f"draft command exited with {code}")
        return parse_draft(out.decode("utf-8", errors="replace"))
