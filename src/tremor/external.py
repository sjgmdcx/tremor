"""What the runner asks of a tool that injects the fault itself, when it can be watched.

Most observe runs know nothing about the other tool. Where it has an API that says what its
run is doing, a :class:`Watched` lets Tremor check steady state before the fault, watch from
the moment it starts, stop it on an abort, and refuse to call a hypothesis held if the fault
never happened.
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tremor.sensitivity import PUBLIC, level


class ExternalRun(BaseModel):
    """The other tool's own run, as it last reported it."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    tool: str = level(PUBLIC)
    #: What the tool calls the experiment, and its id for this run of it.
    name: str = level(PUBLIC)
    run: str = level(PUBLIC)
    #: In the tool's own words.
    status: str = level(PUBLIC)
    started_at: str | None = level(PUBLIC, default=None)
    stopped_at: str | None = level(PUBLIC, default=None)


class Watched(Protocol):
    """One run of another tool. Every method may raise ``EngineError``, except ``settle``."""

    @property
    def stops(self) -> bool:
        """Whether an abort stops the other tool's run."""
        ...

    def prepare(self) -> None:
        """Before the steady-state check: make sure the fault is not already on."""
        ...

    def await_start(self) -> None:
        """Return once the fault is on."""
        ...

    def halt(self, *, wait: bool) -> str | None:
        """Stop the run, and with ``wait`` give it time to end. None if there is none."""
        ...

    def settle(self, *, wait: bool) -> tuple[ExternalRun | None, str | None]:
        """How the run ended, and why it cannot support a ``held`` verdict, if it cannot."""
        ...
