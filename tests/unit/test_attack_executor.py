"""The attack-step executor: built-in steps only, dry-run writes only, guards first."""

from __future__ import annotations

import pytest

from tremor.attack_executor import (
    STEP_CATALOGUE,
    AttackRun,
    run_steps,
)
from tremor.attack_guard import GuardError
from tremor.schema import ATTACK_STEPS

GROUP = "tremor.example.github.io"
DECOY_LABELS = {f"{GROUP}/attack-range": "decoys"}
PROBES = [("this machine (SSH)", False), ("the internet", False)]


class FakeApi:
    """Records every request and answers with a canned status."""

    def __init__(self, status: int = 403) -> None:
        self.status = status
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, method: str, path: str, body: dict | None) -> tuple[int, str]:
        self.calls.append((method, path, body))
        return self.status, ""


def test_catalogue_has_every_step_the_schema_names() -> None:
    assert set(STEP_CATALOGUE) == set(ATTACK_STEPS)


def test_every_write_is_a_dry_run_so_nothing_is_created() -> None:
    for name, spec in STEP_CATALOGUE.items():
        if spec.supported and spec.method != "GET":
            assert "dryRun=All" in spec.path or spec.read_only, name


def test_run_refuses_before_any_request_when_isolation_is_not_shown() -> None:
    api = FakeApi()
    with pytest.raises(GuardError):
        run_steps(api, "range", DECOY_LABELS, api_group=GROUP, probes=[])
    assert api.calls == []


def test_run_refuses_when_a_target_is_reachable() -> None:
    api = FakeApi()
    probes = [("the internet", True)]
    with pytest.raises(GuardError):
        run_steps(api, "range", DECOY_LABELS, api_group=GROUP, probes=probes)
    assert api.calls == []


def test_run_refuses_a_namespace_without_the_decoy_label() -> None:
    api = FakeApi()
    with pytest.raises(GuardError):
        run_steps(api, "range", {}, api_group=GROUP, probes=PROBES)
    assert api.calls == []


def test_run_refuses_a_protected_namespace_even_when_labelled() -> None:
    api = FakeApi()
    with pytest.raises(GuardError):
        run_steps(api, "kube-system", DECOY_LABELS, api_group=GROUP, probes=PROBES)
    assert api.calls == []


def test_each_step_is_recorded_with_its_outcome() -> None:
    api = FakeApi(status=403)
    result = run_steps(api, "range", DECOY_LABELS, api_group=GROUP, probes=PROBES)
    assert isinstance(result, AttackRun)
    assert [s.step for s in result.steps] == [s for s in ATTACK_STEPS if s not in result.skipped]
    assert all(s.outcome in {"allowed", "refused", "error"} for s in result.steps)
    assert all(s.outcome == "refused" for s in result.steps if s.status == 403)


def test_allowed_and_error_outcomes_are_distinguished() -> None:
    api = FakeApi(status=200)
    result = run_steps(api, "range", DECOY_LABELS, api_group=GROUP, probes=PROBES)
    assert {s.outcome for s in result.steps} == {"allowed"}
    api = FakeApi(status=500)
    result = run_steps(api, "range", DECOY_LABELS, api_group=GROUP, probes=PROBES)
    assert {s.outcome for s in result.steps} == {"error"}


def test_paths_stay_in_the_decoy_namespace() -> None:
    api = FakeApi()
    run_steps(api, "range", DECOY_LABELS, api_group=GROUP, probes=PROBES)
    for _method, path, body in api.calls:
        # The permissions review is cluster-scoped, so its namespace is in the body instead.
        in_path = "/namespaces/range" in path
        in_body = body is not None and "range" in str(body)
        assert in_path or in_body, path


def test_shell_in_pod_is_skipped_and_said_so() -> None:
    # exec cannot be dry-run, so the executor does not send it until it can be made safe.
    api = FakeApi()
    result = run_steps(api, "range", DECOY_LABELS, api_group=GROUP, probes=PROBES)
    assert "shell-in-pod" in result.skipped
    assert all("exec" not in path for _m, path, _b in api.calls)
