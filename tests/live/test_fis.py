"""``tremor fis`` against a real AWS FIS experiment. Opt-in; see docs/live-tests.md.

Needs the resources from the tremor-test-infrastructure repository: a template that stops
one tagged instance, and a queue that receives FIS state changes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.live import aws
from tests.live.gate import REGION_VAR, settings, skip_reason

SKIP = skip_reason(os.environ, "fis")
pytestmark = [pytest.mark.live_fis, pytest.mark.skipif(SKIP is not None, reason=SKIP or "")]

FINISHED = {"completed", "stopped", "failed", "cancelled"}


@pytest.fixture(scope="module")
def values() -> dict[str, str]:
    return settings(os.environ, "fis")


@pytest.fixture(scope="module")
def session(values: dict[str, str]) -> Any:
    return aws.session(values[REGION_VAR])


def _status(fis: Any, experiment_id: str) -> str:
    return str(fis.get_experiment(id=experiment_id)["experiment"]["state"]["status"])


def _wait_finished(fis: Any, experiment_id: str, timeout: float = 300) -> str:
    deadline = time.monotonic() + timeout
    while (status := _status(fis, experiment_id)) not in FINISHED:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"FIS experiment {experiment_id} is still {status}")
        time.sleep(5)
    return status


@pytest.fixture
def experiment_id(session: Any, values: dict[str, str]) -> Iterator[str]:
    """A started FIS experiment. Afterwards it is over and its instances are running."""
    fis, ec2 = session.client("fis"), session.client("ec2")
    template = values["TREMOR_LIVE_FIS_TEMPLATE"]
    aws.require_test_template(fis.get_experiment_template(id=template)["experimentTemplate"])
    instances = aws.tagged_instances(ec2)
    for name in instances:
        aws.require_test_instance(aws.instance(ec2, name))

    started = fis.start_experiment(experimentTemplateId=template)["experiment"]["id"]
    try:
        yield started
    finally:
        try:
            if _status(fis, started) not in FINISHED | {"stopping"}:
                fis.stop_experiment(id=started)
            _wait_finished(fis, started)
        finally:
            for name in instances:
                aws.ensure_running(ec2, name)


def _credentials(session: Any, role: str | None) -> dict[str, str]:
    """The environment for ``tremor fis``: the caller's, or the runner role's if named."""
    env = {
        **os.environ,
        "AWS_REGION": session.region_name,
        "AWS_DEFAULT_REGION": session.region_name,
    }
    if role is None:
        return env
    env.pop("AWS_PROFILE", None)
    env.pop("AWS_DEFAULT_PROFILE", None)
    answer = session.client("sts").assume_role(RoleArn=role, RoleSessionName="tremor-live-fis")
    keys = answer["Credentials"]
    return {
        **env,
        "AWS_ACCESS_KEY_ID": keys["AccessKeyId"],
        "AWS_SECRET_ACCESS_KEY": keys["SecretAccessKey"],
        "AWS_SESSION_TOKEN": keys["SessionToken"],
    }


def _experiment(url: str) -> dict[str, Any]:
    return {
        "apiVersion": "tremor/v1alpha1",
        "kind": "Experiment",
        "metadata": {"name": "live-fis"},
        "hypothesis": "The service stays up. It does not, so FIS must be told to stop.",
        "steadyState": {
            "allowedHosts": ["127.0.0.1"],
            "intervalSeconds": 2,
            "probes": [{"name": "service", "type": "http", "url": url}],
        },
        "fault": {"type": "pod-delete"},  # observe mode: FIS injects, this is not used
        "blastRadius": {"namespace": "tremor-live", "labelSelector": "app=live"},
        "duration": "10s",
    }


def test_a_refuted_run_stops_the_real_experiment(
    experiment_id: str, session: Any, values: dict[str, str], tmp_path: Path
) -> None:
    event = aws.wait_for_event(
        session.client("sqs"), values["TREMOR_LIVE_FIS_QUEUE_URL"], experiment_id, "running"
    )
    event_file, file = tmp_path / "event.json", tmp_path / "fis.tremor.yaml"
    event_file.write_text(json.dumps(event), encoding="utf-8")

    with aws.failing_after_first_request() as url:
        file.write_text(yaml.safe_dump(_experiment(url)), encoding="utf-8")
        argv = [sys.executable, "-m", "tremor.cli", "fis", str(file), "--event", str(event_file)]
        argv += ["--fis-experiment-id", experiment_id, "--stop-on-refute"]
        # A process of its own, so boto3 cannot reuse this one's credentials.
        done = subprocess.run(  # noqa: S603
            [*argv, "--report-dir", str(tmp_path / "reports")],
            env=_credentials(session, values.get("TREMOR_LIVE_FIS_ROLE_ARN")),
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )

    output = done.stdout + done.stderr
    assert "refuted (observe mode, AWS FIS)" in output, output
    assert "FIS StopExperiment requested" in output, output
    assert done.returncode == 1
    (report,) = (tmp_path / "reports").rglob("report.json")
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["startedBy"] == f"aws-fis:{experiment_id}"
    assert _wait_finished(session.client("fis"), experiment_id) == "stopped"
