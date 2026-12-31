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


def split_logs(text: str) -> dict[str, list[str]]:
    """A stand-in pod's log, by the ARTEXXETRA input that reads each line.

    ``sensor`` lines are Zeek DNS records (``-sensor-log``), ``net`` lines are network flows
    (``-net-log``), ``app`` lines the application log and ``web`` lines the web log. Anything
    else is dropped.
    """
    split: dict[str, list[str]] = {"app": [], "web": [], "net": [], "sensor": []}
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        if "query" in value and "ts" in value:
            split["sensor"].append(line)
        elif "destination" in value and "protocol" in value:
            split["net"].append(line)
        elif "action" in value:
            split["app"].append(line)
        elif "uri" in value:
            split["web"].append(line)
    return split


def _write_logs(text: str, report_dir: Path, *, experiment: str) -> dict[str, str]:
    """Write each kind of line in a stand-in pod's log to its own file, and return the paths."""
    paths: dict[str, str] = {}
    for kind, lines in split_logs(text).items():
        if not lines:
            continue
        if not _NAME.match(experiment):
            raise ValueError(f"experiment name {experiment!r} must be a plain lowercase name")
        report_dir.mkdir(parents=True, exist_ok=True)
        path = report_dir / f"{kind}-{experiment}.jsonl"
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        paths[kind] = str(path)
    return paths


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
    mint_stolen_token: Any = None,
    attacker_image: str | None = None,
    firewall_image: str | None = None,
) -> Path:
    """Run one named step through the executor and write its report. Returns the report path.

    Guards run inside the executor, so a refused run writes no report and sends nothing.
    ``exec_send`` is only used by the shell-in-pod step. ``runner_send`` also runs the web and
    AI and network steps, whose stand-in pod's log is saved beside the report before the range goes.
    ``mint_stolen_token`` is only used by the stolen-token-replay step, to mint a token bound
    to its throwaway pod and build a transport with it. ``firewall_image`` is only used by the
    two feature 70 steps, to run a LeWAF firewall in front of the decoy site.
    """
    from tremor.attack_executor import run_attack_step

    logs: list[str] = []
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
        mint_stolen_token=mint_stolen_token,
        attacker_image=attacker_image,
        firewall_image=firewall_image,
        keep_log=logs.append,
    )
    saved = _write_logs("".join(logs), report_dir, experiment=experiment)
    if saved:
        record = {**record, "logs": saved}
    return write_attack_report(record, report_dir, experiment=experiment, network_log=network_log)
