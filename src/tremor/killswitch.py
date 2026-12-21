"""The kill switch: one flag that stops every Tremor run in a cluster.

The switch is on while a ConfigMap named ``tremor-halt`` exists in the namespace
that holds the fault ledger, whatever the ConfigMap contains. So it can be turned
on without Tremor, and no value has to be typed correctly in an emergency::

    kubectl -n tremor-system create configmap tremor-halt

``tremor halt`` does the same and records who and why. A run reads the switch just
before it injects, then every ``intervalSeconds`` and at least every
:data:`MAX_CHECK_SECONDS`, until its fault window ends. If the switch is on, the run
halts its fault, restores and reports ``aborted``.

It fails closed: a run that cannot read the switch does not inject, and one that can
no longer read it, after a short retry, stops. The runner starts no Jobs while the
switch is on or unreadable.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

KILL_SWITCH_NAME = "tremor-halt"
#: The switch is read at least this often, however long the probe interval is.
MAX_CHECK_SECONDS = 10.0
#: How often a failed read is tried before the switch counts as unreadable.
READ_ATTEMPTS = 3
RETRY_SECONDS = 1.0
#: Short, because a run waits for each read.
REQUEST_TIMEOUT = 2.0


class KillSwitchError(Exception):
    """The kill switch could not be read or changed."""


class KillSwitchEngaged(Exception):
    """The run must stop: the switch is on, or cannot be read. The message says which."""


@dataclass(frozen=True)
class HaltFlag:
    """Who turned the switch on and why, where that was recorded."""

    reason: str | None = None
    by: str | None = None
    at: datetime | None = None

    def describe(self) -> str:
        who = [f"by {self.by}"] if self.by else []
        when = [self.at.isoformat()] if self.at else []
        note = ", ".join(who + when)
        return (self.reason or "no reason given") + (f" ({note})" if note else "")


class KillSwitch(Protocol):
    """What a run needs: a flag it can read."""

    @property
    def location(self) -> str: ...

    def read(self) -> HaltFlag | None:
        """The flag if the switch is on, else None. Raises KillSwitchError if unknown."""
        ...


def _status(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


def _parse_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


class ConfigMapSwitch:
    """The switch as a ConfigMap in one namespace."""

    def __init__(self, core_v1: Any, namespace: str) -> None:
        self._api = core_v1
        self.namespace = namespace
        self.location = f"ConfigMap {namespace}/{KILL_SWITCH_NAME}"

    def read(self) -> HaltFlag | None:
        try:
            obj = self._api.read_namespaced_config_map(
                KILL_SWITCH_NAME, self.namespace, _request_timeout=REQUEST_TIMEOUT
            )
        except Exception as exc:
            if _status(exc) == 404:
                return None
            raise KillSwitchError(f"cannot read {self.location}: {exc}") from exc
        data = obj.data or {}
        return HaltFlag(
            reason=data.get("reason") or None,
            by=data.get("by") or None,
            at=_parse_time(data.get("at")),
        )

    def engage(self, flag: HaltFlag) -> HaltFlag | None:
        """Turn the switch on. If it was on already, leave it and return its flag."""
        data = {
            "reason": flag.reason,
            "by": flag.by,
            "at": flag.at.isoformat() if flag.at else None,
        }
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": KILL_SWITCH_NAME,
                "namespace": self.namespace,
                "labels": {"app.kubernetes.io/managed-by": "tremor"},
            },
            "data": {k: v for k, v in data.items() if v},
        }
        try:
            self._api.create_namespaced_config_map(self.namespace, body)
        except Exception as exc:
            if _status(exc) == 409:
                return self.read() or HaltFlag()
            raise KillSwitchError(f"cannot create {self.location}: {exc}") from exc
        return None

    def clear(self) -> bool:
        """Turn the switch off. False if it was off already."""
        try:
            self._api.delete_namespaced_config_map(KILL_SWITCH_NAME, self.namespace)
        except Exception as exc:
            if _status(exc) == 404:
                return False
            raise KillSwitchError(f"cannot delete {self.location}: {exc}") from exc
        return True


class HaltWatch:
    """Reads the switch on time for one run, and raises when the run must stop."""

    def __init__(
        self,
        switch: KillSwitch,
        *,
        interval_seconds: float,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ) -> None:
        self._switch = switch
        self._period = min(interval_seconds, MAX_CHECK_SECONDS)
        self._sleep = sleep
        self._clock = clock
        self._due = clock()

    def poll(self) -> None:
        """Read the switch if a read is due. Cheap enough to call in any wait loop."""
        if self._clock() >= self._due:
            self.check()

    def check(self) -> None:
        """Read the switch now. Raises :class:`KillSwitchEngaged` if the run must stop."""
        self._due = self._clock() + self._period
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                flag = self._switch.read()
            except KillSwitchError as exc:
                if attempt == READ_ATTEMPTS:
                    raise KillSwitchEngaged(
                        f"stopped because the kill switch cannot be read: {exc}"
                    ) from exc
                self._sleep(RETRY_SECONDS)
                continue
            if flag is not None:
                raise KillSwitchEngaged(
                    f"kill switch is on ({self._switch.location}): {flag.describe()}"
                )
            return
