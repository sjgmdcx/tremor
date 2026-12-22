"""AWS guards and helpers for the live suites.

Only resources tagged ``tremor-chaos=test`` are touched, which is what the builds in
the tremor-test-infrastructure repository set. boto3 is not a dependency of Tremor or
its tests, so run these suites with ``uv run --with boto3``.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tests.live.gate import LiveConfigError

TEST_TAG = "tremor-chaos"
TEST_TAG_VALUE = "test"


def session(region: str) -> Any:
    try:
        boto3 = importlib.import_module("boto3")
    except ImportError as exc:
        raise LiveConfigError("this suite needs boto3: uv run --with boto3 pytest ...") from exc
    return boto3.Session(region_name=region)


# --- EC2 --------------------------------------------------------------------------------


def _tags(instance: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in instance.get("Tags", [])}


def instance(ec2: Any, instance_id: str) -> dict[str, Any]:
    found = ec2.describe_instances(InstanceIds=[instance_id])
    result: dict[str, Any] = found["Reservations"][0]["Instances"][0]
    return result


def state_of(ec2: Any, instance_id: str) -> str:
    return str(instance(ec2, instance_id)["State"]["Name"])


def require_test_instance(found: dict[str, Any]) -> None:
    name = found["InstanceId"]
    if _tags(found).get(TEST_TAG) != TEST_TAG_VALUE:
        raise LiveConfigError(f"instance {name} is not tagged {TEST_TAG}={TEST_TAG_VALUE}")
    state = found["State"]["Name"]
    if state != "running":
        raise LiveConfigError(f"instance {name} is {state}; it must be running to start with")


def tagged_instances(ec2: Any) -> list[str]:
    """Test instances that exist and are not being terminated."""
    found = ec2.describe_instances(
        Filters=[
            {"Name": f"tag:{TEST_TAG}", "Values": [TEST_TAG_VALUE]},
            {
                "Name": "instance-state-name",
                "Values": ["pending", "running", "stopping", "stopped"],
            },
        ]
    )
    return [i["InstanceId"] for r in found["Reservations"] for i in r["Instances"]]


def wait_for_state(ec2: Any, instance_id: str, wanted: str, timeout: float = 300) -> None:
    deadline = time.monotonic() + timeout
    while (state := state_of(ec2, instance_id)) != wanted:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"instance {instance_id} is {state}, not {wanted}")
        time.sleep(5)


def ensure_running(ec2: Any, instance_id: str) -> None:
    """Leave the instance as it was found, whatever happened in between."""
    if state_of(ec2, instance_id) in {"stopping", "stopped"}:
        wait_for_state(ec2, instance_id, "stopped")
        ec2.start_instances(InstanceIds=[instance_id])
    wait_for_state(ec2, instance_id, "running")


# --- FIS --------------------------------------------------------------------------------


def require_test_template(template: dict[str, Any]) -> None:
    """Accept only a template that stops tagged test instances and starts them again."""
    targets = template.get("targets") or {}
    actions = template.get("actions") or {}
    for name, target in targets.items():
        if (target.get("resourceTags") or {}).get(TEST_TAG) != TEST_TAG_VALUE:
            raise LiveConfigError(
                f"FIS target {name} is not limited to {TEST_TAG}={TEST_TAG_VALUE}"
            )
    for name, action in actions.items():
        restarts = (action.get("parameters") or {}).get("startInstancesAfterDuration")
        if action.get("actionId") != "aws:ec2:stop-instances" or not restarts:
            raise LiveConfigError(
                f"FIS action {name} is not aws:ec2:stop-instances with startInstancesAfterDuration"
            )
    if not targets or not actions:
        raise LiveConfigError("the FIS template has no targets or no actions")


def wait_for_event(
    sqs: Any,
    queue_url: str,
    experiment_id: str,
    status: str,
    *,
    timeout: float = 180,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Read the queue until FIS reports this experiment in ``status``.

    Events for other experiments stay on the queue. If the event never comes, the error
    shows what did arrive for this experiment, since AWS may have changed its shape.
    """
    deadline = clock() + timeout
    seen: list[dict[str, Any]] = []
    while clock() < deadline:
        answer = sqs.receive_message(QueueUrl=queue_url, WaitTimeSeconds=10, MaxNumberOfMessages=10)
        for message in answer.get("Messages", []):
            event: dict[str, Any] = json.loads(message["Body"])
            detail = event.get("detail") or {}
            if detail.get("experiment-id") != experiment_id:
                continue
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
            seen.append(detail)
            if (detail.get("new-state") or {}).get("status") == status:
                return event
    raise TimeoutError(f"no {status} event for {experiment_id} in {timeout:.0f}s; saw {seen}")


# --- a service that breaks ----------------------------------------------------------------


@contextlib.contextmanager
def failing_after_first_request() -> Iterator[str]:
    """Steady when Tremor first looks, broken from then on, so the run is refuted."""
    requests = 0

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal requests
            requests += 1
            self.send_response(200 if requests == 1 else 503)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()
