"""Runs one attack experiment end to end: reads the namespace, checks the guards, writes the report.

Probe targets come from the environment, never from the experiment file, so an experiment
cannot choose what counts as isolated. With no targets, isolation cannot be shown and the
run refuses.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from tremor.attack_guard import Connect, GuardError, probe_targets, tcp_connect
from tremor.attack_report import run_and_report

Send = Callable[[str, str, dict[str, Any] | None], tuple[int, str]]
_TARGET = re.compile(r"^\s*([A-Za-z0-9._-]+)=([A-Za-z0-9.\-]+):(\d{1,5})\s*$")


def parse_probe_targets(text: str) -> list[tuple[str, str, int]]:
    """Parse ``name=host:port`` entries separated by commas. Empty text gives no targets."""
    targets: list[tuple[str, str, int]] = []
    for entry in filter(None, (part.strip() for part in text.split(","))):
        match = _TARGET.match(entry)
        if match is None:
            raise ValueError(f"probe target {entry!r} must be name=host:port")
        targets.append((match.group(1), match.group(2), int(match.group(3))))
    return targets


def namespace_labels(send: Send, namespace: str) -> dict[str, str]:
    """The namespace's labels. A failed read gives none, so the decoy check then refuses."""
    status, text = send("GET", f"/api/v1/namespaces/{namespace}", None)
    if not 200 <= status <= 299:
        return {}
    labels = json.loads(text or "{}").get("metadata", {}).get("labels", {})
    return {str(k): str(v) for k, v in labels.items()}


def run_attack_experiment(
    step: str,
    namespace: str,
    *,
    send: Send,
    api_group: str,
    targets: list[tuple[str, str, int]],
    labels: Mapping[str, str],
    experiment: str,
    report_dir: Path,
    network_log: Path,
    connect: Connect = tcp_connect,
) -> Path:
    """Probe the targets, then run the step as the decoy.

    ``labels`` are the namespace's labels, read by the runner, not the decoy: the decoy
    account may not read namespaces, and must not be able to. Refuses before any step is sent
    if there are no targets or isolation fails.
    """
    if not targets:
        raise GuardError("no probe targets were given, so isolation is not shown")
    results = probe_targets(targets, connect)
    return run_and_report(
        step,
        send,
        namespace,
        dict(labels),
        api_group=api_group,
        probes=results,
        experiment=experiment,
        report_dir=report_dir,
        network_log=network_log,
    )
