"""The live trial script runs every built-in attack step, and is a valid shell script."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "hack" / "attack-trial" / "attack-trial.sh"


def test_the_trial_takes_its_steps_from_tremor_not_from_a_list() -> None:
    script = SCRIPT.read_text(encoding="utf-8")
    assert "from tremor.attack_executor import STEP_CATALOGUE" in script
    assert "web-path-guessing" not in script


def test_the_trial_script_is_valid_shell() -> None:
    sh = shutil.which("sh")
    assert sh is not None
    subprocess.run([sh, "-n", str(SCRIPT)], check=True)  # noqa: S603
