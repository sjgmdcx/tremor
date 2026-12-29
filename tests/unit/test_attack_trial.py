"""The live trial script runs every built-in attack step, and is a valid shell script."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from tremor.attack_executor import STEP_CATALOGUE

SCRIPT = Path(__file__).resolve().parents[2] / "hack" / "attack-trial" / "attack-trial.sh"


def test_the_trial_runs_every_built_in_step() -> None:
    match = re.search(r'^STEPS="([^"]*)"$', SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None
    assert match.group(1).split() == list(STEP_CATALOGUE)


def test_the_trial_script_is_valid_shell() -> None:
    sh = shutil.which("sh")
    assert sh is not None
    subprocess.run([sh, "-n", str(SCRIPT)], check=True)
