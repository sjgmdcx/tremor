"""Change windows in the tool config: when a run may start."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.changewindow import ChangeWindowSettings
from tremor.configcheck import check_config
from tremor.toolconfig import ToolConfig


def _windows(text: str) -> ChangeWindowSettings:
    return ChangeWindowSettings.model_validate(yaml.safe_load(text))


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


OFFICE = """
timeZone: Europe/Dublin
allowed:
  - name: office-hours
    days: [mon, tue, wed, thu]
    start: "10:00"
    end: "16:00"
"""


def test_no_windows_and_no_freezes_allow_any_time() -> None:
    assert ToolConfig().change_windows.refusal(_at("2026-12-25T03:00"), 60) is None


@pytest.mark.parametrize(
    ("at", "allowed"),
    [
        ("2026-12-21T10:00", True),  # Monday, the first minute
        ("2026-12-21T09:59", False),
        ("2026-12-21T15:55", True),  # exactly fits before 16:00
        ("2026-12-21T15:56", False),  # would still be running at 16:00
        ("2026-12-25T11:00", False),  # Friday
        ("2026-07-06T09:00", True),  # 10:00 in Dublin, which is on summer time
        ("2026-07-06T15:30", False),
    ],
)
def test_a_run_must_fit_inside_an_allowed_window(at: str, allowed: bool) -> None:
    assert (_windows(OFFICE).refusal(_at(at), 300) is None) is allowed


def test_refusal_says_why_and_when_the_next_window_opens() -> None:
    refusal = _windows(OFFICE).refusal(_at("2026-12-24T16:30"), 300)
    assert refusal is not None
    assert "outside the allowed change windows" in refusal.message
    assert refusal.next_opening == _at("2026-12-28T10:00")
    assert "2026-12-28 10:00 GMT" in refusal.message


def test_window_over_midnight_belongs_to_the_day_it_starts() -> None:
    w = _windows('allowed: [{name: night, days: [fri], start: "22:00", end: "02:00"}]')
    assert w.refusal(_at("2026-12-25T23:30"), 3600) is None
    assert w.refusal(_at("2026-12-26T01:00"), 1800) is None
    assert w.refusal(_at("2026-12-26T01:45"), 1800) is not None
    assert w.refusal(_at("2026-12-25T01:00"), 60) is not None


def test_windows_that_touch_count_as_one() -> None:
    w = _windows(
        """
        allowed:
          - {name: evening, start: "20:00", end: "24:00"}
          - {name: early, start: "00:00", end: "04:00"}
        """
    )
    assert w.refusal(_at("2026-12-22T23:30"), 7200) is None


FREEZE = """
timeZone: Europe/Dublin
freezes:
  - {name: year-end, from: 2026-12-18, to: 2027-01-04, reason: peak trading}
"""


@pytest.mark.parametrize(
    ("at", "allowed"),
    [
        ("2026-12-17T23:00", True),
        ("2026-12-17T23:58", False),  # would run into the freeze
        ("2026-12-18T00:00", False),
        ("2027-01-04T23:59", False),  # the last day is included
        ("2027-01-05T00:00", True),
    ],
)
def test_freeze_covers_whole_days_in_its_time_zone(at: str, allowed: bool) -> None:
    assert (_windows(FREEZE).refusal(_at(at), 300) is None) is allowed


def test_freeze_refusal_names_the_freeze() -> None:
    refusal = _windows(FREEZE).refusal(_at("2026-12-25T12:00"), 300)
    assert refusal is not None
    assert "year-end" in refusal.message
    assert "peak trading" in refusal.message
    assert refusal.next_opening == _at("2027-01-05T00:00")


def test_freeze_beats_an_allowed_window() -> None:
    w = _windows(OFFICE + "freezes: [{name: year-end, from: 2026-12-18, to: 2027-01-04}]")
    refusal = w.refusal(_at("2026-12-21T11:00"), 300)
    assert refusal is not None
    assert refusal.next_opening == _at("2027-01-05T10:00")


def test_no_opening_in_the_next_year_is_said() -> None:
    w = _windows("freezes: [{name: closed, from: 2026-01-01, to: 2029-01-01}]")
    refusal = w.refusal(_at("2026-12-21T11:00"), 300)
    assert refusal is not None
    assert refusal.next_opening is None


@pytest.mark.parametrize(
    ("text", "expect"),
    [
        ("timeZone: Europe/Dublen", "time zone"),
        ('allowed: [{name: a, start: "10:00", end: "10:00"}]', "same"),
        ('allowed: [{name: a, start: "24:00", end: "10:00"}]', "24:00"),
        ('allowed: [{name: a, start: "9am", end: "10:00"}]', "HH:MM"),
        # Unquoted, YAML reads 10:00 as the number 600.
        ("allowed: [{name: a, start: 10:00, end: 16:00}]", "quote"),
        ('allowed: [{name: a, days: [monday], start: "09:00", end: "10:00"}]', "mon"),
        ('allowed: [{name: a, days: [], start: "09:00", end: "10:00"}]', "days"),
        ("freezes: [{name: a, from: 2027-01-04, to: 2026-12-18}]", "before"),
        ("freezes: [{name: a, from: 20261218, to: 2026-12-19}]", "YYYY-MM-DD"),
        ("freezes: [{name: a, from: 2026-12-18}]", "to"),
        (
            "freezes: [{name: a, from: 2026-12-18, to: 2026-12-18},"
            " {name: a, from: 2026-12-20, to: 2026-12-20}]",
            "twice",
        ),
    ],
)
def test_mistakes_are_refused(text: str, expect: str) -> None:
    with pytest.raises(ValidationError, match=expect):
        _windows(text)


def test_config_check_shows_the_windows(tmp_path: Any) -> None:
    from tremor.configcheck import render_text

    path = tmp_path / "config.yaml"
    body = yaml.safe_load(OFFICE + "freezes: [{name: year-end, from: 2026-12-18, to: 2027-01-04}]")
    path.write_text(yaml.safe_dump({"changeWindows": body}), encoding="utf-8")
    path.chmod(0o600)
    report = check_config(path, {})
    assert report.valid
    text = render_text(report)
    assert "change windows: office-hours (Europe/Dublin)" in text
    assert "freezes: year-end 2026-12-18 to 2027-01-04" in text


def test_config_check_names_the_key_that_is_wrong(tmp_path: Any) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("changeWindows: {timeZone: Nowhere/Land}\n", encoding="utf-8")
    path.chmod(0o600)
    assert [p.key for p in check_config(path, {}).errors] == ["changeWindows.timeZone"]
