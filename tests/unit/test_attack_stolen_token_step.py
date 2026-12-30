"""The stolen-token-replay step: a throwaway workload pod, a token bound to it, one
read-only call sent from elsewhere, then the pod is always deleted."""

from __future__ import annotations

import json
from typing import Any

from tremor.attack_executor import (
    STEP_CATALOGUE,
    STOLEN_TOKEN_POD,
    run_steps,
    workload_pod,
)
from tremor.attack_guard import Probe
from tremor.attack_setup import WORKLOAD_SA

GROUP = "tremor.example.github.io"
DECOY_LABELS = {f"{GROUP}/attack-range": "decoys"}
PROBES = [
    Probe("this machine (SSH)", "10.0.2.2", 22, "unreachable"),
    Probe("the internet", "1.1.1.1", 443, "unreachable"),
]
CONTROL = [
    Probe("this machine (SSH)", "10.0.2.2", 22, "reachable"),
    Probe("the internet", "1.1.1.1", 443, "reachable"),
]
POD_PATH = "/api/v1/namespaces/range/pods"
ONE_POD_PATH = f"{POD_PATH}/{STOLEN_TOKEN_POD}"
CONFIGMAPS_PATH = "/api/v1/namespaces/range/configmaps"
POD_UID = "11111111-2222-3333-4444-555555555555"


class FakeRunner:
    """Answers the runner's own pod create/delete requests only."""

    def __init__(self, *, create: int = 201, delete: int = 200, uid: str = POD_UID) -> None:
        self.create = create
        self.delete = delete
        self.uid = uid
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def send(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        self.calls.append((method, path, body))
        if method == "POST" and path == POD_PATH:
            text = json.dumps({"metadata": {"name": STOLEN_TOKEN_POD, "uid": self.uid}})
            return self.create, text
        if method == "DELETE" and path == ONE_POD_PATH:
            return self.delete, ""
        return 404, ""


class FakeMint:
    """Stands in for the runner minting a token bound to the pod and building a transport."""

    def __init__(self, *, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.minted_for: list[tuple[str, str]] = []
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(self, pod_name: str, pod_uid: str) -> Any:
        self.minted_for.append((pod_name, pod_uid))

        def send(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
            if self.error is not None:
                raise self.error
            self.calls.append((method, path, body))
            return self.status, ""

        return send


def _run(runner: FakeRunner, mint: FakeMint | None) -> Any:
    return run_steps(
        FakeRunner().send,  # the run's own decoy identity; must never be used by this step
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["stolen-token-replay"],
        runner_send=runner.send,
        mint_stolen_token=mint,
        pause=lambda _seconds: None,
    )


def test_the_step_is_marked_as_a_throwaway_write_not_a_dry_run() -> None:
    spec = STEP_CATALOGUE["stolen-token-replay"]
    assert spec.supported
    assert spec.throwaway


def test_the_pod_runs_as_the_workload_account_with_no_token_of_its_own() -> None:
    pod = workload_pod("range")
    assert pod["metadata"] == {"name": STOLEN_TOKEN_POD, "namespace": "range"}
    spec = pod["spec"]
    assert spec["serviceAccountName"] == WORKLOAD_SA
    assert spec["automountServiceAccountToken"] is False
    assert "hostPID" not in spec
    assert "hostNetwork" not in spec
    (container,) = spec["containers"]
    assert container["securityContext"]["privileged"] is False
    assert container["securityContext"]["allowPrivilegeEscalation"] is False


def test_the_runner_creates_the_pod_mints_a_bound_token_and_always_deletes_it() -> None:
    runner = FakeRunner()
    mint = FakeMint()
    result = _run(runner, mint)
    assert [(m, p) for m, p, _b in runner.calls] == [
        ("POST", POD_PATH),
        ("DELETE", ONE_POD_PATH),
    ]
    assert mint.minted_for == [(STOLEN_TOKEN_POD, POD_UID)]
    assert mint.calls == [("GET", CONFIGMAPS_PATH, None)]
    (step,) = result.steps
    assert (step.step, step.status, step.outcome) == ("stolen-token-replay", 200, "allowed")


def test_the_call_is_never_sent_through_the_runs_own_decoy_identity() -> None:
    decoy = FakeRunner()
    runner = FakeRunner()
    mint = FakeMint()
    run_steps(
        decoy.send,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["stolen-token-replay"],
        runner_send=runner.send,
        mint_stolen_token=mint,
        pause=lambda _seconds: None,
    )
    assert decoy.calls == []


def test_the_step_is_recorded_under_the_workload_account_not_the_decoy() -> None:
    result = _run(FakeRunner(), FakeMint())
    step = result.steps[0]
    assert step.account == f"account system:serviceaccount:range:{WORKLOAD_SA}"
    record = result.to_record()
    assert record["steps"][0]["sourceAccount"] == step.account


def test_is_skipped_without_runner_send_or_mint_stolen_token() -> None:
    result = run_steps(
        FakeRunner().send,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["stolen-token-replay"],
    )
    assert result.steps == []
    assert result.skipped == ["stolen-token-replay"]

    result = run_steps(
        FakeRunner().send,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["stolen-token-replay"],
        runner_send=FakeRunner().send,
    )
    assert result.steps == []
    assert result.skipped == ["stolen-token-replay"]


def test_a_refused_create_runs_nothing_further_and_says_so() -> None:
    runner = FakeRunner(create=403)
    mint = FakeMint()
    result = _run(runner, mint)
    assert [m for m, _p, _b in runner.calls] == ["POST"]
    assert mint.minted_for == []
    (step,) = result.steps
    assert (step.status, step.outcome) == (403, "refused")


def test_a_failed_mint_or_call_is_an_error_and_the_pod_is_still_deleted() -> None:
    runner = FakeRunner()
    mint = FakeMint(error=RuntimeError("connection reset by cluster.example"))
    result = _run(runner, mint)
    assert runner.calls[-1] == ("DELETE", ONE_POD_PATH, None)
    (step,) = result.steps
    assert step.outcome == "error"
    assert "connection reset" not in str(result.to_record())
    assert "mint or call failed: RuntimeError in send:" in step.detail


def test_a_failed_delete_is_reported_so_a_leftover_pod_is_not_hidden() -> None:
    runner = FakeRunner(delete=500)
    result = _run(runner, FakeMint())
    (step,) = result.steps
    assert "cleanup 500" in step.detail
