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

from tremor.attack_executor import ExecSend, MintStolenToken
from tremor.attack_guard import Probe, check_decoy_namespace
from tremor.attack_report import run_and_report
from tremor.attack_setup import NetworkLog

Send = Callable[[str, str, dict[str, Any] | None], tuple[int, str]]
ProbeFn = Callable[[], tuple[list[Probe], list[Probe]]]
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
    labels: Mapping[str, str],
    experiment: str,
    report_dir: Path,
    network_log: Path,
    probe: ProbeFn,
    exec_send: ExecSend | None = None,
    runner_send: Send | None = None,
    anonymous_send: Send | None = None,
    mint_stolen_token: MintStolenToken | None = None,
    attacker_image: str | None = None,
    firewall_image: str | None = None,
) -> Path:
    """Check the decoy namespace, run the probes, log every attempt, then run the step.

    ``labels`` are the namespace's labels, read by the runner, not the decoy: the decoy
    account may not read namespaces, and must not be able to. ``probe`` runs the decoy and
    control probe pods. Its attempts are logged before any check, so a refused run still
    leaves a record of what was tried. Nothing is sent if isolation is not shown.
    """
    check_decoy_namespace(namespace, labels, api_group=api_group)
    decoy, control = probe()
    log = NetworkLog(network_log)
    for source, probes in (("probe:decoy", decoy), ("probe:control", control)):
        for result in probes:
            log.record(
                source=source, destination=result.host, port=result.port, result=result.status
            )
    return run_and_report(
        step,
        send,
        namespace,
        dict(labels),
        api_group=api_group,
        decoy=decoy,
        control=control,
        experiment=experiment,
        report_dir=report_dir,
        network_log=network_log,
        exec_send=exec_send,
        runner_send=runner_send,
        anonymous_send=anonymous_send,
        mint_stolen_token=mint_stolen_token,
        attacker_image=attacker_image,
        firewall_image=firewall_image,
    )
