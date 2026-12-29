"""Kind proof for feature C: the applied setup gives each identity only its own rights.

Needs TREMOR_KIND_ATTACK=1 on a cluster with an enforcing network plugin. The probe account
must have no rights at all, the decoy account may read pods but not secrets, and the policy
must exist in the namespace.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator

import pytest

from tremor.attack_setup import DECOY_SA, PROBE_SA, dry_run_name, setup_plan
from tremor.decoy_setup import apply_setup

pytestmark = pytest.mark.skipif(
    os.environ.get("TREMOR_KIND_ATTACK") != "1",
    reason="set TREMOR_KIND_ATTACK=1 on a cluster with an enforcing network plugin",
)

NAMESPACE = "decoy-setup"


def _kubectl(*args: str, data: str | None = None, check: bool = True) -> str:
    result = subprocess.run(  # noqa: S603
        ["kubectl", *args],  # noqa: S607
        input=data,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _apply(obj: dict[str, object]) -> None:
    _kubectl("apply", "-f", "-", data=json.dumps(obj))


@pytest.fixture(scope="module")
def applied() -> Iterator[None]:
    _kubectl("create", "namespace", NAMESPACE)
    count = apply_setup(setup_plan(NAMESPACE), _apply)
    assert count == len(setup_plan(NAMESPACE))
    yield
    # The admission policy and its binding are cluster-scoped, so the namespace alone is not enough.
    for args in (
        ["delete", "validatingadmissionpolicybinding", dry_run_name(NAMESPACE)],
        ["delete", "validatingadmissionpolicy", dry_run_name(NAMESPACE)],
        ["delete", "namespace", NAMESPACE, "--wait=false"],
    ):
        subprocess.run(  # noqa: S603
            ["kubectl", *args],  # noqa: S607
            check=False,
            capture_output=True,
        )


def _can(account: str, verb: str, resource: str) -> bool:
    answer = _kubectl(
        "auth",
        "can-i",
        verb,
        resource,
        "-n",
        NAMESPACE,
        f"--as=system:serviceaccount:{NAMESPACE}:{account}",
        check=False,
    )
    return answer == "yes"


def test_the_policy_is_applied_to_the_namespace(applied: None) -> None:
    assert _kubectl("-n", NAMESPACE, "get", "networkpolicy", "tremor-deny-all-egress", "-o", "name")


def test_the_probe_account_has_no_rights_and_no_token(applied: None) -> None:
    automount = _kubectl(
        "-n", NAMESPACE, "get", "sa", PROBE_SA, "-o", "jsonpath={.automountServiceAccountToken}"
    )
    assert automount == "false"
    assert not _can(PROBE_SA, "list", "pods")
    assert not _can(PROBE_SA, "list", "secrets")


def test_the_decoy_account_reads_pods_but_not_secrets(applied: None) -> None:
    assert _can(DECOY_SA, "list", "pods")
    assert not _can(DECOY_SA, "list", "secrets")
