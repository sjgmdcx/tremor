"""Writes an attack run's record into the report directory.

The record holds steps, outcomes and isolation only. Anything that looks like a
credential is refused, so a token can never reach a report file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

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


def write_attack_report(
    record: dict[str, Any],
    report_dir: Path,
    *,
    experiment: str,
    network_log: Path,
) -> Path:
    """Write ``attack-<experiment>.json`` and return its path."""
    if not _NAME.match(experiment):
        raise ValueError(f"experiment name {experiment!r} must be a plain lowercase name")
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
