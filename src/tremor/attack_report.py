"""Writes an attack run's record into the report directory.

The record holds steps, outcomes and isolation only. Anything that looks like a
credential is refused, so a token can never reach a report file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from tremor.attack_guard import Probe

SCHEMA_VERSION = 1
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_FORBIDDEN_KEYS = ("token", "secret", "password", "credential", "authorization", "bearer")


def _refuse_credentials(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for key, inner in value.items():
            if any(word in str(key).lower() for word in _FORBIDDEN_KEYS):
                raise ValueError(f"credential-like key {path}{key} is not allowed in a report")
            _refuse_credentials(inner, f"{path}{key}.")
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            _refuse_credentials(inner, f"{path}{index}.")


def _check_name(experiment: str) -> None:
    if not _NAME.match(experiment):
        raise ValueError(f"experiment name {experiment!r} must be a plain lowercase name")


def write_attack_report(
    record: dict[str, Any],
    report_dir: Path,
    *,
    experiment: str,
    network_log: Path,
) -> Path:
    """Write ``attack-<experiment>.json`` and return its path."""
    _check_name(experiment)
    _refuse_credentials(record)
    report_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "schemaVersion": SCHEMA_VERSION,
        "experiment": experiment,
        "networkLog": str(network_log),
        **record,
    }
    path = report_dir / f"attack-{experiment}.json"
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def run_and_report(
    step: str,
    send: Any,
    namespace: str,
    labels: Any,
    *,
    api_group: str,
    decoy: list[Probe],
    control: list[Probe],
    experiment: str,
    report_dir: Path,
    network_log: Path,
    exec_send: Any = None,
    runner_send: Any = None,
    anonymous_send: Any = None,
    attacker_image: str | None = None,
) -> Path:
    """Run one named step through the executor and write its report. Returns the report path.

    Guards run inside the executor, so a refused run writes no report and sends nothing.
    ``exec_send`` and ``runner_send`` are only used by the shell-in-pod step.
    """
    from tremor.attack_executor import run_attack_step

    _check_name(experiment)
    written: list[str] = []

    def keep(kind: str, lines: list[str]) -> None:
        name = f"artex-{kind}-{experiment}.jsonl"
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / name).write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        written.append(name)

    record = run_attack_step(
        step,
        send,
        namespace,
        labels,
        api_group=api_group,
        decoy=decoy,
        control=control,
        exec_send=exec_send,
        runner_send=runner_send,
        anonymous_send=anonymous_send,
        attacker_image=attacker_image,
        log_sink=keep,
    )
    if written:
        record["artexLogs"] = written
    return write_attack_report(record, report_dir, experiment=experiment, network_log=network_log)
