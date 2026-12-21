"""Handing a run's full report to the organisation's volume."""

from __future__ import annotations

import errno
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tremor.findings import load_records
from tremor.handoff import (
    HandoffError,
    RunReport,
    VolumeStore,
    build_stores,
    check_stores,
    hand_off,
)
from tremor.toolconfig import ToolConfig

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
RUN = "20261221T110000.000000Z"
REPORT = RunReport(
    experiment="demo", run=RUN, files={"report.json": b'{"schemaVersion": 1}', "report.md": b"# d"}
)


def _store(root: Path, retention_days: int | None = None) -> VolumeStore:
    return VolumeStore(root, claim="reports", retention_days=retention_days, clock=lambda: NOW)


def _old_run(root: Path, run: str, *names: str) -> Path:
    path = root / "demo" / run
    path.mkdir(parents=True)
    for name in names or ("report.json", "report.md"):
        (path / name).write_text("{}", encoding="utf-8")
    return path


def test_report_is_read_from_the_run_directory(tmp_path: Path) -> None:
    out = _old_run(tmp_path, RUN)
    (out / ".report.json.tmp").write_text("half", encoding="utf-8")
    report = RunReport.from_dir(out)
    assert (report.experiment, report.run) == ("demo", RUN)
    assert sorted(report.files) == ["report.json", "report.md"]


def test_volume_keeps_the_layout_that_findings_read(tmp_path: Path) -> None:
    location = _store(tmp_path).put(REPORT)
    assert location == f"pvc/reports/demo/{RUN}"
    assert (tmp_path / "demo" / RUN / "report.md").read_bytes() == b"# d"
    records, skipped = load_records(tmp_path)
    assert (len(records), skipped) == (1, 0)
    # Nothing half-written is left beside it.
    assert [p.name for p in (tmp_path / "demo").iterdir()] == [RUN]


def test_volume_never_replaces_an_earlier_report(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put(REPORT)
    with pytest.raises(HandoffError, match="already"):
        store.put(RunReport("demo", RUN, {"report.json": b"other"}))
    assert (tmp_path / "demo" / RUN / "report.json").read_bytes() == b'{"schemaVersion": 1}'
    assert [p.name for p in (tmp_path / "demo").iterdir()] == [RUN]


def test_volume_check_leaves_nothing_behind(tmp_path: Path) -> None:
    _store(tmp_path).check()
    assert list(tmp_path.iterdir()) == []


def test_missing_volume_fails_the_check(tmp_path: Path) -> None:
    with pytest.raises(HandoffError, match="not mounted"):
        _store(tmp_path / "absent").check()


def test_unwritable_volume_fails_the_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulated: root, and builds in a user namespace, can write whatever the mode says.
    def refuse(**kwargs: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr("tremor.handoff.tempfile.TemporaryFile", refuse)
    with pytest.raises(HandoffError, match="cannot write to claim reports: Permission denied"):
        _store(tmp_path).check()


def test_nearly_full_volume_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tremor.handoff._free_bytes", lambda path: 1024)
    with pytest.raises(HandoffError, match="free"):
        _store(tmp_path).check()


# --- retention -----------------------------------------------------------------------


def test_runs_past_retention_are_removed(tmp_path: Path) -> None:
    old = _old_run(tmp_path, "20261120T110000.000000Z")
    suffixed = _old_run(tmp_path, "20261120T110000.000000Z-1")
    half_written = _old_run(tmp_path, ".20261120T110000.000000Z.tmp", "report.json")
    recent = _old_run(tmp_path, "20261125T110000.000000Z")
    _store(tmp_path, retention_days=30).check()
    assert not old.exists()
    assert not suffixed.exists()
    assert not half_written.exists()
    assert recent.exists()


def test_nothing_is_removed_without_a_retention_setting(tmp_path: Path) -> None:
    old = _old_run(tmp_path, "20200101T000000.000000Z")
    _store(tmp_path).check()
    assert old.exists()


def test_retention_touches_only_what_tremor_wrote(tmp_path: Path) -> None:
    foreign_file = _old_run(tmp_path, "20200101T000000.000000Z", "report.json", "notes.txt")
    foreign_dir = _old_run(tmp_path, "archive-2020")
    outside = tmp_path.parent / "outside" / "demo" / "20200101T000000.000000Z"
    outside.mkdir(parents=True)
    (outside / "report.json").write_text("{}", encoding="utf-8")
    (tmp_path / "link").symlink_to(outside.parent, target_is_directory=True)
    (tmp_path / "demo" / "20200102T000000.000000Z").symlink_to(outside, target_is_directory=True)
    _store(tmp_path, retention_days=1).check()
    assert (foreign_file / "report.json").exists()
    assert foreign_dir.exists()
    assert (outside / "report.json").exists()


def test_retention_frees_space_before_space_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _old_run(tmp_path, "20200101T000000.000000Z")
    monkeypatch.setattr("tremor.handoff._free_bytes", lambda p: 0 if old.exists() else 1 << 30)
    _store(tmp_path, retention_days=1).check()


# --- several stores --------------------------------------------------------------------


class _Broken:
    kind = "broken"

    def check(self) -> None:
        raise HandoffError("unreachable")

    def put(self, report: RunReport) -> str:
        raise RuntimeError("bug")


def test_one_failing_store_does_not_stop_the_others(tmp_path: Path) -> None:
    results = hand_off([_Broken(), _store(tmp_path)], REPORT)
    assert [r.to_json() for r in results] == [
        {"store": "broken", "delivered": False, "error": "bug"},
        {"store": "volume", "delivered": True, "location": f"pvc/reports/demo/{RUN}"},
    ]


def test_check_names_the_store_that_failed(tmp_path: Path) -> None:
    check_stores([_store(tmp_path)])
    with pytest.raises(HandoffError, match="broken: unreachable"):
        check_stores([_store(tmp_path), _Broken()])


def test_stores_come_from_the_tool_config(tmp_path: Path) -> None:
    assert build_stores(ToolConfig()) == []
    config = ToolConfig.model_validate(
        {
            "reports": {
                "volume": {"claim": "reports", "retentionDays": 90},
                "bucket": {"name": "acme-chaos", "region": "eu-west-1"},
            }
        }
    )
    assert [s.kind for s in build_stores(config)] == ["volume", "bucket"]
