"""Kind proof for the decoy web target: only the attacker pod reaches it, and it reaches only it.

Needs TREMOR_KIND_ATTACK=1 on a cluster with an enforcing network plugin, and
TREMOR_KIND_RUNNER_IMAGE set to a runner image that has Python and Tremor installed. The probe
pod runs a plain busybox web server on port 8081, so a reachable service that is not the
target shows that the egress rule is narrow, not just that the target is up.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator

import pytest

from tremor.apigroup import api_group
from tremor.attack_executor import SHELL_IMAGE
from tremor.attack_setup import PROBE_SA, probe_pod, setup_plan
from tremor.decoy_setup import apply_setup
from tremor.decoy_web import WEB_PORT, WEB_TARGET_NAME, attacker_labels, web_target_plan

pytestmark = pytest.mark.skipif(
    os.environ.get("TREMOR_KIND_ATTACK") != "1" or not os.environ.get("TREMOR_KIND_RUNNER_IMAGE"),
    reason="set TREMOR_KIND_ATTACK=1 and TREMOR_KIND_RUNNER_IMAGE on an enforcing cluster",
)

NAMESPACE = "decoy-web-kind"
ATTACKER = "attacker"
BYSTANDER = "bystander-web"
OTHER_PORT = 8081


def _kubectl(*args: str, data: str | None = None, check: bool = True) -> str:
    result = subprocess.run(  # noqa: S603
        ["kubectl", *args],  # noqa: S607
        input=data,
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _apply(obj: dict[str, object]) -> None:
    _kubectl("apply", "-f", "-", data=json.dumps(obj))


def _pod(name: str, command: list[str], labels: dict[str, str] | None = None) -> dict[str, object]:
    pod = probe_pod(
        NAMESPACE, name=name, image=SHELL_IMAGE, command=command, service_account=PROBE_SA
    )
    if labels:
        pod["metadata"]["labels"] = labels
    return pod


def _fetch(pod: str, url: str) -> bool:
    """True when the pod gets an answer from ``url`` within five seconds."""
    result = subprocess.run(  # noqa: S603
        ["kubectl", "-n", NAMESPACE, "exec", pod, "--", "wget", "-q", "-T", "5", "-O", "-", url],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return result.returncode == 0


@pytest.fixture(scope="module")
def range_up() -> Iterator[str]:
    group = api_group()
    image = os.environ["TREMOR_KIND_RUNNER_IMAGE"]
    plan = setup_plan(
        NAMESPACE, api_group=group, extra=web_target_plan(NAMESPACE, api_group=group, image=image)
    )
    apply_setup(plan, _apply)
    _kubectl(
        "-n", NAMESPACE, "wait", "--for=condition=Ready", f"pod/{WEB_TARGET_NAME}", "--timeout=240s"
    )
    target_ip = _kubectl(
        "-n", NAMESPACE, "get", "pod", WEB_TARGET_NAME, "-o", "jsonpath={.status.podIP}"
    )

    _apply(_pod(ATTACKER, ["sleep", "600"], attacker_labels(group)))
    _apply(_pod(BYSTANDER, ["httpd", "-f", "-p", str(OTHER_PORT), "-h", "/tmp"]))  # noqa: S108
    for name in (ATTACKER, BYSTANDER):
        _kubectl("-n", NAMESPACE, "wait", "--for=condition=Ready", f"pod/{name}", "--timeout=240s")
    yield target_ip
    _kubectl("delete", "namespace", NAMESPACE, "--wait=false", check=False)
    for kind, name in (
        ("validatingadmissionpolicybinding", f"tremor-dry-run-{NAMESPACE}"),
        ("validatingadmissionpolicy", f"tremor-dry-run-{NAMESPACE}"),
    ):
        _kubectl("delete", kind, name, check=False)


def test_the_attacker_pod_reads_the_target_page(range_up: str) -> None:
    assert _fetch(ATTACKER, f"http://{range_up}:{WEB_PORT}/")


def test_a_pod_without_the_attacker_label_cannot_reach_the_target(range_up: str) -> None:
    # The bystander carries no attacker label, so the target's ingress rule must refuse it.
    assert not _fetch(BYSTANDER, f"http://{range_up}:{WEB_PORT}/")


def test_the_attacker_cannot_reach_anything_but_the_target(range_up: str) -> None:
    bystander_ip = _kubectl(
        "-n", NAMESPACE, "get", "pod", BYSTANDER, "-o", "jsonpath={.status.podIP}"
    )
    assert _fetch(ATTACKER, f"http://{range_up}:{WEB_PORT}/")
    assert not _fetch(ATTACKER, f"http://{bystander_ip}:{OTHER_PORT}/")
