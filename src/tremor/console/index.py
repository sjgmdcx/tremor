"""What the console knows about every run: a summary each, and findings from them all.

A record is read once, then again only if the store says it changed. Whole records are
not kept: a page that shows one reads it when asked.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from tremor.console.describe import RecordError as RecordError
from tremor.console.describe import deliveries, effect, limit, schedule, selector
from tremor.console.sources import RECORD, ReportSource, SourceError
from tremor.console.story import headline
from tremor.findings import RUN_RECORD_SCHEMA_VERSION, derive_findings
from tremor.runner import RunStatus
from tremor.symptoms import Symptom

log = logging.getLogger("tremor.console")

REFRESH_SECONDS = 10.0
MAX_RUNS = 1000
READERS = 8


class UnknownRunError(SourceError):
    """No run of that name is in the index."""


@dataclass(frozen=True)
class Snapshot:
    #: Newest first.
    runs: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    #: Records that could not be shown, each with an ``id`` and a ``reason``.
    skipped: list[dict[str, str]] = field(default_factory=list)
    #: How many older runs the store holds beyond the newest that are indexed.
    not_shown: int = 0
    #: Why the last refresh failed. The runs are then those of the last good one.
    error: str | None = None


def parse_record(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise RecordError("not valid JSON") from exc
    if not isinstance(data, dict):
        raise RecordError("not a run record")
    version = data.get("schemaVersion")
    if version != RUN_RECORD_SCHEMA_VERSION:
        raise RecordError(f"schemaVersion {version} is not one this console knows")
    return data


def outcome(record: dict[str, Any]) -> str:
    """The verdict as a person reads it: an abort that was expected is not a failure."""
    if record["status"] == RunStatus.IN_PROGRESS.value:
        return "in-progress"
    if record["status"] == RunStatus.REFUSED.value:
        return "refused"
    if record["dryRun"]:
        return "dry-run"
    if (
        record.get("expect") == "aborted"
        and record["status"] == RunStatus.ABORTED.value
        and Symptom.ABORT_TRIPPED.value in record.get("symptoms", [])
        and (record.get("restore") or {}).get("ok")
    ):
        return "expected"
    return str(record["verdict"])


def _ready(seen: dict[str, Any] | None) -> int | None:
    return len(seen["ready"]) if seen else None


def _headline(record: dict[str, Any], result: str) -> str | None:
    try:
        return headline(record, result)
    except (KeyError, TypeError, AttributeError, ValueError):
        # Its checks are not in a known form. The rest of the row still is.
        return None


def summarise(run: str, record: dict[str, Any]) -> dict[str, Any]:
    """The fields the run list shows. Raises :class:`RecordError` if one is missing."""
    try:
        experiment = record["experiment"]
        restore = record.get("restore") or {}
        radius = experiment["blastRadius"]
        return {
            "id": run,
            "experiment": str(experiment["metadata"]["name"]),
            "startedAt": str(record["startedAt"]),
            "finishedAt": str(record["finishedAt"]),
            "outcome": outcome(record),
            "verdict": str(record["verdict"]),
            "status": str(record["status"]),
            "dryRun": bool(record["dryRun"]),
            "context": record.get("context"),
            "engine": str(record["engine"]),
            "faultType": str(experiment["fault"]["type"]),
            "namespace": str(experiment["blastRadius"]["namespace"]),
            "targets": len((record.get("injection") or {}).get("targets", [])),
            "restoreOk": restore.get("ok"),
            "restoreSeconds": restore.get("waitedSeconds"),
            "symptoms": [str(s) for s in record.get("symptoms", [])],
            "startedBy": record.get("startedBy"),
            "approvedBy": record.get("approvedBy"),
            "headline": _headline(record, outcome(record)),
            "hypothesis": str(experiment["hypothesis"]),
            "selector": selector(experiment),
            "maxPods": radius.get("maxPods", 1),
            "percent": radius.get("percent"),
            "limit": limit(experiment),
            "effect": effect(experiment),
            "schedule": schedule(experiment),
            "expect": record.get("expect"),
            "abortCause": record.get("abortCause"),
            "clusterUid": record.get("clusterUid"),
            "fileHash": record.get("fileHash"),
            "enforced": record.get("blastRadiusEnforced") is not False,
            "readyBefore": _ready(record.get("before")),
            "restoreLimit": (experiment.get("restore") or {}).get("timeoutSeconds"),
            "failedProbes": sorted(
                {str(c["name"]) for c in record.get("probeResults", []) if not c["ok"]}
            ),
            "deliveries": deliveries(record),
        }
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise RecordError("fields every run record has are missing") from exc


def _for_findings(summary: dict[str, Any]) -> dict[str, Any]:
    """The run as :func:`derive_findings` reads it. An abort that was expected is no weakness."""
    expected = summary["outcome"] == "expected"
    symptoms = summary["symptoms"]
    return {
        "experiment": {"metadata": {"name": summary["experiment"]}},
        "context": summary["context"],
        "startedAt": summary["startedAt"],
        "dryRun": summary["dryRun"],
        "verdict": "held" if expected else summary["verdict"],
        "symptoms": [s for s in symptoms if not expected or s != Symptom.ABORT_TRIPPED.value],
        "_path": summary["id"],
    }


def _with_clusters(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each run with the ``cluster`` it is grouped under.

    Every cluster's runner calls its context ``in-cluster``, so the UID tells them apart.
    Records from before Tremor kept the UID join the only cluster known by that context
    name. With two to choose from they stay apart, because nothing says which it was.
    """
    known: dict[str | None, set[str]] = {}
    for run in runs:
        if run["clusterUid"]:
            known.setdefault(run["context"], set()).add(run["clusterUid"])

    def cluster(run: dict[str, Any]) -> str | None:
        if run["clusterUid"]:
            return str(run["clusterUid"])
        only = known.get(run["context"], set())
        return next(iter(only)) if len(only) == 1 else None

    return [{**run, "cluster": cluster(run)} for run in runs]


def _findings(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The findings of each cluster by itself, so two clusters never make one pattern."""
    found = []
    for cluster in dict.fromkeys(run["cluster"] for run in runs):
        mine = (_for_findings(run) for run in runs if run["cluster"] == cluster)
        found += [
            {**f.model_dump(mode="json", by_alias=True), "cluster": cluster}
            for f in derive_findings(mine)
        ]
    return sorted(found, key=lambda f: (f["experiment"], f["context"] or "", f["kind"]))


def _newest_first(run: str) -> tuple[str, str]:
    experiment, name = run.split("/")
    return name, experiment


class RunIndex:
    """The newest runs in a store, refreshed when asked and at most every few seconds."""

    def __init__(
        self,
        source: ReportSource,
        *,
        refresh_seconds: float = REFRESH_SECONDS,
        max_runs: int = MAX_RUNS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.source = source
        self._refresh_seconds = refresh_seconds
        self._max_runs = max_runs
        self._clock = clock
        self._lock = threading.Lock()
        self._next = float("-inf")
        self._listed: frozenset[str] = frozenset()
        #: Run to its version, and its summary or why it has none.
        self._entries: dict[str, tuple[str, dict[str, Any] | str]] = {}
        self._snapshot = Snapshot()
        #: True once the store has been read.
        self.loaded = False

    def snapshot(self) -> Snapshot:
        with self._lock:
            if self._clock() >= self._next:
                self._refresh()
                self._next = self._clock() + self._refresh_seconds
            return self._snapshot

    def summary(self, run: str) -> dict[str, Any]:
        for candidate in self.snapshot().runs:
            if candidate["id"] == run:
                return candidate
        raise UnknownRunError(f"no run {run!r}")

    def read(self, run: str, name: str) -> bytes:
        """One file of an indexed run, whether or not its record can be shown."""
        self.snapshot()
        if run not in self._listed:
            raise UnknownRunError(f"no run {run!r}")
        return self.source.read(run, name)

    def _refresh(self) -> None:
        try:
            versions = self.source.list()
            newest = sorted(versions, key=_newest_first, reverse=True)[: self._max_runs]
            stale = [r for r in newest if self._entries.get(r, ("", ""))[0] != versions[r]]
            with ThreadPoolExecutor(max_workers=READERS) as pool:
                loaded = dict(zip(stale, pool.map(self._load, stale), strict=True))
        except SourceError as exc:
            log.warning("cannot read %s: %s", self.source.location, exc)
            old = self._snapshot
            self._snapshot = Snapshot(
                old.runs, old.findings, old.skipped, old.not_shown, error=str(exc)
            )
            return
        self._entries = {
            r: (versions[r], loaded[r]) if r in loaded else self._entries[r] for r in newest
        }
        self._listed = frozenset(newest)
        self.loaded = True
        runs = _with_clusters(
            [entry for _, entry in self._entries.values() if not isinstance(entry, str)]
        )
        self._snapshot = Snapshot(
            runs=runs,
            findings=_findings(runs),
            skipped=[
                {"id": run, "reason": entry}
                for run, (_, entry) in self._entries.items()
                if isinstance(entry, str)
            ],
            not_shown=len(versions) - len(newest),
        )

    def _load(self, run: str) -> dict[str, Any] | str:
        try:
            return summarise(run, parse_record(self.source.read(run, RECORD)))
        except (RecordError, SourceError) as exc:
            return str(exc)
