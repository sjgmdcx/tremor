"""``tremor config check`` on approvers and the console's sign-in."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor.configcheck import CheckReport, check_config, summary
from tremor.console.approvals import SIGNING_KEY_ENV
from tremor.console.signin import CLIENT_SECRET_ENV

from .signers import ALICE, CONSOLE, key_line

SIGN_IN = {
    "issuer": "https://idp.example",
    "clientId": "tremor",
    "url": "https://tremor.example",
}


def _check(tmp_path: Path, config: dict[str, Any], env: dict[str, str] | None = None) -> CheckReport:
    path = tmp_path / "tremor.yaml"
    path.write_text(yaml.safe_dump({"allowedContexts": ["kind-tremor"], **config}))
    path.chmod(0o600)
    return check_config(path, environ=env or {})


def _keys(report: CheckReport) -> list[str]:
    return [p.key for p in report.warnings]


def test_an_error_in_an_approver_names_its_place_in_the_file(tmp_path: Path) -> None:
    config = {"approvals": {"approvers": ["alice", {"name": "bob", "sshKey": "x"}]}}
    (error,) = _check(tmp_path, config).errors
    assert error.key == "approvals.approvers.1.sshKey"
    (error,) = _check(tmp_path, {"approvals": {"approvers": [7]}}).errors
    assert error.key == "approvals.approvers.0"
    assert "a name, or a mapping" in error.message


def test_approvers_by_name_only_are_not_a_warning_but_the_summary_says_so(tmp_path: Path) -> None:
    """Enough for tremor approve --by on a laptop. The in-cluster runner refuses them."""
    report = _check(tmp_path, {"approvals": {"approvers": ["alice"]}})
    assert report.passes(strict=True)
    assert report.config is not None
    assert "approvers: alice (name only); nobody can approve in the cluster" in summary(
        report.config
    )


def test_sign_in_approvers_need_the_consoles_key_and_sign_in(tmp_path: Path) -> None:
    approvals: dict[str, Any] = {"approvers": [{"name": "bob", "signIn": "bob@acme.example"}]}
    report = _check(tmp_path, {"approvals": approvals})
    assert "approvals.consoleKey" in _keys(report)
    assert "console.signIn" in _keys(report)


def test_the_consoles_credentials_are_listed(tmp_path: Path) -> None:
    approvals = {
        "approvers": [{"name": "bob", "signIn": "bob@acme.example"}],
        "consoleKey": key_line(CONSOLE),
    }
    config = {"approvals": approvals, "console": {"signIn": SIGN_IN}}
    report = _check(tmp_path, config, {SIGNING_KEY_ENV: "x"})
    assert {(e.name, e.present) for e in report.env} == {
        (CLIENT_SECRET_ENV, False),
        (SIGNING_KEY_ENV, True),
    }
    bad = {"console": {"signIn": {**SIGN_IN, "clientSecret": "x"}}}
    (error,) = _check(tmp_path, bad).errors
    assert CLIENT_SECRET_ENV in error.message


@pytest.mark.parametrize(
    ("four_eyes", "expected"),
    [
        (False, "approvers: alice (SSH key), bob (console sign-in), carol (name only)"),
        (
            True,
            "approvers: alice (SSH key), bob (console sign-in), carol (name only); "
            "two must sign",
        ),
    ],
)
def test_the_summary_says_how_each_approver_signs(
    tmp_path: Path, four_eyes: bool, expected: str
) -> None:
    approvals = {
        "approvers": [
            {"name": "alice", "sshKeys": [key_line(ALICE)]},
            {"name": "bob", "signIn": "bob@acme.example"},
            "carol",
        ],
        "consoleKey": key_line(CONSOLE),
        "fourEyes": four_eyes,
    }
    report = _check(tmp_path, {"approvals": approvals, "console": {"signIn": SIGN_IN}})
    assert report.config is not None
    lines = summary(report.config)
    assert expected in lines
    assert "console sign-in: https://idp.example, at https://tremor.example" in lines
