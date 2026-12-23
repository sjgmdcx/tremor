"""AWS Fault Injection Service integration.

FIS injects the fault. Tremor watches. When FIS reports that an experiment
is running, the handler starts an observe run of the matching Tremor file.
If that run is refuted and stop_on_refute is set, the handler calls FIS
StopExperiment. Tremor never injects faults for FIS and never restores them.

Field names follow the FIS EventBridge event as documented by AWS. They are
not verified against a live account; tests/live/test_fis.py does that, opt-in.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from tremor.probes import ProbeEvaluator
from tremor.runner import RunResult, Verdict, run_experiment
from tremor.schema import Experiment

FIS_SOURCE = "aws.fis"
FIS_DETAIL_TYPE = "FIS Experiment State Change"
RUNNING = "running"


class FisError(RuntimeError):
    """Raised when FIS returns something the handler cannot use."""


@dataclass(frozen=True)
class StateChange:
    experiment_id: str
    status: str


@dataclass(frozen=True)
class FisOutcome:
    action: str
    result: RunResult | None = None
    stopped_status: str | None = None


def parse_state_change(event: Mapping[str, Any]) -> StateChange | None:
    """Return the state change in an EventBridge event, or None if it is not one."""
    if event.get("source") != FIS_SOURCE or event.get("detail-type") != FIS_DETAIL_TYPE:
        return None
    detail = event.get("detail")
    if not isinstance(detail, Mapping):
        return None
    state = detail.get("new-state")
    experiment_id = detail.get("experiment-id")
    if not isinstance(state, Mapping) or not isinstance(experiment_id, str):
        return None
    status = state.get("status")
    if not isinstance(status, str):
        return None
    return StateChange(experiment_id=experiment_id, status=status)


def stop_experiment(client: Any, experiment_id: str) -> str:
    """Call FIS StopExperiment and return the status it reports."""
    response = client.stop_experiment(id=experiment_id)
    try:
        status = response["experiment"]["state"]["status"]
    except (KeyError, TypeError) as exc:
        raise FisError("StopExperiment returned no experiment status") from exc
    if not isinstance(status, str):
        raise FisError("StopExperiment returned a non-string status")
    return status


def build_fis_client() -> Any:
    """Create a boto3 FIS client. boto3 is imported here, so it is needed only by this path."""
    boto3 = importlib.import_module("boto3")
    return boto3.client("fis")


def handle_state_change(
    experiment: Experiment,
    event: Mapping[str, Any],
    *,
    fis_experiment_id: str,
    client: Any | None,
    stop_on_refute: bool,
    prober: ProbeEvaluator,
    context: str | None = None,
    cluster_uid: str | None = None,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> FisOutcome:
    """Start an observe run when FIS reports the expected experiment as running."""
    change = parse_state_change(event)
    if change is None or change.experiment_id != fis_experiment_id:
        return FisOutcome(action="ignored")
    if change.status != RUNNING:
        return FisOutcome(action="ignored")

    result = run_experiment(
        experiment,
        None,
        prober=prober,
        observe=True,
        context=context,
        cluster_uid=cluster_uid,
        started_by=f"aws-fis:{fis_experiment_id}",
        sleep=sleep,
        clock=clock,
    )

    stopped: str | None = None
    if stop_on_refute and result.verdict is Verdict.REFUTED:
        if client is None:
            raise FisError("stop_on_refute is set but no FIS client was supplied")
        stopped = stop_experiment(client, fis_experiment_id)
    return FisOutcome(action="observed", result=result, stopped_status=stopped)
