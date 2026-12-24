"""Time zones, whole dates and wall-clock times, as config files write them.

Change windows (:mod:`tremor.changewindow`) and schedules (:mod:`tremor.schedule`)
are written in local time, so both go through here to reach UTC.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BeforeValidator

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
#: In the order of ``date.weekday()``.
WEEKDAYS: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})(T00:00:00Z)?")
_CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)|24:00")


def _zone_name(value: str) -> str:
    try:
        ZoneInfo(value)
    except Exception as exc:  # ZoneInfo raises several types for a bad name
        raise ValueError(
            f"{value!r} is not a known time zone; use an IANA name such as Europe/Dublin"
        ) from exc
    return value


def _only_date(value: object) -> date:
    # YAML gives a date for an unquoted one. A number would be read as a timestamp.
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    match = _DATE.fullmatch(value) if isinstance(value, str) else None
    if match is not None:
        try:
            return date.fromisoformat(match.group(1))
        except ValueError:
            pass
    raise ValueError(f"{value!r} is not a date; write it as YYYY-MM-DD")


def _clock_time(value: object) -> object:
    if not isinstance(value, str):
        raise ValueError('quote the time, as in "10:00"; YAML reads it as a number otherwise')
    if not _CLOCK.fullmatch(value):
        raise ValueError(f"{value!r} is not a time; write it as HH:MM, from 00:00 to 24:00")
    return value


#: An IANA time zone name this Python knows.
ZoneName = Annotated[str, AfterValidator(_zone_name)]
#: A calendar date, from ``YYYY-MM-DD`` with or without quotes.
Day = Annotated[date, BeforeValidator(_only_date)]
#: A time of day such as ``10:00``. ``24:00`` is the end of the day.
ClockTime = Annotated[str, BeforeValidator(_clock_time)]


def minutes_of(clock: str) -> int:
    """Minutes past midnight."""
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


def utc_of(day: date, minute: int, zone: ZoneInfo) -> datetime:
    """``minute`` minutes past midnight on the clock on ``day``, in UTC.

    1440 is midnight at the end of the day. A time that happens twice when the
    clocks go back is the first one.
    """
    day += timedelta(days=minute // 1440)
    minute %= 1440
    local = datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=zone)
    return local.astimezone(timezone.utc)


def is_on_the_clock(at: datetime, day: date, minute: int, zone: ZoneInfo) -> bool:
    """False if the clocks skip that time on that day, so ``at`` shows another one."""
    local = at.astimezone(zone)
    return local.date() == day and local.hour * 60 + local.minute == minute


def show(at: datetime, zone: ZoneInfo) -> str:
    return at.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
