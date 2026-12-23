"""Change windows: when the tool config lets a run start.

.. code-block:: yaml

    changeWindows:
      timeZone: Europe/Dublin            # default UTC
      allowed:                           # none means any time
        - {name: office-hours, days: [mon, tue, wed, thu], start: "10:00", end: "16:00"}
      freezes:                           # whole days, both included; beat allowed windows
        - {name: year-end, from: 2026-12-18, to: 2027-01-04, reason: peak trading}

A run may start only if its fault window and its restore timeout both fit before
the window closes or a freeze begins. So a run never has to be cut short because
of the clock, and one that has started is left to finish. Dry runs, which change
nothing, and ``tremor observe``, ``fis`` and ``chaos-studio`` are not limited. An in-cluster run
that only watches is: refusing it tells the tool that polls its verdict not to go ahead.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

from tremor.localtime import Day, ZoneName, show, utc_of
from tremor.schema import Experiment, is_external_fault

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAYS: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

#: How far ahead a refusal looks for the next time the run could start.
SEARCH_DAYS = 400

_CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)|24:00")


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )


@dataclass(frozen=True)
class Refusal:
    """Why a run may not start now, and when it next could."""

    message: str
    next_opening: datetime | None

    def to_status(self) -> dict[str, Any]:
        """The ``refusal`` field of a run Job's outcome and an approval's status."""
        body: dict[str, Any] = {"by": "change-window"}
        if self.next_opening is not None:
            body["nextOpening"] = self.next_opening.strftime("%Y-%m-%dT%H:%M:%SZ")
        return body


def _minutes(clock: str) -> int:
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


class AllowedWindow(_Model):
    name: str = Field(min_length=1, max_length=100)
    #: The days the window opens on. One that runs past midnight closes the day after.
    days: list[Weekday] = Field(default_factory=lambda: list(WEEKDAYS), min_length=1)
    start: str
    end: str

    @field_validator("start", "end", mode="before")
    @classmethod
    def _clock(cls, value: object) -> object:
        if not isinstance(value, str):
            raise ValueError('quote the time, as in "10:00"; YAML reads it as a number otherwise')
        if not _CLOCK.fullmatch(value):
            raise ValueError(f"{value!r} is not a time; write it as HH:MM, from 00:00 to 24:00")
        return value

    @model_validator(mode="after")
    def _order(self) -> AllowedWindow:
        if self.start == "24:00":
            raise ValueError("start cannot be 24:00; use 00:00 on the next day")
        if self.start == self.end:
            raise ValueError("start and end are the same; use 00:00 to 24:00 for a whole day")
        return self

    def on(self, day: date, zone: ZoneInfo) -> tuple[datetime, datetime] | None:
        """The window that opens on ``day``, in UTC."""
        if WEEKDAYS[day.weekday()] not in self.days:
            return None
        start, end = _minutes(self.start), _minutes(self.end)
        if end < start:
            end += 1440
        return utc_of(day, start, zone), utc_of(day, end, zone)


class Freeze(_Model):
    """Whole days on which nothing may run, first and last included."""

    name: str = Field(min_length=1, max_length=100)
    first: Day = Field(alias="from")
    last: Day = Field(alias="to")
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _order(self) -> Freeze:
        if self.last < self.first:
            raise ValueError(f"to ({self.last}) is before from ({self.first})")
        return self

    def span(self, zone: ZoneInfo) -> tuple[datetime, datetime]:
        return utc_of(self.first, 0, zone), utc_of(self.last, 1440, zone)

    def describe(self) -> str:
        note = f": {self.reason}" if self.reason else ""
        return f"freeze {self.name!r} ({self.first} to {self.last}){note}"


class ChangeWindowSettings(_Model):
    """When runs may start. With neither windows nor freezes, at any time."""

    time_zone: ZoneName = "UTC"
    allowed: list[AllowedWindow] = Field(default_factory=list)
    freezes: list[Freeze] = Field(default_factory=list)

    @field_validator("allowed", "freezes")
    @classmethod
    def _unique(cls, items: list[Any]) -> list[Any]:
        names = [item.name for item in items]
        for name in names:
            if names.count(name) > 1:
                raise ValueError(f"the name {name!r} is used twice")
        return items

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.time_zone)

    def _open(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        """Allowed windows around ``start`` to ``end``, with ones that touch joined."""
        day = start.astimezone(self.zone).date() - timedelta(days=1)
        last = end.astimezone(self.zone).date()
        spans = []
        while day <= last:
            spans += [s for w in self.allowed if (s := w.on(day, self.zone)) is not None]
            day += timedelta(days=1)
        joined: list[tuple[datetime, datetime]] = []
        for opens, closes in sorted(spans):
            if joined and opens <= joined[-1][1]:
                joined[-1] = (joined[-1][0], max(joined[-1][1], closes))
            else:
                joined.append((opens, closes))
        return joined

    def blocked(self, start: datetime, seconds: int) -> str | None:
        """Why a run of ``seconds`` may not start at ``start``, or None if it may."""
        end = start + timedelta(seconds=seconds)
        for freeze in self.freezes:
            begins, ends = freeze.span(self.zone)
            if begins <= start < ends:
                return f"{freeze.describe()} is in force"
            if start < begins < end:
                return f"the run needs up to {seconds}s and {freeze.describe()} begins before that"
        if not self.allowed:
            return None
        for opens, closes in self._open(start, end):
            if opens <= start < closes:
                if end <= closes:
                    return None
                return (
                    f"the run needs up to {seconds}s and the change window closes before that, "
                    f"at {show(closes, self.zone)}"
                )
        names = ", ".join(w.name for w in self.allowed)
        return f"{show(start, self.zone)} is outside the allowed change windows ({names})"

    def _openings(self, start: datetime) -> Iterator[datetime]:
        """Every time after ``start`` when a window opens or a freeze ends, in order."""
        first = start.astimezone(self.zone).date()
        thawed = sorted(freeze.span(self.zone)[1] for freeze in self.freezes)
        limit = start + timedelta(days=SEARCH_DAYS)
        times = {t for t in thawed if t <= limit}
        for offset in range(SEARCH_DAYS):
            day = first + timedelta(days=offset)
            times |= {s[0] for w in self.allowed if (s := w.on(day, self.zone)) is not None}
        yield from sorted(t for t in times if t > start)

    def refusal(self, start: datetime, seconds: int) -> Refusal | None:
        """None if a run of ``seconds`` may start at ``start``, else why not and when it can."""
        reason = self.blocked(start, seconds)
        if reason is None:
            return None
        opening = next((t for t in self._openings(start) if self.blocked(t, seconds) is None), None)
        when = (
            f"the next opening is {show(opening, self.zone)}"
            if opening is not None
            else f"there is no opening in the next {SEARCH_DAYS} days"
        )
        return Refusal(f"{reason}; {when}", opening)


def seconds_needed(experiment: Experiment) -> int:
    """The longest a run should change anything: its fault window, then its restore."""
    if is_external_fault(experiment):
        return experiment.duration_seconds
    return experiment.duration_seconds + experiment.restore.timeout_seconds


def refuse_now(
    windows: ChangeWindowSettings, experiment: Experiment, now: datetime | None = None
) -> Refusal | None:
    """Whether this experiment may start now, by the operator's change windows."""
    return windows.refusal(now or datetime.now(timezone.utc), seconds_needed(experiment))
