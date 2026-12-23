"""Where the console reads reports from. Every source is read-only.

A run is named ``<experiment>/<run>``, as :mod:`tremor.handoff` lays reports out. Only
names of that shape are ever listed, so nothing else in a store can be reached.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, Protocol

from tremor.handoff import HandoffError
from tremor.s3 import BucketReader

RECORD = "report.json"
MARKDOWN = "report.md"
#: Larger than any report a run can write; a guard against a stray file.
MAX_REPORT_BYTES = 32 * 1024 * 1024

_EXPERIMENT = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
_RUN = r"\d{8}T\d{6}\.\d{6}Z(?:-\d+)?"
#: The only names a store is ever asked for.
RUN_ID = re.compile(rf"{_EXPERIMENT}/{_RUN}")
_RECORD_KEY = re.compile(rf"(?P<run>{RUN_ID.pattern})/{re.escape(RECORD)}")


class SourceError(Exception):
    """The store or one report cannot be read. The message never holds a credential."""


class ReportSource(Protocol):
    kind: str
    location: str

    def list(self) -> dict[str, str]:
        """Each run that has a record, mapped to a version that changes with the record."""
        ...

    def read(self, run: str, name: str) -> bytes:
        """One file of a run :meth:`list` returned."""
        ...


def _too_large(run: str, name: str) -> SourceError:
    return SourceError(f"{run}/{name} is larger than {MAX_REPORT_BYTES // (1024 * 1024)} MiB")


class DirectorySource:
    """A report directory: a mounted claim, or what ``tremor run`` writes locally.

    Links are not followed. Run Jobs can write to the volume, and one must not be able
    to make the console read its own files.
    """

    kind = "directory"

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.location = str(root)

    def list(self) -> dict[str, str]:
        if not self.root.is_dir():
            raise SourceError(f"report directory {self.root} does not exist")
        found: dict[str, str] = {}
        try:
            for experiment in self.root.iterdir():
                if experiment.is_symlink() or not experiment.is_dir():
                    continue
                if not re.fullmatch(_EXPERIMENT, experiment.name):
                    continue
                for run in experiment.iterdir():
                    version = self._version(run)
                    if version is not None:
                        found[f"{experiment.name}/{run.name}"] = version
        except OSError as exc:
            raise SourceError(f"cannot list {self.root}: {exc.strerror}") from exc
        return found

    @staticmethod
    def _version(run: Path) -> str | None:
        if not re.fullmatch(_RUN, run.name) or run.is_symlink():
            return None
        try:
            info = (run / RECORD).lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None  # not finished, or removed by the retention
        if not stat.S_ISREG(info.st_mode):
            return None
        return f"{info.st_ino}-{info.st_mtime_ns}-{info.st_size}"

    def read(self, run: str, name: str) -> bytes:
        path = self.root / run / name
        try:
            handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(handle, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise SourceError(f"{run}/{name} is not a file")
                if info.st_size > MAX_REPORT_BYTES:
                    raise _too_large(run, name)
                return file.read(MAX_REPORT_BYTES)
        except OSError as exc:
            raise SourceError(f"cannot read {run}/{name}: {exc.strerror}") from exc


class BucketSource:
    """The prefix of an S3-compatible bucket that run Jobs write to."""

    kind = "bucket"

    def __init__(self, name: str, **settings: Any) -> None:
        self._reader = BucketReader(name, **settings)
        self.location = f"s3://{name}/{self._reader.prefix}"

    def list(self) -> dict[str, str]:
        try:
            keys = self._reader.list()
        except HandoffError as exc:
            raise SourceError(str(exc)) from exc
        matches = ((_RECORD_KEY.fullmatch(key), etag) for key, etag in keys.items())
        return {match["run"]: etag for match, etag in matches if match}

    def read(self, run: str, name: str) -> bytes:
        try:
            body = self._reader.get(f"{run}/{name}", limit=MAX_REPORT_BYTES + 1)
        except HandoffError as exc:
            raise SourceError(str(exc)) from exc
        if len(body) > MAX_REPORT_BYTES:
            raise _too_large(run, name)
        return body
