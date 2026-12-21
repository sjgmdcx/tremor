"""Hand a run's full report to somewhere that outlives the run Job's pod.

A run Job writes its report to an emptyDir, which goes with the pod. Sinks send
only a sanitised event, so without this the evidence is lost. Each configured
store gets the whole of ``report.json`` and ``report.md``, unredacted: the report
can hold probe URLs, error text and the context name, so a store must be private.

Stores come from ``reports`` in the tool config:

``volume``
    A PersistentVolumeClaim mounted into the Job. Old runs are removed after
    ``retentionDays``, if set, before each new run.
``bucket``
    An S3-compatible bucket; see :mod:`tremor.s3`. Retention is the bucket's own
    lifecycle rule, so the Job needs no permission to list or delete.

Both keep the layout ``tremor run`` writes locally, ``<experiment>/<run>/report.*``,
so ``tremor findings --report-dir`` reads a mounted volume or a synced bucket.

A new destination, such as the console, implements :class:`ReportStore` and is
added in :func:`build_stores`. Nothing else needs to know about it.

Stores are checked before the fault starts, so a run whose evidence has nowhere
to go never begins. A hand-off that fails after the run cannot change its verdict:
it is reported beside it.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from tremor.toolconfig import ToolConfig

log = logging.getLogger("tremor.handoff")

#: Where a run Job mounts the reports volume.
VOLUME_DIR = "/var/lib/tremor/reports"
#: In writing order. report.json is last, so a reader that finds it has the whole report.
REPORT_FILES = ("report.md", "report.json")
#: A volume with less than this free is treated as full.
MIN_FREE_BYTES = 16 * 1024 * 1024
#: The status field is for people; a store's error can be long.
MAX_ERROR_LENGTH = 300

#: A run directory as tremor.report names it, or this module's temporary copy of one.
_RUN_DIR = re.compile(r"^\.?(?P<stamp>\d{8}T\d{6}\.\d{6})Z(?:-\d+)?(?:\.tmp)?$")


class HandoffError(Exception):
    """A report store cannot be used. The message never holds a credential."""


@dataclass(frozen=True)
class RunReport:
    """One run's report files, named as in the local report directory."""

    experiment: str
    run: str
    files: dict[str, bytes]

    @classmethod
    def from_dir(cls, path: Path) -> RunReport:
        files = {name: (path / name).read_bytes() for name in REPORT_FILES}
        return cls(experiment=path.parent.name, run=path.name, files=files)

    def in_order(self) -> list[tuple[str, bytes]]:
        return [(name, self.files[name]) for name in REPORT_FILES if name in self.files]


class ReportStore(Protocol):
    @property
    def kind(self) -> str:
        """Short name for status and messages, such as ``volume``."""
        ...

    def check(self) -> None:
        """Raise :class:`HandoffError` unless a report could be stored now."""
        ...

    def put(self, report: RunReport) -> str:
        """Store the report and return where it is, or raise :class:`HandoffError`."""
        ...


@dataclass(frozen=True)
class Handoff:
    store: str
    delivered: bool
    location: str | None = None
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        body = {
            "store": self.store,
            "delivered": self.delivered,
            "location": self.location,
            "error": self.error,
        }
        return {k: v for k, v in body.items() if v is not None}


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class VolumeStore:
    """A mounted PersistentVolumeClaim."""

    kind = "volume"

    def __init__(
        self,
        root: Path | str = VOLUME_DIR,
        *,
        claim: str,
        retention_days: int | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.root = Path(root)
        self.claim = claim
        self.retention_days = retention_days
        self._clock = clock

    def check(self) -> None:
        if not self.root.is_dir():
            raise HandoffError(f"claim {self.claim} is not mounted at {self.root}")
        # Before the space check, so a full volume can free itself.
        self._prune()
        try:
            with tempfile.TemporaryFile(dir=self.root) as probe:
                probe.write(b"tremor")
        except OSError as exc:
            raise HandoffError(f"cannot write to claim {self.claim}: {exc.strerror}") from exc
        if _free_bytes(self.root) < MIN_FREE_BYTES:
            raise HandoffError(
                f"claim {self.claim} has under {MIN_FREE_BYTES // (1024 * 1024)} MiB free; "
                "enlarge it, or set reports.volume.retentionDays"
            )

    def put(self, report: RunReport) -> str:
        """Copy to a temporary directory, then rename, so no reader sees half a report."""
        base = self.root / report.experiment
        dest = base / report.run
        tmp = base / f".{report.run}.tmp"
        if dest.exists():
            raise HandoffError(f"claim {self.claim} already holds {report.experiment}/{report.run}")
        try:
            tmp.mkdir(parents=True)
            for name, body in report.in_order():
                (tmp / name).write_bytes(body)
            tmp.rename(dest)
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            raise HandoffError(f"cannot write to claim {self.claim}: {exc.strerror}") from exc
        return f"pvc/{self.claim}/{report.experiment}/{report.run}"

    def _prune(self) -> None:
        """Remove runs older than the retention. Never fatal: the space check decides."""
        if self.retention_days is None:
            return
        cutoff = self._clock() - timedelta(days=self.retention_days)
        try:
            experiments = [d for d in self.root.iterdir() if d.is_dir() and not d.is_symlink()]
            for run in (r for exp in experiments for r in exp.iterdir()):
                if self._expired(run, cutoff):
                    self._remove(run)
        except OSError as exc:
            log.warning("cannot apply retention to claim %s: %s", self.claim, exc)

    @staticmethod
    def _expired(run: Path, cutoff: datetime) -> bool:
        match = _RUN_DIR.fullmatch(run.name)
        if match is None or run.is_symlink() or not run.is_dir():
            return False
        try:
            started = datetime.strptime(match["stamp"], "%Y%m%dT%H%M%S.%f")
        except ValueError:
            return False
        return started.replace(tzinfo=timezone.utc) < cutoff

    @staticmethod
    def _remove(run: Path) -> None:
        """Remove one run directory, unless someone else has put a file in it."""
        names = {p.name for p in run.iterdir()}
        if not names <= set(REPORT_FILES):
            log.warning("keeping %s past its retention: it holds files Tremor did not write", run)
            return
        for name in names:
            (run / name).unlink(missing_ok=True)
        run.rmdir()
        log.info("removed %s, past its retention", run)


def build_stores(config: ToolConfig, *, volume_dir: Path | str = VOLUME_DIR) -> list[ReportStore]:
    """Every store the tool config names, in the order reports are handed to them."""
    from tremor.s3 import BucketStore

    stores: list[ReportStore] = []
    volume, bucket = config.reports.volume, config.reports.bucket
    if volume is not None:
        stores.append(
            VolumeStore(volume_dir, claim=volume.claim, retention_days=volume.retention_days)
        )
    if bucket is not None:
        stores.append(
            BucketStore(
                bucket.name, region=bucket.region, endpoint=bucket.endpoint, prefix=bucket.prefix
            )
        )
    return stores


def check_stores(stores: Sequence[ReportStore]) -> None:
    """Raise :class:`HandoffError` naming the first store that could not take a report."""
    for store in stores:
        try:
            store.check()
        except HandoffError as exc:
            raise HandoffError(f"{store.kind}: {exc}") from exc


def hand_off(stores: Sequence[ReportStore], report: RunReport) -> list[Handoff]:
    """Give the report to every store. Never raises: the run is over and has a verdict."""
    results: list[Handoff] = []
    for store in stores:
        try:
            results.append(Handoff(store.kind, True, location=store.put(report)))
        except Exception as exc:
            results.append(Handoff(store.kind, False, error=str(exc)[:MAX_ERROR_LENGTH]))
    return results
