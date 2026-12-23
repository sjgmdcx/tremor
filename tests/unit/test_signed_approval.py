"""Who really approved: signatures on an ExperimentApproval against the approvers list."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor import signed_approval, sshsig
from tremor.resources import ExperimentApproval, approval_manifest, to_manifest
from tremor.signed_approval import (
    ApprovalIncompleteError,
    ApprovalRefusedError,
    Proof,
    authenticate,
)
from tremor.toolconfig import ApprovalSettings

from .signers import ALICE, APPROVALS, CONSOLE, MALLORY, approver, key_line, sign, signed_approval

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def manifest(valid_yaml: str) -> dict[str, Any]:
    return to_manifest(yaml.safe_load(valid_yaml))


@pytest.fixture
def approval(manifest: dict[str, Any]) -> dict[str, Any]:
    return signed_approval(manifest, "run-1", at=NOW)


def _settings(**extra: Any) -> ApprovalSettings:
    return ApprovalSettings.model_validate({**APPROVALS, **extra})


def _check(
    doc: dict[str, Any],
    settings: ApprovalSettings | None = None,
    *,
    now: datetime = NOW,
    standing: bool = False,
) -> list[Proof]:
    parsed = ExperimentApproval.from_resource(doc)
    return authenticate(parsed, settings or _settings(), now=now, standing=standing)


def test_a_listed_approver_with_their_own_key_is_accepted(approval: dict[str, Any]) -> None:
    (proof,) = _check(approval)
    assert proof.approver == "alice"
    assert proof.method == "ssh"
    assert proof.key_fingerprint == sshsig.public_key_of(ALICE).fingerprint
    assert proof.signed_at == NOW


def test_a_name_alone_is_refused(manifest: dict[str, Any]) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="alice", approved_at=NOW)
    with pytest.raises(ApprovalRefusedError, match="not signed"):
        _check(doc)


def test_a_signature_by_someone_else_is_refused(manifest: dict[str, Any]) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="alice", approved_at=NOW)
    doc = sign(doc, "alice", key=MALLORY, at=NOW)
    with pytest.raises(ApprovalRefusedError, match="none of alice's keys"):
        _check(doc)


def test_an_approver_off_the_list_is_refused(manifest: dict[str, Any]) -> None:
    doc = signed_approval(manifest, "run-1", "mallory", at=NOW)
    with pytest.raises(ApprovalRefusedError, match="not in approvals.approvers"):
        _check(doc)


def test_an_empty_list_lets_nobody_approve(approval: dict[str, Any]) -> None:
    with pytest.raises(ApprovalRefusedError, match="not in approvals.approvers"):
        _check(approval, ApprovalSettings())


def test_an_approver_listed_by_name_only_cannot_sign(approval: dict[str, Any]) -> None:
    with pytest.raises(ApprovalRefusedError, match="no sshKeys"):
        _check(approval, ApprovalSettings.model_validate({"approvers": ["alice"]}))


@pytest.mark.parametrize(
    "change",
    [
        {"experiment": "another"},
        {"specHash": "sha256:" + "0" * 64},
        {"approvedAt": "2026-12-23T11:59:59Z"},
        {"note": "looks fine"},
    ],
    ids=lambda c: next(iter(c)),
)
def test_every_field_is_covered_by_the_signature(
    approval: dict[str, Any], change: dict[str, str]
) -> None:
    approval["spec"].update(change)
    with pytest.raises(ApprovalRefusedError, match="none of alice's keys"):
        _check(approval)


def test_a_signed_approval_cannot_be_copied_under_another_name(approval: dict[str, Any]) -> None:
    """Otherwise anyone who may create approvals could run it again and again."""
    approval["metadata"]["name"] = "run-2"
    with pytest.raises(ApprovalRefusedError, match="none of alice's keys"):
        _check(approval)


def test_the_time_and_method_of_a_signature_are_covered(approval: dict[str, Any]) -> None:
    for key, value in (("signedAt", "2026-12-23T11:00:00Z"), ("approver", "bob")):
        changed = copy.deepcopy(approval)
        changed["spec"]["signatures"][0][key] = value
        with pytest.raises(ApprovalRefusedError):
            _check(changed)


def test_approved_by_must_be_one_of_the_signers(manifest: dict[str, Any]) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="carol", approved_at=NOW)
    with pytest.raises(ApprovalRefusedError, match="carol"):
        _check(sign(doc, "alice", at=NOW))


def test_a_time_written_another_way_is_the_same_approval(approval: dict[str, Any]) -> None:
    approval["spec"]["approvedAt"] = "2026-12-23T12:00:00+00:00"
    assert _check(approval)


# --- age -------------------------------------------------------------------------------


def test_an_old_approval_is_refused(approval: dict[str, Any]) -> None:
    settings = _settings(validHours=24)
    assert _check(approval, settings, now=NOW + timedelta(hours=23))
    with pytest.raises(ApprovalRefusedError, match="validHours"):
        _check(approval, settings, now=NOW + timedelta(hours=25))


def test_a_standing_approval_does_not_age(approval: dict[str, Any]) -> None:
    assert _check(approval, _settings(validHours=1), now=NOW + timedelta(days=90), standing=True)


def test_a_signature_from_the_future_is_refused(approval: dict[str, Any]) -> None:
    assert _check(approval, now=NOW - timedelta(minutes=4))
    with pytest.raises(ApprovalRefusedError, match="future"):
        _check(approval, now=NOW - timedelta(minutes=6))


# --- four eyes ---------------------------------------------------------------------------


def test_four_eyes_waits_for_a_second_person(manifest: dict[str, Any]) -> None:
    settings = _settings(fourEyes=True)
    doc = signed_approval(manifest, "run-1", at=NOW)
    with pytest.raises(ApprovalIncompleteError, match="second approver"):
        _check(doc, settings)
    proofs = _check(sign(doc, "bob", at=NOW + timedelta(minutes=1)), settings)
    assert [p.approver for p in proofs] == ["alice", "bob"]


def test_one_person_is_not_two(manifest: dict[str, Any]) -> None:
    """Names match without regard to case, so another spelling is still alice."""
    doc = sign(signed_approval(manifest, "run-1", at=NOW), "Alice", key=ALICE, at=NOW)
    with pytest.raises(ApprovalIncompleteError):
        _check(doc, _settings(fourEyes=True))


def test_a_bad_second_signature_spoils_the_approval(manifest: dict[str, Any]) -> None:
    doc = sign(signed_approval(manifest, "run-1", at=NOW), "bob", key=MALLORY, at=NOW)
    with pytest.raises(ApprovalRefusedError, match="bob"):
        _check(doc)


def test_the_same_person_cannot_sign_twice(approval: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="already signed"):
        sign(approval, "alice", at=NOW)


# --- signed by the console for someone who signed in ----------------------------------------


def _signed_in(**extra: Any) -> ApprovalSettings:
    return ApprovalSettings.model_validate(
        {
            "approvers": [{"name": "alice", "signIn": "alice@example.com"}, approver("bob")],
            "consoleKey": key_line(CONSOLE),
            **extra,
        }
    )


def test_the_console_signs_for_a_person_who_signed_in(manifest: dict[str, Any]) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="alice", approved_at=NOW)
    (proof,) = _check(sign(doc, "alice", key=CONSOLE, method="console", at=NOW), _signed_in())
    assert (proof.approver, proof.method) == ("alice", "console")


def test_the_console_cannot_sign_for_someone_without_a_sign_in(manifest: dict[str, Any]) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="bob", approved_at=NOW)
    with pytest.raises(ApprovalRefusedError, match="no signIn"):
        _check(sign(doc, "bob", key=CONSOLE, method="console", at=NOW), _signed_in())


def test_the_console_key_does_not_pass_as_a_persons_own(manifest: dict[str, Any]) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="bob", approved_at=NOW)
    with pytest.raises(ApprovalRefusedError, match="none of bob's keys"):
        _check(sign(doc, "bob", key=CONSOLE, at=NOW), _signed_in())


def test_console_signatures_need_a_console_key_in_the_config(manifest: dict[str, Any]) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="alice", approved_at=NOW)
    doc = sign(doc, "alice", key=CONSOLE, method="console", at=NOW)
    settings = ApprovalSettings.model_validate(
        {"approvers": [{"name": "alice", "signIn": "alice@example.com"}]}
    )
    with pytest.raises(ApprovalRefusedError, match="consoleKey"):
        _check(doc, settings)


# --- what is signed -------------------------------------------------------------------------


def test_the_signed_text_is_fixed(manifest: dict[str, Any]) -> None:
    """Another implementation has to build the same bytes, so a change here breaks approvals."""
    doc = approval_manifest(
        manifest, approval_name="run-1", approved_by="Zoë", approved_at=NOW, note='a "b" <c>'
    )
    parsed = ExperimentApproval.from_resource(doc)
    message = signed_approval.message(parsed, approver="Zoë", method="ssh", signed_at=NOW)
    assert message.decode() == (
        '{"approval":"run-1","approvedAt":"2026-12-23T12:00:00Z","approvedBy":"Zoë",'
        '"approver":"Zoë","experiment":"demo-survives-pod-loss","method":"ssh",'
        '"note":"a \\"b\\" <c>","signedAt":"2026-12-23T12:00:00Z",'
        f'"specHash":"{doc["spec"]["specHash"]}","type":"tremor-approval/v1"}}'
    )


# --- the config section ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("section", "why"),
    [
        ({"approvers": [{"name": "alice", "sshKeys": ["nonsense"]}]}, "not an SSH public key"),
        ({"approvers": [approver("alice"), {**approver("alice"), "name": "al"}]}, "one approver"),
        ({"approvers": [approver("alice"), "ALICE"]}, "listed twice"),
        (
            {"approvers": [{"name": n, "signIn": s} for n, s in (("a", "x@y"), ("b", "X@y"))]},
            "one approver",
        ),
        ({"approvers": [approver("alice")], "fourEyes": True}, "two approvers"),
        ({"approvers": [approver("alice")], "consoleKey": key_line(ALICE)}, "consoleKey"),
        ({"validHours": 0}, "validHours"),
    ],
)
def test_config_that_could_not_work_is_refused(section: dict[str, Any], why: str) -> None:
    with pytest.raises(ValidationError, match=why):
        ApprovalSettings.model_validate(section)


def test_names_alone_still_work_for_local_approvals() -> None:
    settings = ApprovalSettings.model_validate({"approvers": ["alice", approver("bob")]})
    assert settings.names() == ["alice", "bob"]
    assert settings.allows("BOB")
