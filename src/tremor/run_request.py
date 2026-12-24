"""Runs that another tool asks for: the ``ExperimentRunRequest``.

A chaos platform creates one to run an Experiment that somebody has already approved for
on-demand runs (``spec.onDemand`` of a signed approval, see :mod:`tremor.signed_approval`).
The request names the Experiment and nothing else about the run. It cannot approve, change a
limit or pick a target, so an account that may only create requests can start no more than
the approvers signed for.

The runner starts a run at once or refuses the request for good; it never queues one, as
whoever asked may have moved on (:mod:`tremor.controller`).

The fault runs in Tremor's own Job, not in the platform's step, so that Job has to notice when
the step is gone. The requester changes ``spec.heartbeatAt`` every few seconds. The Job injects
only after it has seen it change, and stops and restores when it has not changed for
``spec.heartbeatSeconds``, or when the request is cancelled or deleted. Only a change
counts, never the time written in it, so the two clocks need not agree.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

#: How often a run reads its request.
CHECK_SECONDS = 5.0
#: Short, because the run waits for each read.
REQUEST_TIMEOUT = 2.0


class RequestEnded(Exception):
    """Nobody wants this run any more. The message says how that is known."""


class NobodyWaitingError(RequestEnded):
    """No heartbeat came before the run, so it never started."""


class RequestWatch:
    """Reads one request on time for its run, and raises when the run must stop."""

    def __init__(
        self,
        read: Callable[[], dict[str, Any] | None],
        *,
        uid: str,
        window_seconds: float,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        self._read = read
        self._uid = uid
        self._window = window_seconds
        self._clock = clock
        self._sleep = sleep
        #: The heartbeat last seen, once there is one to compare with.
        self._beat: tuple[object] | None = None
        self._beat_at = clock()
        self._due = clock()

    def await_heartbeat(self) -> None:
        """Wait until the requester shows that it is there. Raises :class:`RequestEnded`."""
        while not self._look():
            if self._silent():
                raise NobodyWaitingError(
                    f"spec.heartbeatAt did not change for {self._window:g}s, so nobody is "
                    "waiting for this run. The requester has to update it every few seconds"
                )
            self._sleep(1.0)

    def poll(self) -> None:
        """Read the request if a read is due. Cheap enough to call in any wait loop."""
        if self._clock() >= self._due:
            self.check()

    def check(self) -> None:
        """Read the request now. Raises :class:`RequestEnded` if the run must stop."""
        self._due = self._clock() + CHECK_SECONDS
        self._look()
        if self._silent():
            raise RequestEnded(
                f"no heartbeat for {self._window:g}s: whoever asked for this run has gone, or "
                "the request cannot be read"
            )

    def _silent(self) -> bool:
        return self._clock() - self._beat_at >= self._window

    def _look(self) -> bool:
        """Read the request. True if its heartbeat has changed since the last time."""
        try:
            request = self._read()
        except Exception:
            # Not known to be there. If that lasts, it is silence.
            return False
        if request is None or request["metadata"].get("uid") != self._uid:
            raise RequestEnded("the run request was deleted")
        spec = request.get("spec") or {}
        if spec.get("cancel"):
            raise RequestEnded("the run request was cancelled")
        beat = (spec.get("heartbeatAt"),)
        changed = self._beat is not None and beat != self._beat
        self._beat = beat
        if changed:
            self._beat_at = self._clock()
        return changed
