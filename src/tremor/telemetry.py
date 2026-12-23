"""What one run tells the systems watching the cluster, as the tool config asks.

Builds the run's observers: Kubernetes Events on its targets (:mod:`tremor.events`) and
OpenTelemetry spans and log records (:mod:`tremor.otlp`). Neither can change a run.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from tremor.events import TargetEvents
from tremor.kube import in_pod, pod_namespace
from tremor.otlp import RunTrace
from tremor.schema import Experiment, is_external_fault
from tremor.toolconfig import OtlpSettings, ToolConfig

if TYPE_CHECKING:
    from tremor.runner import ProbeResult, RunObserver, RunResult

#: How long a finished run waits, in all, for its last Events and exports.
FLUSH_SECONDS = 5.0


def _resource(settings: OtlpSettings) -> dict[str, str]:
    """The pod this run is in, then the operator's own attributes, which win."""
    found = {}
    if in_pod():
        found = {
            "k8s.namespace.name": pod_namespace(),
            "k8s.pod.name": os.environ.get("HOSTNAME"),
        }
    return {**{k: v for k, v in found.items() if v}, **settings.resource_attributes}


class RunTelemetry:
    def __init__(
        self,
        config: ToolConfig,
        experiment: Experiment,
        run_id: str,
        *,
        event_apis: Callable[[], tuple[Any, Any]],
        headers: Mapping[str, str],
        dry_run: bool,
    ) -> None:
        self.problems: list[str] = []
        self._events: TargetEvents | None = None
        self._trace: RunTrace | None = None
        # A watch injects nothing, so it has no targets to write Events on.
        if config.telemetry.events and not dry_run and not is_external_fault(experiment):
            try:
                self._events = TargetEvents(*event_apis(), experiment, run_id)
            except Exception as exc:
                self.problems.append(f"Kubernetes Events: none written: {exc}")
        otlp = config.telemetry.otlp
        if otlp is not None:
            self._trace = RunTrace(
                otlp.endpoint, experiment, run_id, headers=headers, resource=_resource(otlp)
            )

    @property
    def observers(self) -> list[RunObserver]:
        return [o for o in (self._events, self._trace) if o is not None]

    def probe(self, result: ProbeResult) -> None:
        if self._trace is not None:
            self._trace.probe(result)

    def finish(self, result: RunResult) -> None:
        """Queue the last Events and exports. Returns at once."""
        if self._events is not None:
            self._events.finish(result)
        if self._trace is not None:
            self._trace.finish(result)

    def close(self) -> list[str]:
        """Give what is queued a bounded time to go. Returns what did not, for stderr."""
        deadline = time.monotonic() + FLUSH_SECONDS
        for label, part in (("Kubernetes Events", self._events), ("OpenTelemetry", self._trace)):
            if part is None:
                continue
            problem = part.close(max(0.0, deadline - time.monotonic()))
            if problem is not None:
                self.problems.append(f"{label}: {problem}")
        return self.problems
