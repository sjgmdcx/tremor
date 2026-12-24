"""An engine from outside Tremor, as an organisation would write one."""

from __future__ import annotations

from tremor.engines.base import EngineError, UndoAction, UndoRecorder
from tremor.engines.registry import EngineRequest, EngineSpec, FaultSupport
from tremor.ledger import Undoer
from tremor.schema import Experiment

from .fakes import FakeEngine

#: What each build was asked for, and which undo steps ran. Tests clear them.
BUILT: list[EngineRequest] = []
UNDONE: list[tuple[str | None, str]] = []


class PluginEngine(FakeEngine):
    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        pass


def _build(request: EngineRequest) -> PluginEngine:
    BUILT.append(request)
    return PluginEngine(name="acme")


def _check(experiment: Experiment) -> None:
    if experiment.blast_radius.namespace == "acme-refuses":
        raise EngineError("acme does not work in namespace acme-refuses")


def _undoer(context: str | None) -> Undoer:
    def undo(action: UndoAction) -> tuple[str, str]:
        UNDONE.append((context, action.label))
        return "undone", "put back"

    return undo


#: No jitter, no peer by address, no percent.
ENGINE = EngineSpec(
    name="acme",
    needs="the acme agent",
    faults={
        "network-latency": FaultSupport(
            fields=frozenset(
                {
                    "fault.latency",
                    "fault.peer.labelSelector",
                    "blastRadius.labelSelector",
                    "blastRadius.maxPods",
                }
            ),
            halt=True,
            undo="reverts",
        ),
        "pod-delete": FaultSupport(
            fields=frozenset({"blastRadius.labelSelector", "blastRadius.maxPods"}),
            halt=False,
            undo="heals",
        ),
    },
    build=_build,
    check=_check,
    undoers={"remove-rule": _undoer},
)

NOT_AN_ENGINE = object()
