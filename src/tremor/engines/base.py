"""The engine interface.

An engine turns an engine-neutral :class:`~tremor.schema.Experiment` into a
real fault and knows how to stop it. The runner only talks to this protocol,
so the native Kubernetes, Chaos Mesh, LitmusChaos and chaosd engines are interchangeable.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel

from tremor.schema import Experiment
from tremor.sensitivity import INTERNAL, level

#: Tremor's own engine, used when nothing names another.
NATIVE_ENGINE = "kubernetes"
CHAOS_MESH_ENGINE = "chaos-mesh"
ENVOY_GATEWAY_ENGINE = "envoy-gateway"
ISTIO_ENGINE = "istio"
LITMUS_ENGINE = "litmus"
TOXIPROXY_ENGINE = "toxiproxy"
#: Names no other engine can take. See :mod:`tremor.engines.builtin`.
BUILTIN_ENGINES = (
    NATIVE_ENGINE,
    CHAOS_MESH_ENGINE,
    LITMUS_ENGINE,
    ENVOY_GATEWAY_ENGINE,
    ISTIO_ENGINE,
    TOXIPROXY_ENGINE,
)


class EngineError(Exception):
    """The engine could not inject, observe or halt a fault."""


class NothingOptedIn(EngineError):
    """No pod has the experiment's opt-in label, so nothing was changed. Not a sign of damage."""


def describe_error(exc: Exception) -> str:
    """An API client's exception in words, saying so if it was a timeout."""
    text = str(exc) or type(exc).__name__
    if isinstance(exc, TimeoutError) or "timed out" in text.lower() or "timeout" in text.lower():
        return f"timed out: {text}"
    return text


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
    #: What else the engine recorded. May hold network addresses.
    details: dict[str, Any] = level(INTERNAL, default_factory=dict)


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
class ReportsPartial(Protocol):
    """An engine that hits its targets one by one and can say which it got to."""

    def injected_so_far(self) -> Injection | None:
        """What the latest ``inject`` did, also if it then failed. None if it did nothing."""
        ...


@runtime_checkable
class PlansRestore(Protocol):
    """An engine that can say how to undo its fault by hand before it injects."""

    def planned_restore(self, experiment: Experiment) -> list[str]:
        """Manual undo steps, written into the report before the fault starts."""
        ...


#: A kind of undo step that ``tremor recover`` can carry out without the run. Built-in
#: engines use a bare name (see ``build_undoers`` in :mod:`tremor.cli`). Any other engine
#: uses ``<engine name>/<step>``, with the step in its ``undoers``.
UndoKind = Annotated[str, StringConstraints(pattern=r"^([a-z0-9][-a-z0-9]*/)?[a-z0-9][-a-z0-9]*$")]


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


@runtime_checkable
class ChecksFault(Protocol):
    """An engine that can tell whether its fault was still there when the window ended.

    For a fault that something else in the cluster can take away. A hypothesis that held
    without its fault has not been tested.
    """

    def fault_doubt(self, injection: Injection) -> str | None:
        """Why the fault may not have lasted, or None. Must not raise."""
        ...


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
