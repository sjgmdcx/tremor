"""The opt-in gate shared by the live platform and vendor suites, checked offline."""

from __future__ import annotations

import subprocess
import sys

import pytest

from tests.live.gate import SUITES, SUITES_VAR, LiveConfigError, settings, skip_reason


def _env(name: str) -> dict[str, str]:
    return {SUITES_VAR: name, **{var: "x" for var in SUITES[name].required}}


@pytest.mark.parametrize("name", sorted(SUITES))
def test_a_suite_is_skipped_until_it_is_named(name: str) -> None:
    without = {k: v for k, v in _env(name).items() if k != SUITES_VAR}

    reason = skip_reason(without, name)

    assert reason is not None
    assert SUITES_VAR in reason
    assert name in reason


@pytest.mark.parametrize("name", sorted(SUITES))
def test_naming_a_suite_enables_that_one_only(name: str) -> None:
    env = _env(name)

    assert [s for s in SUITES if skip_reason(env, s) is None] == [name]


def test_several_suites_can_be_named() -> None:
    env = {SUITES_VAR: " eks, fis "}

    assert {s for s in SUITES if skip_reason(env, s) is None} == {"eks", "fis"}


@pytest.mark.parametrize("ci", [{"GITHUB_ACTIONS": "true"}, {"CI": "true"}, {"CI": "1"}])
@pytest.mark.parametrize("name", sorted(SUITES))
def test_no_suite_runs_in_ci_even_when_named(name: str, ci: dict[str, str]) -> None:
    reason = skip_reason({**_env(name), **ci}, name)

    assert reason is not None
    assert "never run in CI" in reason


@pytest.mark.parametrize("value", ["all", "*", "1", "eks,typo"])
def test_an_unknown_suite_name_is_an_error_not_a_silent_skip(value: str) -> None:
    with pytest.raises(LiveConfigError, match="unknown"):
        skip_reason({SUITES_VAR: value}, "eks")


def test_a_named_suite_with_a_missing_setting_is_an_error() -> None:
    env = _env("fis")
    missing = SUITES["fis"].required[0]
    del env[missing]

    with pytest.raises(LiveConfigError, match=missing):
        settings(env, "fis")


def test_an_empty_setting_counts_as_missing() -> None:
    env = {**_env("eks"), SUITES["eks"].required[0]: "  "}

    with pytest.raises(LiveConfigError):
        settings(env, "eks")


def test_settings_hold_required_and_optional_values() -> None:
    env = {**_env("eks"), "TREMOR_LIVE_EKS_NODE": " ip-10-0-0-1 "}

    values = settings(env, "eks")

    assert values["TREMOR_LIVE_EKS_CONTEXT"] == "x"
    assert values.get("TREMOR_LIVE_EKS_NODE") == "ip-10-0-0-1"
    assert "TREMOR_LIVE_EKS_NODE" not in settings(_env("eks"), "eks")


def test_the_missing_setting_error_never_prints_a_value() -> None:
    env = {SUITES_VAR: "komodor", "TREMOR_KOMODOR_API_KEY": "hunter2"}

    with pytest.raises(LiveConfigError) as caught:
        settings(env, "komodor")

    assert "hunter2" not in str(caught.value)


def test_every_suite_says_what_it_costs_and_has_a_registered_marker(
    pytestconfig: pytest.Config,
) -> None:
    registered = {line.split(":")[0] for line in pytestconfig.getini("markers")}

    for suite in SUITES.values():
        assert suite.cost
        assert suite.marker in registered


def test_every_live_test_is_skipped_by_default() -> None:
    """What public CI does: collect the live tests and run none of them."""
    import os

    env = {k: v for k, v in os.environ.items() if not k.startswith("TREMOR_")}
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "tests/live", "-q", "-p", "no:cacheprovider"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    last = done.stdout.strip().splitlines()[-1]
    assert done.returncode == 0, done.stdout + done.stderr
    assert "skipped" in last
    assert "passed" not in last
    assert "failed" not in last
