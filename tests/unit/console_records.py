"""Real run records for the console tests, made by the runner's own model."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tremor.engines.base import Injection, RestoreResult, TargetSnapshot
from tremor.report import render_markdown
from tremor.runner import ProbeResult, RunResult, RunStatus, Verdict
from tremor.schema import Experiment
from tremor.symptoms import Symptom

START = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def experiment(name: str = "demo", **changes: Any) -> Experiment:
    """The usual experiment, with ``changes`` to its top-level blocks as YAML gives them."""
    return Experiment.model_validate(
        {
            "apiVersion": "tremor/v1alpha1",
            "kind": "Experiment",
            "metadata": {"name": name},
            "hypothesis": "Deleting one pod does not interrupt the service.",
            "steadyState": {
                "allowedHosts": ["web.shop.svc"],
                "intervalSeconds": 2,
                "probes": [{"name": "web", "type": "http", "url": "http://web.shop.svc/"}],
            },
            "fault": {"type": "pod-delete"},
            "blastRadius": {"namespace": "shop", "labelSelector": "app=web"},
            "abortConditions": [{"probe": "web", "consecutiveFailures": 3}],
            "duration": "20s",
            **changes,
        }
    )


def result(
    name: str = "demo", *, refuted: bool = False, minutes: int = 0, **changes: Any
) -> RunResult:
    started = START + timedelta(minutes=minutes)

    def probe(seconds: float, phase: str, ok: bool = True) -> ProbeResult:
        return ProbeResult(
            name="web",
            type="http",
            phase=phase,
            ok=ok,
            detail="HTTP 200" if ok else "HTTP 503, expected 200",
            symptom=None if ok else Symptom.PROBE_HTTP_STATUS,
            at=started + timedelta(seconds=seconds),
            elapsed_seconds=seconds,
        )

    fields: dict[str, Any] = {
        "tremor_version": "0.0.1",
        "run_id": f"run{minutes:04d}",
        "experiment": experiment(name),
        "engine": "kubernetes",
        "context": "in-cluster",
        "approved_by": "alice",
        "status": RunStatus.ABORTED if refuted else RunStatus.COMPLETED,
        "verdict": Verdict.REFUTED if refuted else Verdict.HELD,
        "symptoms": [Symptom.PROBE_HTTP_STATUS, Symptom.ABORT_TRIPPED] if refuted else [],
        "dry_run": False,
        "started_at": started,
        "finished_at": started + timedelta(seconds=30),
        "before": TargetSnapshot(
            namespace="shop", label_selector="app=web", pods=["web-1", "web-2"], ready=["web-1"]
        ),
        "after": TargetSnapshot(
            namespace="shop", label_selector="app=web", pods=["web-2", "web-3"], ready=["web-2"]
        ),
        "injection": Injection(
            engine="kubernetes",
            fault_type="pod-delete",
            targets=["web-1"],
            started_at=started + timedelta(seconds=1),
        ),
        "probe_results": [
            probe(0.1, "before"),
            probe(2, "during", ok=not refuted),
            probe(4, "during", ok=not refuted),
            probe(6, "during", ok=not refuted),
            probe(29, "after"),
        ],
        "abort_reason": "probe 'web' failed 3 consecutive time(s) (limit 3)" if refuted else None,
        "restore": RestoreResult(ok=True, detail="2 ready pods", waited_seconds=8.5),
    }
    return RunResult(**{**fields, **changes})


def record(run: RunResult) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(run.model_dump_json(by_alias=True))
    return loaded


def run_name(run: RunResult) -> str:
    return run.started_at.strftime("%Y%m%dT%H%M%S.%fZ")


def run_files(run: RunResult) -> dict[str, bytes]:
    return {
        "report.json": (run.model_dump_json(indent=2, by_alias=True) + "\n").encode(),
        "report.md": render_markdown(run).encode(),
    }


def store(root: Path, run: RunResult) -> str:
    """Write the run as a run Job hands it to the volume. Returns its console id."""
    name = run.experiment.metadata.name
    out = root / name / run_name(run)
    out.mkdir(parents=True)
    for filename, body in run_files(run).items():
        (out / filename).write_bytes(body)
    return f"{name}/{run_name(run)}"
