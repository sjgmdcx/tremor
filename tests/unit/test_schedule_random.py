"""schedule.random: runs at random times inside a daily window."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import ValidationError

from tremor import cli
from tremor.resources import to_manifest
from tremor.schedule import Schedule
from tremor.schema import parse_experiment

DUBLIN = ZoneInfo("Europe/Dublin")
START = datetime(2026, 12, 21, tzinfo=timezone.utc)  # a Monday
WINDOW = {"start": "10:00", "end": "16:00"}


def _s(random: dict[str, Any] | None = None, **extra: Any) -> Schedule:
    return Schedule.model_validate({"random": {**WINDOW, **(random or {})}, **extra})


def _times(schedule: Schedule, days: int, seed: str = "uid-1") -> list[datetime]:
    """Every time in the first ``days`` days, by asking for the next one again and again."""
    found, at = [], START
    while (following := schedule.next_after(at, seed)) is not None:
        if following >= START + timedelta(days=days):
            break
        found.append(following)
        at = following
    return found


def test_one_run_each_weekday_inside_the_window_on_the_local_clock() -> None:
    times = _times(_s(timeZone="Europe/Dublin"), 365)
    local = [t.astimezone(DUBLIN) for t in times]
    assert len({t.date() for t in local}) == len(local) == 261
    assert {t.weekday() for t in local} == {0, 1, 2, 3, 4}
    assert all(10 <= t.hour < 16 for t in local)
    assert len({(t.hour, t.minute) for t in local}) > 100


def test_the_times_are_the_same_whenever_and_however_often_they_are_worked_out() -> None:
    schedule = _s()
    first = _times(schedule, 30)
    assert _times(schedule, 30) == first
    for t in first:
        assert schedule.latest_due(t - timedelta(seconds=1), t, "uid-1") == t
        assert schedule.latest_due(t, t + timedelta(minutes=1), "uid-1") is None


def test_two_experiments_with_the_same_window_run_at_different_times() -> None:
    assert _times(_s(), 30, "uid-1") != _times(_s(), 30, "uid-2")


def test_several_runs_a_day_are_spread_over_equal_parts_of_the_window() -> None:
    times = _times(_s({"runsPerDay": 3}), 7)
    assert len(times) == 15
    for i, t in enumerate(times):
        assert (t.hour - 10) // 2 == i % 3


def test_one_day_in_is_an_average() -> None:
    days = len(_times(_s({"oneDayIn": 3, "days": ["mon", "tue", "wed", "thu", "fri"]}), 3650))
    assert days == pytest.approx(2607 / 3, rel=0.1)


def test_the_rarest_schedule_still_has_a_next_time() -> None:
    assert _s({"oneDayIn": 365, "days": ["mon"]}).next_after(START, "uid-1") is not None


def test_until_ends_it() -> None:
    assert _s(until="2026-12-20").next_after(START, "uid-1") is None


def test_the_times_cannot_be_known_without_the_experiment_in_the_cluster() -> None:
    with pytest.raises(ValueError, match="seed"):
        _s().next_after(START)


@pytest.mark.parametrize(
    ("block", "expect"),
    [
        ({}, "exactly one of cron or random"),
        ({"cron": "0 10 * * *", "random": WINDOW}, "exactly one of cron or random"),
        ({"random": {"start": "16:00", "end": "10:00"}}, "end must be later than start"),
        ({"random": {"start": 600, "end": "16:00"}}, "quote the time"),
        ({"random": {**WINDOW, "days": []}}, "at least 1"),
        ({"random": {**WINDOW, "days": ["mon", "mon"]}}, "unique"),
        ({"random": {**WINDOW, "oneDayIn": 0}}, "greater than or equal to 1"),
        ({"random": {**WINDOW, "runsPerDay": 25}}, "less than or equal to 24"),
    ],
)
def test_bad_blocks_are_refused(block: dict[str, Any], expect: str) -> None:
    with pytest.raises(ValidationError, match=expect):
        Schedule.model_validate(block)


@pytest.mark.parametrize(
    ("schedule", "text"),
    [
        (_s(), "once a day at a random time from 10:00 to 16:00 on mon, tue, wed, thu, fri (UTC)"),
        (
            _s({"days": ["tue"], "oneDayIn": 4, "runsPerDay": 2}, timeZone="Europe/Dublin"),
            "2 times a day at random times from 10:00 to 16:00 on tue, on average one such day "
            "in 4 (Europe/Dublin)",
        ),
    ],
)
def test_in_words(schedule: Schedule, text: str) -> None:
    assert schedule.describe() == f"{text}, with no end date"


# --- in an experiment -----------------------------------------------------------------


def _document(valid_yaml: str, **random: Any) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(valid_yaml)
    data["blastRadius"]["optInLabel"] = "example.com/chaos=allowed"
    data["schedule"] = {"random": {**WINDOW, **random}}
    return data


def _parse(data: dict[str, Any]) -> Any:
    return parse_experiment(yaml.safe_dump(data))


def test_an_experiment_takes_a_random_schedule(valid_yaml: str) -> None:
    exp = _parse(_document(valid_yaml))
    assert exp.schedule.random.runs_per_day == 1


def test_random_runs_need_pods_that_opted_in(valid_yaml: str) -> None:
    data = _document(valid_yaml)
    del data["blastRadius"]["optInLabel"]
    with pytest.raises(ValidationError, match=r"schedule.random needs blastRadius.optInLabel"):
        _parse(data)


def test_runs_of_one_day_must_fit_beside_each_other(valid_yaml: str) -> None:
    """30s of fault and 120s of restore need three minutes, not two."""
    short = {"start": "10:00", "end": "10:20"}
    _parse(_document(valid_yaml, **short, runsPerDay=6))
    with pytest.raises(ValidationError, match="runsPerDay"):
        _parse(_document(valid_yaml, **short, runsPerDay=10))


@pytest.fixture
def random_file(valid_yaml: str, tmp_path: Path) -> Path:
    path = tmp_path / "exp.yaml"
    path.write_text(yaml.safe_dump(to_manifest(_document(valid_yaml))), encoding="utf-8")
    return path


def test_plan_says_the_times_are_not_known_yet(
    random_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["plan", str(random_file)]) == 0
    out = capsys.readouterr().out
    assert "once a day at a random time from 10:00 to 16:00" in out
    assert "next runs:   the runner picks them" in out
    assert cli.main(["plan", str(random_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["schedule"]["nextRuns"] is None
