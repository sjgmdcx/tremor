"""The engine interface.

An engine turns an engine-neutral :class:`~tremor.schema.Experiment` into a
real fault and knows how to stop it. The runner only talks to this protocol,
so the native Kubernetes engine and planned adapters for other fault injection
systems (Gremlin and the cloud providers' services) are
interchangeable.

Planned mapping for the Gremlin adapter (not built yet): ``inject`` maps to
``POST /attacks`` and returns the execution id in ``Injection.details``;
``halt`` maps to halting that execution; ``snapshot`` and ``restore`` stay
on the Kubernetes API so evidence and recovery are judged the same way
whichever engine injected the fault.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from tremor.schema import Experiment
from tremor.sensitivity import INTERNAL, level


class EngineError(Exception):
    """The engine could not inject, observe or halt a fault."""


class TargetSnapshot(BaseModel):
    """What the blast radius looked like at one moment."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    namespace: str
    label_selector: str
    pods: list[str]
    ready: list[str]
    taken_at: datetime | None = None
    #: Node faults only: the target nodes, which of them are Ready, and which are cordoned.
    nodes: list[str] = Field(default_factory=list)
    ready_nodes: list[str] = Field(default_factory=list)
    cordoned_nodes: list[str] = Field(default_factory=list)


class RestoreResult(BaseModel):
    """Whether the blast radius returned to its baseline after the fault."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    ok: bool
    detail: str = level(INTERNAL)
    waited_seconds: float
    #: Steps a person must take because Tremor could not undo the fault itself.
    manual_actions: list[str] = level(INTERNAL, default_factory=list)


class Injection(BaseModel):
    """Record of a fault an engine started."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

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

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        """Return the blast radius to its ``before`` state, or report why not.

        Must not raise for a target that stays unhealthy: that is a result.
        """
        ...


@runtime_checkable
class PlansRestore(Protocol):
    """An engine that can say how to undo its fault by hand before it injects."""

    def planned_restore(self, experiment: Experiment) -> list[str]:
        """Manual undo steps, written into the report before the fault starts."""
        ...


#: The kinds of undo step the fault ledger knows how to carry out without the run.
UndoKind = Literal[
    "delete-chaos-object",
    "uncordon",
    "start-vm",
    "recover-chaosd",
    "restore-manifest",
    "restore-replicas",
    "undo-restart",
]


class UndoAction(BaseModel):
    """One step that undoes a change an engine is about to make.

    Engines record it in the fault ledger *before* making the change, with every
    detail needed to undo it later from another process that has never seen the
    experiment file. Each undo must be safe to repeat and safe to run when the change
    never happened.
    """

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    kind: UndoKind
    label: str
    #: The command a person runs if Tremor cannot undo the change itself.
    manual: str
    params: dict[str, str] = Field(default_factory=dict)


#: Called by an engine before each change. Raises if the step could not be recorded,
#: in which case the engine must not make the change.
UndoRecorder = Callable[[UndoAction], None]


@runtime_checkable
class RecordsUndo(Protocol):
    """An engine that reports each change it makes to the fault ledger before making it."""

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        """Use ``recorder`` for this run. ``run_id`` names the run in any marker it leaves."""
        ...


#: Raises when the run must stop. Never an EngineError, so an engine lets it through.
StopCheck = Callable[[], None]


@runtime_checkable
class StopsEarly(Protocol):
    """An engine whose injection can take a while and can be stopped part-way.

    It calls the check between changes and while it waits. Restore must then cope
    with a fault that was only partly injected.
    """

    def set_stop_check(self, check: StopCheck | None) -> None: ...


def record_undo(recorder: UndoRecorder | None, action: UndoAction) -> None:
    """Record ``action`` before a change. Raises :class:`EngineError` if it was not recorded."""
    if recorder is None:
        return
    try:
        recorder(action)
    except EngineError:
        raise
    except Exception as exc:
        raise EngineError(
            f"could not record {action.label!r} in the fault ledger, so it was not done: {exc}"
        ) from exc
