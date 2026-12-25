"""Run the client in tests/actionkit, which uses the vendor's own test kits."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

#: Set by `make actionkit-check` and `make e2e-helm`.
BINARY = os.environ.get("TREMOR_ACTIONKIT", "")


def start(url: str, *args: str, env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603
        [str(Path(BINARY).resolve()), *args],
        env={**os.environ, "EXTENSION_URL": url, **(env or {})},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finish(process: subprocess.Popen[str], timeout: float = 300) -> dict[str, Any]:
    out, err = process.communicate(timeout=timeout)
    assert process.returncode == 0, err
    return dict(json.loads(out))
