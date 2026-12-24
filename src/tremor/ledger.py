"""The fault ledger: a durable record of every fault in progress, kept in the cluster.

Restore on abort, Ctrl-C and SIGTERM happens in the Tremor process. If that process
is killed outright (SIGKILL, an OOM kill, a lost node or a deleted pod), nothing in
the process can undo the fault. The ledger closes that gap.

Before a real injection the runner writes an entry naming the run, the experiment,
the fault and when the fault should be over. Before each change, the engine adds an
:class:`~tremor.engines.base.UndoAction` to the entry carrying everything needed to
undo that change without the experiment file. While the entry is open the runner
renews a heartbeat. After a successful restore the entry is deleted. If restore
fails, the entry stays open.

:func:`recover` (``tremor recover``) finds entries whose heartbeat has gone stale,
or whose fault should long since have ended, and runs their undo steps in reverse.
Every undo step is idempotent, so running recover twice, or after the runner did
in fact restore, changes nothing.

Where it lives: one ConfigMap per open fault, in one namespace of the target
cluster. Not the runner pod's disk, which goes with the pod, and not a node's disk,
which goes with the node. ConfigMaps exist on every cluster without installing a
CRD, any later runner or a person with ``kubectl`` can read them, and the RBAC is
one namespaced rule. Writes use the object's ``resourceVersion``, so two recovers
never act on the same entry at once.
"""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from tremor.engines.base import UndoAction
from tremor.schema import Experiment, NodeDrainFault

LEDGER_SCHEMA_VERSION = 1
NAME_PREFIX = "tremor-fault-"
DATA_KEY = "entry.json"
HEARTBEAT_ANNOTATION = "tremor.dev/heartbeat"
LABEL_MANAGED_BY = "app.kubernetes.io/managed-by"
LABEL_LEDGER = "tremor.dev/ledger"
LABEL_STATE = "tremor.dev/state"
LEDGER_NAMESPACE_ENV = "TREMOR_LEDGER_NAMESPACE"
DEFAULT_NAMESPACE = "default"

#: Seconds between heartbeats while a fault is open.
DEFAULT_HEARTBEAT_SECONDS = 10.0
#: A heartbeat older than this means the runner is gone.
DEFAULT_STALE_SECONDS = 90
#: Added to the fault window and restore timeout to get the entry's expiry.
EXPIRY_MARGIN_SECONDS = 120


class LedgerError(Exception):
    """The ledger could not be read or written."""


class LedgerConflictError(LedgerError):
    """The entry changed since it was read, so another process is acting on it."""


class EntryState(str, Enum):
    OPEN = "open"
    RECOVERING = "recovering"
    RECOVERED = "recovered"


UndoResult = Literal["undone", "already-undone", "left-alone", "failed"]
#: Results that leave nothing further to do.
RESOLVED: frozenset[str] = frozenset({"undone", "already-undone", "left-alone"})


class ActionOutcome(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    kind: str
    label: str
    result: UndoResult
    detail: str
    manual: str


class LedgerEntry(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    schema_version: int = LEDGER_SCHEMA_VERSION
    run_id: str
    experiment: str
    engine: str
    fault_type: str
    context: str | None = None
    #: Where the run was: host name and process id, or pod name.
    holder: str
    opened_at: datetime
    expires_at: datetime
    state: EntryState = EntryState.OPEN
    actions: list[UndoAction] = Field(default_factory=list)
    restore_detail: str | None = None
    recovered_at: datetime | None = None
    recovered_by: str | None = None
    outcomes: list[ActionOutcome] = Field(default_factory=list)


@dataclass(frozen=True)
class StoredEntry:
    entry: LedgerEntry
    heartbeat_at: datetime
    version: str


class LedgerStore(Protocol):
    #: Where entries live, for messages.
    location: str

    def create(self, entry: LedgerEntry) -> None: ...

    def replace(self, entry: LedgerEntry, version: str | None, heartbeat_at: datetime) -> None:
        """Write the entry. With ``version``, raise :class:`LedgerConflictError` if it moved."""
        ...

    def heartbeat(self, run_id: str, at: datetime) -> None: ...

    def delete(self, run_id: str) -> None:
        """Delete the entry. A missing entry is not an error."""
        ...

    def list(self) -> list[StoredEntry]: ...


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def entry_name(run_id: str) -> str:
    return f"{NAME_PREFIX}{run_id}"


def default_holder() -> str:
    pod = os.environ.get("HOSTNAME") if os.environ.get("KUBERNETES_SERVICE_HOST") else None
    return f"pod/{pod}" if pod else f"{socket.gethostname()}/{os.getpid()}"


def ledger_deadline_seconds(experiment: Experiment) -> int:
    """Seconds after injection by which a healthy run has restored and closed its entry."""
    seconds = (
        experiment.duration_seconds + experiment.restore.timeout_seconds + EXPIRY_MARGIN_SECONDS
    )
    if isinstance(experiment.fault, NodeDrainFault):
        seconds += experiment.fault.eviction_timeout_seconds
    return seconds


# --- runner side -------------------------------------------------------------------


class OpenFault:
    """The ledger entry of one run's fault, from just before injection until restore."""

    def __init__(
        self,
        store: LedgerStore,
        entry: LedgerEntry,
        *,
        clock: Callable[[], datetime],
        heartbeat_seconds: float,
    ) -> None:
        self._store = store
        self._entry = entry
        self._clock = clock
        self._interval = heartbeat_seconds
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.heartbeat_failures = 0

    @property
    def entry_name(self) -> str:
        return entry_name(self._entry.run_id)

    @property
    def location(self) -> str:
        return self._store.location

    def record(self, action: UndoAction) -> None:
        """Add an undo step durably. Raises :class:`LedgerError` if it was not written."""
        with self._lock:
            updated = self._entry.model_copy(update={"actions": [*self._entry.actions, action]})
            self._store.replace(updated, None, self._clock())
            self._entry = updated

    def beat(self) -> None:
        with self._lock:
            try:
                self._store.heartbeat(self._entry.run_id, self._clock())
            except Exception:
                # A missed beat is not fatal: the entry only looks stale after several.
                self.heartbeat_failures += 1

    def start_heartbeat(self) -> None:
        if self._interval <= 0 or self._thread is not None:
            return

        def loop() -> None:
            while not self._stop.wait(self._interval):
                self.beat()

        self._thread = threading.Thread(target=loop, name="tremor-ledger-heartbeat", daemon=True)
        self._thread.start()

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def close(self) -> None:
        """The fault is undone: remove the entry."""
        self.stop_heartbeat()
        with self._lock:
            self._store.delete(self._entry.run_id)

    def leave_open(self, detail: str) -> None:
        """Restore did not finish: keep the entry open for ``tremor recover``."""
        self.stop_heartbeat()
        with self._lock:
            updated = self._entry.model_copy(update={"restore_detail": detail})
            self._store.replace(updated, None, self._clock())
            self._entry = updated


class Ledger:
    def __init__(
        self,
        store: LedgerStore,
        *,
        holder: str | None = None,
        clock: Callable[[], datetime] = _utcnow,
        heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
    ) -> None:
        self.store = store
        self._holder = holder or default_holder()
        self._clock = clock
        self._heartbeat = heartbeat_seconds

    def open(
        self, *, run_id: str, experiment: Experiment, engine: str, context: str | None
    ) -> OpenFault:
        now = self._clock()
        entry = LedgerEntry(
            run_id=run_id,
            experiment=experiment.metadata.name,
            engine=engine,
            fault_type=experiment.fault.type,
            context=context,
            holder=self._holder,
            opened_at=now,
            expires_at=now + timedelta(seconds=ledger_deadline_seconds(experiment)),
        )
        self.store.create(entry)
        return OpenFault(self.store, entry, clock=self._clock, heartbeat_seconds=self._heartbeat)


# --- recovery ----------------------------------------------------------------------

#: Carries out one kind of undo step. Returns a result and a detail, or raises.
Undoer = Callable[[UndoAction], "tuple[str, str]"]

Decision = Literal["recovered", "incomplete", "would-recover", "skipped-live", "skipped-conflict"]


@dataclass(frozen=True)
class RecoveryReport:
    run_id: str
    experiment: str
    fault_type: str
    holder: str
    decision: Decision
    outcomes: list[ActionOutcome]
    detail: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "runId": self.run_id,
            "experiment": self.experiment,
            "faultType": self.fault_type,
            "holder": self.holder,
            "decision": self.decision,
            "detail": self.detail,
            "outcomes": [o.model_dump(by_alias=True) for o in self.outcomes],
        }


def is_orphaned(stored: StoredEntry, *, now: datetime, stale_seconds: float) -> bool:
    """True if nobody is looking after this fault any more."""
    if stored.entry.state is EntryState.RECOVERED:
        return False
    stale = (now - stored.heartbeat_at).total_seconds() > stale_seconds
    return stale or now > stored.entry.expires_at


def _undo_one(action: UndoAction, undoers: Mapping[str, Undoer]) -> ActionOutcome:
    result: str
    try:
        undoer = undoers[action.kind]
    except KeyError as exc:
        why = f": {exc.__cause__}" if exc.__cause__ is not None else ""
        result, detail = "failed", f"no way to undo {action.kind!r} from here{why}"
    else:
        try:
            result, detail = undoer(action)
        except Exception as exc:
            result, detail = "failed", f"{type(exc).__name__}: {exc}"
    if result not in RESOLVED and result != "failed":
        result, detail = "failed", f"undo returned unknown result {result!r}: {detail}"
    return ActionOutcome(
        kind=action.kind,
        label=action.label,
        result=result,
        detail=detail,
        manual=action.manual,
    )


def recover(
    store: LedgerStore,
    undoers: Mapping[str, Undoer],
    *,
    by: str,
    now: datetime | None = None,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    run_id: str | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> list[RecoveryReport]:
    """Undo every orphaned fault, or only ``run_id``. Returns what was done to each.

    ``force`` treats a named entry as orphaned even if its heartbeat is fresh. It needs
    ``run_id`` so a live run is never undone by accident.
    """
    if force and run_id is None:
        raise ValueError("force needs a run id")
    now = now or _utcnow()
    reports: list[RecoveryReport] = []
    for stored in store.list():
        entry = stored.entry
        if run_id is not None and entry.run_id != run_id:
            continue
        if entry.state is EntryState.RECOVERED:
            continue

        def report(decision: Decision, outcomes: list[ActionOutcome], detail: str = "") -> None:
            reports.append(
                RecoveryReport(
                    run_id=entry.run_id,  # noqa: B023
                    experiment=entry.experiment,  # noqa: B023
                    fault_type=entry.fault_type,  # noqa: B023
                    holder=entry.holder,  # noqa: B023
                    decision=decision,
                    outcomes=outcomes,
                    detail=detail,
                )
            )

        if not (force or is_orphaned(stored, now=now, stale_seconds=stale_seconds)):
            report(
                "skipped-live",
                [],
                f"heartbeat {stored.heartbeat_at.isoformat()} is fresh; the run is still going",
            )
            continue
        if dry_run:
            planned = [
                ActionOutcome(
                    kind=a.kind,
                    label=a.label,
                    result="left-alone",
                    detail="dry run",
                    manual=a.manual,
                )
                for a in reversed(entry.actions)
            ]
            report("would-recover", planned)
            continue
        claimed = entry.model_copy(update={"state": EntryState.RECOVERING})
        try:
            store.replace(claimed, stored.version, now)
        except LedgerConflictError:
            report("skipped-conflict", [], "the entry changed while recovering; try again")
            continue
        outcomes = [_undo_one(a, undoers) for a in reversed(entry.actions)]
        done = all(o.result in RESOLVED for o in outcomes)
        final = claimed.model_copy(
            update={
                "state": EntryState.RECOVERED if done else EntryState.OPEN,
                "outcomes": outcomes,
                "recovered_at": now if done else None,
                "recovered_by": by if done else None,
            }
        )
        try:
            store.replace(final, None, now)
        except LedgerError as exc:
            report(
                "recovered" if done else "incomplete",
                outcomes,
                f"undo ran, but the entry could not be updated: {exc}",
            )
            continue
        report("recovered" if done else "incomplete", outcomes)
    return reports


def orphans(
    store: LedgerStore, *, now: datetime | None = None, stale_seconds: float = DEFAULT_STALE_SECONDS
) -> list[StoredEntry]:
    now = now or _utcnow()
    return [s for s in store.list() if is_orphaned(s, now=now, stale_seconds=stale_seconds)]


def prune(store: LedgerStore) -> list[str]:
    """Delete recovered entries. Returns their run ids."""
    gone: list[str] = []
    for stored in store.list():
        if stored.entry.state is EntryState.RECOVERED:
            store.delete(stored.entry.run_id)
            gone.append(stored.entry.run_id)
    return gone


# --- ConfigMap store -----------------------------------------------------------------


def _status(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


class ConfigMapStore:
    """Ledger entries as ConfigMaps named ``tremor-fault-<run id>`` in one namespace."""

    def __init__(self, core_v1: Any, namespace: str, *, request_timeout: float = 10.0) -> None:
        self._api = core_v1
        self.namespace = namespace
        self._timeout = request_timeout
        self.location = f"ConfigMaps in namespace {namespace}"

    def _labels(self, entry: LedgerEntry) -> dict[str, str]:
        return {
            LABEL_MANAGED_BY: "tremor",
            LABEL_LEDGER: "fault",
            LABEL_STATE: entry.state.value,
        }

    @staticmethod
    def _data(entry: LedgerEntry) -> dict[str, str]:
        return {DATA_KEY: entry.model_dump_json(by_alias=True)}

    def create(self, entry: LedgerEntry) -> None:
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": entry_name(entry.run_id),
                "namespace": self.namespace,
                "labels": self._labels(entry),
                "annotations": {HEARTBEAT_ANNOTATION: entry.opened_at.isoformat()},
            },
            "data": self._data(entry),
        }
        try:
            self._api.create_namespaced_config_map(
                self.namespace, body, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise LedgerError(
                f"could not create {entry_name(entry.run_id)} in {self.namespace}: {exc}"
            ) from exc

    def _patch(self, run_id: str, body: dict[str, Any]) -> None:
        name = entry_name(run_id)
        try:
            self._api.patch_namespaced_config_map(
                name, self.namespace, body, _request_timeout=self._timeout
            )
        except Exception as exc:
            if _status(exc) == 409:
                raise LedgerConflictError(f"{name} changed since it was read") from exc
            raise LedgerError(f"could not update {name} in {self.namespace}: {exc}") from exc

    def replace(self, entry: LedgerEntry, version: str | None, heartbeat_at: datetime) -> None:
        metadata: dict[str, Any] = {
            "labels": self._labels(entry),
            "annotations": {HEARTBEAT_ANNOTATION: heartbeat_at.isoformat()},
        }
        if version is not None:
            metadata["resourceVersion"] = version
        self._patch(entry.run_id, {"metadata": metadata, "data": self._data(entry)})

    def heartbeat(self, run_id: str, at: datetime) -> None:
        self._patch(run_id, {"metadata": {"annotations": {HEARTBEAT_ANNOTATION: at.isoformat()}}})

    def delete(self, run_id: str) -> None:
        name = entry_name(run_id)
        try:
            self._api.delete_namespaced_config_map(
                name, self.namespace, _request_timeout=self._timeout
            )
        except Exception as exc:
            if _status(exc) == 404:
                return
            raise LedgerError(f"could not delete {name} in {self.namespace}: {exc}") from exc

    def list(self) -> list[StoredEntry]:
        selector = f"{LABEL_MANAGED_BY}=tremor,{LABEL_LEDGER}=fault"
        try:
            resp = self._api.list_namespaced_config_map(
                self.namespace, label_selector=selector, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise LedgerError(
                f"could not list the fault ledger in {self.namespace}: {exc}"
            ) from exc
        found: list[StoredEntry] = []
        for item in resp.items:
            name = item.metadata.name
            try:
                entry = LedgerEntry.model_validate(json.loads((item.data or {})[DATA_KEY]))
                beat = (item.metadata.annotations or {}).get(HEARTBEAT_ANNOTATION)
                heartbeat_at = datetime.fromisoformat(beat) if beat else entry.opened_at
            except (KeyError, ValueError, ValidationError) as exc:
                raise LedgerError(
                    f"ledger entry {self.namespace}/{name} is unreadable ({exc}); inspect it "
                    "with kubectl and undo its fault by hand before deleting it"
                ) from exc
            found.append(
                StoredEntry(
                    entry=entry, heartbeat_at=heartbeat_at, version=item.metadata.resource_version
                )
            )
        return sorted(found, key=lambda s: s.entry.opened_at)
