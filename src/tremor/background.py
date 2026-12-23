"""Work a run must not wait for, such as telling another system what it is doing.

A run's timing is its safety: an abort check must not sit behind a slow API server or a
dead collector. Tasks run in order on one daemon thread, and the run gives them a
bounded time to finish at the end.
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable


class Background:
    def __init__(self, name: str) -> None:
        self._tasks: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while (task := self._tasks.get()) is not None:
            task()

    def submit(self, task: Callable[[], None]) -> None:
        """Queue a task. It handles its own errors: one that raises ends the thread."""
        self._tasks.put(task)

    def close(self, timeout: float) -> bool:
        """Finish what is queued, for up to ``timeout`` seconds. False if some was left."""
        self._tasks.put(None)
        self._thread.join(timeout)
        return not self._thread.is_alive()
