"""Shared steps for the kind tests that kill Tremor outright and then run ``tremor recover``."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tremor.ledger import DEFAULT_NAMESPACE, ConfigMapStore, StoredEntry


def ledger(context: str) -> ConfigMapStore:
    from kubernetes import client, config

    api = config.new_client_from_config(context=context)  # type: ignore[no-untyped-call]
    return ConfigMapStore(client.CoreV1Api(api), DEFAULT_NAMESPACE)


def entries(context: str) -> list[StoredEntry]:
    return ledger(context).list()


def wait(predicate: Callable[[], object], timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(1)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


def kill_mid_fault(
    experiment: Path,
    context: str,
    out: Path,
    injected: Callable[[], object],
    *extra: str,
    env: dict[str, str] | None = None,
) -> None:
    """Start ``tremor run`` in a child process and SIGKILL it once ``injected()`` is true."""
    argv = [sys.executable, "-m", "tremor.cli", "run", str(experiment), "--context", context]
    argv += ["--report-dir", str(out), "--yes", *extra]
    proc = subprocess.Popen(argv, env=dict(os.environ, **(env or {})))  # noqa: S603
    try:
        wait(lambda: injected() or proc.poll() is not None, 240, "the fault to be injected")
        assert proc.poll() is None, f"tremor run exited with {proc.returncode} before the kill"
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()


def recover(context: str, *extra: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run ``tremor recover --json`` and return its output."""
    argv = [sys.executable, "-m", "tremor.cli", "recover", "--context", context, "--json"]
    argv += ["--stale-seconds", "0", *extra]
    proc = subprocess.run(  # noqa: S603
        argv,
        env=dict(os.environ, **(env or {})),
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data: dict[str, Any] = json.loads(proc.stdout)
    return data


def prune(context: str) -> None:
    from tremor.ledger import prune as prune_store

    prune_store(ledger(context))


def assert_clean(context: str) -> None:
    """No open entries, so the next run is not refused."""
    prune(context)
    left = [s.entry.run_id for s in entries(context)]
    assert left == [], f"fault ledger still has entries: {left}"
