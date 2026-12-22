"""The ``schedule`` block: run an experiment again and again on a cron schedule.

.. code-block:: yaml

    schedule:
      cron: "0 10 * * tue"             # minute, hour, day of month, month, day of week
      timeZone: Europe/Dublin          # default UTC
      until: "2027-03-31"              # last day it may start; unset has no end
      startingDeadlineSeconds: 300     # how late a run may start before it is missed

Only the in-cluster runner acts on it. The block is part of the spec, so an approval
of the experiment approves the schedule too, and a change to it needs a new one.

Times are on the clock in ``timeZone``. A time the clocks skip in spring does not
run that day, and one that happens twice in autumn runs once.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel

from tremor.localtime import Day, ZoneName, is_on_the_clock, utc_of

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")

#: Long enough to find 29 February on either side of a century without one.
_SEARCH_DAYS = 366 * 8 + 1


@dataclass(frozen=True)
class _Field:
    label: str
    low: int
    high: int
    names: dict[str, int]

    def _number(self, text: str) -> int:
        value = self.names.get(text.lower())
        if value is None:
            if not (text.isascii() and text.isdigit()):
                raise ValueError(f"{self.label}: {text!r} is not a value")
            value = int(text)
        if not self.low <= value <= self.high:
            raise ValueError(f"{self.label}: {text} is not between {self.low} and {self.high}")
        return value

    def parse(self, text: str) -> frozenset[int]:
        values: set[int] = set()
        for part in text.split(","):
            span, slash, step_text = part.partition("/")
            step = 1
            if slash:
                if not (step_text.isascii() and step_text.isdigit()) or int(step_text) == 0:
                    raise ValueError(f"{self.label}: {part!r} has a step that is not 1 or more")
                step = int(step_text)
            if span == "*":
                first, last = self.low, self.high
            elif "-" in span:
                start, _, end = span.partition("-")
                first, last = self._number(start), self._number(end)
                if self.label == "day of week" and end.lower() == "sun":
                    last = 7
                if last < first:
                    raise ValueError(f"{self.label}: {span!r} runs backwards")
            else:
                first = self._number(span)
                last = self.high if slash else first
            values.update(range(first, last + 1, step))
        return frozenset(values)


_FIELDS = (
    _Field("minute", 0, 59, {}),
    _Field("hour", 0, 23, {}),
    _Field("day of month", 1, 31, {}),
    _Field("month", 1, 12, {name: i + 1 for i, name in enumerate(_MONTHS)}),
    _Field("day of week", 0, 7, {name: i for i, name in enumerate(_DAYS)}),
)


@dataclass(frozen=True)
class Cron:
    """A parsed five-field cron expression."""

    #: Minutes past midnight, in order.
    times: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    #: Cron's rule: with both day fields restricted, a day that matches either counts.
    either_day: bool

    def on(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        by_date, by_weekday = day.day in self.days, day.isoweekday() % 7 in self.weekdays
        return (by_date or by_weekday) if self.either_day else (by_date and by_weekday)


@lru_cache(maxsize=256)
def parse_cron(text: str) -> Cron:
    parts = text.split()
    if len(parts) != len(_FIELDS):
        raise ValueError(
            f"{text!r} is not a cron schedule; give five fields: minute, hour, day of month, "
            "month, day of week"
        )
    minutes, hours, days, months, weekdays = (
        f.parse(p) for f, p in zip(_FIELDS, parts, strict=True)
    )
    cron = Cron(
        times=tuple(sorted(h * 60 + m for h in hours for m in minutes)),
        days=days,
        months=months,
        weekdays=frozenset(d % 7 for d in weekdays),
        either_day=not parts[2].startswith("*") and not parts[4].startswith("*"),
    )
    leap = date(2024, 1, 1)
    if not any(cron.on(leap + timedelta(days=i)) for i in range(366 * 4)):
        raise ValueError(f"{text!r} never comes round: no such day exists")
    return cron


class Schedule(BaseModel):
    """When the runner starts a recurring experiment."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )

    cron: str = Field(max_length=200)
    time_zone: ZoneName = "UTC"
    until: Day | None = None
    starting_deadline_seconds: int = Field(default=300, ge=60, le=86400)

    @field_validator("cron")
    @classmethod
    def _cron(cls, value: str) -> str:
        parse_cron(value)
        return value

    def _on(self, day: date, zone: ZoneInfo) -> Iterator[datetime]:
        """The times on ``day``, in order and in UTC."""
        cron = parse_cron(self.cron)
        if (self.until is not None and day > self.until) or not cron.on(day):
            return
        for minute in cron.times:
            at = utc_of(day, minute, zone)
            if is_on_the_clock(at, day, minute, zone):
                yield at

    def next_after(self, after: datetime) -> datetime | None:
        """The first time later than ``after``, or None if the schedule has ended."""
        zone = ZoneInfo(self.time_zone)
        first = after.astimezone(zone).date()
        for offset in range(_SEARCH_DAYS):
            day = first + timedelta(days=offset)
            if self.until is not None and day > self.until:
                return None
            for at in self._on(day, zone):
                if at > after:
                    return at
        return None

    def latest_due(self, after: datetime, now: datetime) -> datetime | None:
        """The newest time later than ``after`` that has come, or None."""
        zone = ZoneInfo(self.time_zone)
        day, first = now.astimezone(zone).date(), after.astimezone(zone).date()
        if self.until is not None:
            day = min(day, self.until)
        while day >= first:
            due = [at for at in self._on(day, zone) if after < at <= now]
            if due:
                return due[-1]
            day -= timedelta(days=1)
        return None

    def upcoming(self, count: int, after: datetime | None = None) -> list[datetime]:
        """The next ``count`` times, fewer if the schedule ends first."""
        times: list[datetime] = []
        at = after or datetime.now(timezone.utc)
        while len(times) < count and (found := self.next_after(at)) is not None:
            times.append(found)
            at = found
        return times

    def describe(self) -> str:
        end = f", until {self.until}" if self.until is not None else ", with no end date"
        return f"{self.cron} ({self.time_zone}){end}"
