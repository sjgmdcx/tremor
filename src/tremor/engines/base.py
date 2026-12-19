"""The engine interface.

An engine turns an engine-neutral :class:`~tremor.schema.Experiment` into a
real fault and knows how to stop it. The runner only talks to this protocol,
so the native Kubernetes engine and the planned Gremlin adapter are
interchangeable.

Mapping for the Gremlin adapter (Week 3, not built): ``inject`` maps to
``POST /attacks`` and returns the execution id in ``Injection.details``;
``halt`` maps to halting that execution; ``snapshot`` stays on the
Kubernetes API so evidence is gathered the same way whichever engine runs.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from tremor.schema import Experiment


class EngineError(Exception):
    """The engine could not inject, observe or halt a fault."""


class TargetSnapshot(BaseModel):
    """What the blast radius looked like at one moment."""

    model_config = ConfigDict(frozen=True)

    namespace: str
    label_selector: str
    pods: list[str]
    ready: list[str]
    taken_at: datetime | None = None


class Injection(BaseModel):
    """Record of a fault an engine started."""

    model_config = ConfigDict(frozen=True)

    engine: str
    fault_type: str
    targets: list[str]
    started_at: datetime
    dry_run: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


@runtime_checkable
class Engine(Protocol):
    name: str

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        """Observe the pods inside the experiment's blast radius."""
        ...

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        """Start the fault. With ``dry_run`` select targets but change nothing."""
        ...

    def halt(self, injection: Injection) -> str:
        """Stop the fault early if possible and return a note for the report."""
        ...
