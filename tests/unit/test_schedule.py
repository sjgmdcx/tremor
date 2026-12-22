"""The schedule block: when a recurring experiment is due."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schedule import Schedule
from tremor.schema import parse_experiment


def _s(cron: str, zone: str = "UTC", **extra: Any) -> Schedule:
    return Schedule.model_validate({"cron": cron, "timeZone": zone, **extra})


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


NOON_MONDAY = "2026-12-21T12:00"


@pytest.mark.parametrize(
    ("cron", "after", "expect"),
    [
        ("0 10 * * 2", NOON_MONDAY, "2026-12-22T10:00"),
        ("0 10 * * tue", NOON_MONDAY, "2026-12-22T10:00"),
        ("*/15 * * * *", NOON_MONDAY, "2026-12-21T12:15"),  # strictly after
        ("5/20 * * * *", NOON_MONDAY, "2026-12-21T12:05"),
        ("30 9-17/4 * * mon-fri", NOON_MONDAY, "2026-12-21T13:30"),
        ("0 0 1 jan,jul *", NOON_MONDAY, "2027-01-01T00:00"),
        ("0 8 * * 7", NOON_MONDAY, "2026-12-27T08:00"),  # 7 is Sunday, like 0
        ("0 8 * * 0", NOON_MONDAY, "2026-12-27T08:00"),
        ("0 8 * * fri-sun", NOON_MONDAY, "2026-12-25T08:00"),
        ("0 8 29 2 *", NOON_MONDAY, "2028-02-29T08:00"),
        # With both day fields set, either one matching is enough, as in every cron.
        ("0 8 1 * wed", NOON_MONDAY, "2026-12-23T08:00"),
    ],
)
def test_next_time(cron: str, after: str, expect: str) -> None:
    assert _s(cron).next_after(_at(after)) == _at(expect)


def test_time_zone_follows_summer_time() -> None:
    s = _s("0 10 * * *", "Europe/Dublin")
    assert s.next_after(_at("2026-12-21T00:00")) == _at("2026-12-21T10:00")
    assert s.next_after(_at("2026-07-21T00:00")) == _at("2026-07-21T09:00")


def test_a_time_the_clocks_skip_is_not_run_and_a_repeated_one_runs_once() -> None:
    s = _s("30 1 * * *", "Europe/Dublin")
    # 01:30 does not exist on 29 March 2026 and happens twice on 25 October 2026.
    assert s.next_after(_at("2026-03-28T12:00")) == _at("2026-03-30T00:30")
    first = s.next_after(_at("2026-10-24T12:00"))
    assert first == _at("2026-10-25T00:30")
    assert first is not None
    assert s.next_after(first) == _at("2026-10-26T01:30")


def test_latest_due_is_the_newest_time_passed() -> None:
    s = _s("0 * * * *")
    assert s.latest_due(_at("2026-12-21T08:30"), _at("2026-12-21T12:10")) == _at("2026-12-21T12:00")
    assert s.latest_due(_at("2026-12-21T12:00"), _at("2026-12-21T12:10")) is None
    assert s.latest_due(_at("2026-12-21T11:59"), _at("2026-12-21T12:00")) == _at("2026-12-21T12:00")


def test_until_is_the_last_day_included() -> None:
    s = _s("0 10 * * *", until="2026-12-22")
    assert s.next_after(_at("2026-12-22T09:00")) == _at("2026-12-22T10:00")
    assert s.next_after(_at("2026-12-22T10:00")) is None
    assert s.latest_due(_at("2026-12-22T10:30"), _at("2026-12-24T12:00")) is None
    assert s.latest_due(_at("2026-12-22T09:30"), _at("2026-12-24T12:00")) == _at("2026-12-22T10:00")


@pytest.mark.parametrize(
    ("cron", "expect"),
    [
        ("0 10 * *", "five fields"),
        ("60 * * * *", "minute"),
        ("0 24 * * *", "hour"),
        ("0 0 0 * *", "day of month"),
        ("0 0 * 13 *", "month"),
        ("0 0 * * 8", "day of week"),
        ("0 0 * * monday", "day of week"),
        ("*/0 * * * *", "minute"),
        ("5-1 * * * *", "minute"),
        ("1,,2 * * * *", "minute"),
        ("@daily", "five fields"),
        ("0 0 30 2 *", "never"),
    ],
)
def test_bad_cron_is_refused(cron: str, expect: str) -> None:
    with pytest.raises(ValidationError, match=expect):
        _s(cron)


def test_bad_zone_and_deadline_are_refused() -> None:
    with pytest.raises(ValidationError, match="time zone"):
        _s("0 10 * * *", "Mars/Olympus")
    with pytest.raises(ValidationError):
        _s("0 10 * * *", startingDeadlineSeconds=5)


def test_experiment_takes_a_schedule(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    assert parse_experiment(valid_yaml).schedule is None
    data["schedule"] = {"cron": "0 10 * * 2", "timeZone": "Europe/Dublin"}
    exp = parse_experiment(yaml.safe_dump(data))
    assert exp.schedule is not None
    assert exp.schedule.starting_deadline_seconds == 300
