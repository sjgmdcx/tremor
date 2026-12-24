"""The ``schedule`` block: run an experiment again and again.

.. code-block:: yaml

    schedule:
      cron: "0 10 * * tue"             # minute, hour, day of month, month, day of week
      timeZone: Europe/Dublin          # default UTC
      until: "2027-03-31"              # last day it may start; unset has no end
      startingDeadlineSeconds: 300     # how late a run may start before it is missed

``random`` takes the place of ``cron`` for runs nobody can prepare for:

.. code-block:: yaml

    schedule:
      random:
        days: [mon, tue, wed, thu, fri]   # the default
        start: "10:00"                    # a run starts at or after this
        end: "16:00"                      # and before this
        oneDayIn: 3                       # on average one such day in 3; default 1, every one
        runsPerDay: 1                     # the default

Its times come from a hash of the date and a seed, the Experiment's UID. So the runner
works out the same ones after a restart without keeping them anywhere, approving again does
not add a run, and no two experiments share their times.

Only the in-cluster runner acts on it. The block is part of the spec, so an approval
of the experiment approves the schedule too, and a change to it needs a new one.

Times are on the clock in ``timeZone``. A time the clocks skip in spring does not
run that day, and one that happens twice in autumn runs once.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

from tremor.localtime import (
    WEEKDAYS,
    ClockTime,
    Day,
    Weekday,
    ZoneName,
    is_on_the_clock,
    minutes_of,
    utc_of,
)

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")

#: Long enough to find 29 February on either side of a century without one.
_SEARCH_DAYS = 366 * 8 + 1
#: Long enough that the rarest random schedule all but certainly has a time in it.
_RANDOM_SEARCH_DAYS = 366 * 200

MAX_RUNS_PER_DAY = 24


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


def random_times_text(
    days: Sequence[str], start: str, end: str, one_day_in: int = 1, runs_per_day: int = 1
) -> str:
    often = "once" if runs_per_day == 1 else f"{runs_per_day} times"
    at = "a random time" if runs_per_day == 1 else "random times"
    when = f"{at} from {start} to {end}"
    if one_day_in == 1:
        return f"{often} a day at {when} on {', '.join(days)}"
    return f"{often} at {when}, on average one day in {one_day_in} of {', '.join(days)}"


class RandomTimes(BaseModel):
    """Runs at random times inside a window on the days listed."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )

    days: list[Weekday] = Field(default_factory=lambda: list(WEEKDAYS[:5]), min_length=1)
    #: A run starts at or after ``start`` and before ``end``.
    start: ClockTime
    end: ClockTime
    #: Run on one of the listed days in this many, on average. Each day is a separate draw.
    one_day_in: int = Field(default=1, ge=1, le=365)
    #: The window is cut into this many equal parts, with one run in each.
    runs_per_day: int = Field(default=1, ge=1, le=MAX_RUNS_PER_DAY)

    @field_validator("days")
    @classmethod
    def _unique(cls, days: list[Weekday]) -> list[Weekday]:
        if len(days) != len(set(days)):
            raise ValueError("days must be unique")
        return days

    @model_validator(mode="after")
    def _order(self) -> RandomTimes:
        if minutes_of(self.end) <= minutes_of(self.start):
            raise ValueError("end must be later than start, on the same day")
        if self.minutes_per_run < 1:
            raise ValueError("the window has fewer minutes than runsPerDay")
        return self

    @property
    def minutes_per_run(self) -> int:
        """The length of the part of the window each run has to itself."""
        return (minutes_of(self.end) - minutes_of(self.start)) // self.runs_per_day

    def on(self, day: date, seed: str) -> tuple[int, ...]:
        """The times on ``day``, in minutes past midnight and in order."""
        if WEEKDAYS[day.weekday()] not in self.days:
            return ()

        def draw(what: str, below: int) -> int:
            digest = hashlib.sha256(f"{seed}/{day}/{what}".encode()).digest()
            return int.from_bytes(digest[:8], "big") % below

        if draw("day", self.one_day_in) != 0:
            return ()
        first, length = minutes_of(self.start), self.minutes_per_run
        return tuple(
            first + i * length + draw(f"run {i}", length) for i in range(self.runs_per_day)
        )

    def describe(self) -> str:
        return random_times_text(
            self.days, self.start, self.end, self.one_day_in, self.runs_per_day
        )


class Schedule(BaseModel):
    """When the runner starts a recurring experiment.

    The methods that work out times need ``seed`` for a random schedule and ignore it for a
    cron one.
    """

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )

    #: Exactly one of this and ``random``.
    cron: str | None = Field(default=None, max_length=200)
    random: RandomTimes | None = None
    time_zone: ZoneName = "UTC"
    until: Day | None = None
    starting_deadline_seconds: int = Field(default=300, ge=60, le=86400)

    @field_validator("cron")
    @classmethod
    def _cron(cls, value: str | None) -> str | None:
        if value is not None:
            parse_cron(value)
        return value

    @model_validator(mode="after")
    def _one_kind(self) -> Schedule:
        if (self.cron is None) == (self.random is None):
            raise ValueError("schedule needs exactly one of cron or random")
        return self

    def _minutes(self, day: date, seed: str | None) -> tuple[int, ...]:
        """The times on ``day``, in minutes past midnight and in order."""
        if self.random is not None:
            if seed is None:
                raise ValueError("the times of a random schedule need a seed")
            return self.random.on(day, seed)
        if self.cron is None:  # refused by validation
            return ()
        cron = parse_cron(self.cron)
        return cron.times if cron.on(day) else ()

    def _on(self, day: date, zone: ZoneInfo, seed: str | None) -> Iterator[datetime]:
        """The times on ``day``, in order and in UTC."""
        if self.until is not None and day > self.until:
            return
        for minute in self._minutes(day, seed):
            at = utc_of(day, minute, zone)
            if is_on_the_clock(at, day, minute, zone):
                yield at

    def next_after(self, after: datetime, seed: str | None = None) -> datetime | None:
        """The first time later than ``after``, or None if the schedule has ended."""
        zone = ZoneInfo(self.time_zone)
        first = after.astimezone(zone).date()
        for offset in range(_SEARCH_DAYS if self.random is None else _RANDOM_SEARCH_DAYS):
            day = first + timedelta(days=offset)
            if self.until is not None and day > self.until:
                return None
            for at in self._on(day, zone, seed):
                if at > after:
                    return at
        return None

    def latest_due(
        self, after: datetime, now: datetime, seed: str | None = None
    ) -> datetime | None:
        """The newest time later than ``after`` that has come, or None."""
        zone = ZoneInfo(self.time_zone)
        day, first = now.astimezone(zone).date(), after.astimezone(zone).date()
        if self.until is not None:
            day = min(day, self.until)
        while day >= first:
            due = [at for at in self._on(day, zone, seed) if after < at <= now]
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
        when = self.random.describe() if self.random is not None else self.cron
        return f"{when} ({self.time_zone}){end}"
