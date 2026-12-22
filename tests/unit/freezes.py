"""Tool configs that close or open the change window right now, whatever the date."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tremor.toolconfig import CONFIG_ENV


def frozen_today(extra: str = "") -> str:
    today = datetime.now(timezone.utc).date()
    day = timedelta(days=1)
    return (
        "changeWindows:\n"
        "  freezes:\n"
        f"    - {{name: release-week, from: {today - day}, to: {today + day}}}\n{extra}"
    )


def use_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "tool-config.yaml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv(CONFIG_ENV, str(path))
