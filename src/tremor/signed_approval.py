"""Who really approved an experiment: the signatures on an ``ExperimentApproval``.

A name in ``approvedBy`` is only a claim. In the cluster it counts for nothing until a
signature backs it, in one of two ways:

- ``ssh``: the approver signed with their own SSH key, which the tool config lists.
- ``console``: the approver signed in to the console through the organisation's identity
  provider, and the console signed for them with its own key (``approvals.consoleKey``).

Both are SSH signatures over the same text, so there is one check. The run Job makes it
itself, just before injecting. The runner makes it too, only to say sooner what is wrong.

The signed text is JSON with sorted keys, no spaces and UTF-8 characters as they are:
``type``, ``approval`` (its name), ``experiment``, ``specHash``, ``approvedBy``,
``approvedAt``, ``note`` and ``onDemand`` (each left out when there is none), ``approver``,
``method`` and ``signedAt``. Times are UTC to the second, ending in ``Z``. The approval's name
is in it, so a signature cannot be copied to another approval to run the experiment again.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from tremor import sshsig
from tremor.resources import ApprovalSignature, ExperimentApproval, Method
from tremor.sensitivity import PUBLIC, level

if TYPE_CHECKING:
    from tremor.toolconfig import ApprovalSettings, Approver

#: What SSH signatures on approvals are made for (``ssh-keygen -n``).
NAMESPACE = "tremor-approval"
MESSAGE_TYPE = "tremor-approval/v1"
#: How far ahead of this clock a signature may be dated.
CLOCK_SKEW = timedelta(minutes=5)
__all__ = ["Method"]


class ApprovalRefusedError(Exception):
    """The approval does not prove that somebody allowed to approve did so."""


class ApprovalIncompleteError(ApprovalRefusedError):
    """Every signature is good, but the four-eyes rule needs one from somebody else."""


class Proof(BaseModel):
    """One approver whose signature was checked."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)

    approver: str = level(PUBLIC)
    method: Method = level(PUBLIC)
    signed_at: datetime = level(PUBLIC)
    #: The key that signed: the approver's own, or the console's.
    key_fingerprint: str = level(PUBLIC)


def timestamp(at: datetime) -> str:
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def message(
    approval: ExperimentApproval, *, approver: str, method: Method, signed_at: datetime
) -> bytes:
    """The exact bytes an approver signs."""
    spec = approval.spec
    body = {
        "type": MESSAGE_TYPE,
        "approval": approval.metadata.name,
        "experiment": spec.experiment,
        "specHash": spec.spec_hash,
        "approvedBy": spec.approved_by,
        "approvedAt": None if spec.approved_at is None else timestamp(spec.approved_at),
        "note": spec.note or None,
        "onDemand": None
        if spec.on_demand is None
        else {"maxRuns": spec.on_demand.max_runs, "until": timestamp(spec.on_demand.until)},
        "approver": approver,
        "method": method,
        "signedAt": timestamp(signed_at),
    }
    present = {k: v for k, v in body.items() if v is not None}
    return json.dumps(present, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def add_signature(
    doc: dict[str, Any],
    *,
    approver: str,
    method: Method,
    signed_at: datetime,
    signer: Callable[[bytes], str],
) -> dict[str, Any]:
    """The same approval with one more signature. ``signer`` turns bytes into an SSH one."""
    approval = ExperimentApproval.from_resource(doc)
    approver = approver.strip()
    if any(s.approver == approver for s in approval.spec.signatures):
        raise ValueError(f"{approver} has already signed {approval.metadata.name}")
    text = signer(message(approval, approver=approver, method=method, signed_at=signed_at))
    signed = copy.deepcopy(doc)
    signed["spec"].setdefault("signatures", []).append(
        {
            "approver": approver,
            "method": method,
            "signedAt": timestamp(signed_at),
            "signature": text,
        }
    )
    ExperimentApproval.from_resource(signed)
    return signed


def _keys_for(
    approver: Approver, signature: ApprovalSignature, settings: ApprovalSettings
) -> tuple[list[sshsig.PublicKey], str]:
    """The keys that may have made this signature, and what to say if none did."""
    if signature.method == "console":
        if settings.console_key is None:
            raise ApprovalRefusedError(
                "the console signed this approval, but approvals.consoleKey is not set in the "
                "tool config"
            )
        if approver.sign_in is None:
            raise ApprovalRefusedError(
                f"the console signed for {approver.name}, who has no signIn in "
                "approvals.approvers in the tool config"
            )
        key = sshsig.parse_public_key(settings.console_key)
        return [key], f"the console's key did not sign this approval for {approver.name}"
    if not approver.ssh_keys:
        raise ApprovalRefusedError(
            f"{approver.name} has no sshKeys in approvals.approvers in the tool config, so "
            "their signature cannot be checked"
        )
    keys = [sshsig.parse_public_key(line) for line in approver.ssh_keys]
    return keys, f"none of {approver.name}'s keys in the tool config signed this approval"


def _check_signature(
    approval: ExperimentApproval, signature: ApprovalSignature, settings: ApprovalSettings
) -> Proof:
    approver = settings.find(signature.approver)
    if approver is None:
        raise ApprovalRefusedError(
            f"{signature.approver!r} is not in approvals.approvers in the tool config"
        )
    keys, refusal = _keys_for(approver, signature, settings)
    signed = message(
        approval,
        approver=signature.approver,
        method=signature.method,
        signed_at=signature.signed_at,
    )
    problem = ""
    for key in keys:
        try:
            sshsig.verify(key, signature.signature, signed, NAMESPACE)
        except sshsig.SignatureError as exc:
            problem = str(exc)
            continue
        return Proof(
            approver=approver.name,
            method=signature.method,
            signed_at=signature.signed_at,
            key_fingerprint=key.fingerprint,
        )
    raise ApprovalRefusedError(f"{refusal}: {problem}")


def authenticate(
    approval: ExperimentApproval,
    settings: ApprovalSettings,
    *,
    now: datetime,
    standing: bool,
) -> list[Proof]:
    """Who approved, in the order they signed.

    Every signature must be good: one that is not refuses the approval, whatever the
    others say. ``standing`` is an approval of a schedule, which does not grow too old. One
    for on-demand runs lasts until the date signed in it instead.
    """
    limits = approval.spec.on_demand
    if limits is not None and standing:
        raise ApprovalRefusedError(
            f"{approval.spec.experiment!r} has a schedule, so it cannot be approved for "
            "on-demand runs as well; make a second experiment without the schedule"
        )
    if not approval.spec.signatures:
        raise ApprovalRefusedError(
            f"approval {approval.metadata.name!r} is not signed, so {approval.spec.approved_by!r} "
            "is only a claim. Sign it with tremor approve --as-resource --sign-with KEY"
        )
    proofs = [_check_signature(approval, s, settings) for s in approval.spec.signatures]
    for proof in proofs:
        if proof.signed_at > now + CLOCK_SKEW:
            raise ApprovalRefusedError(
                f"{proof.approver}'s signature is dated in the future ({proof.signed_at})"
            )
        age = now - proof.signed_at
        if not standing and limits is None and age > timedelta(hours=settings.valid_hours):
            raise ApprovalRefusedError(
                f"{proof.approver} signed on {timestamp(proof.signed_at)}, longer ago than "
                f"approvals.validHours ({settings.valid_hours}) allows; approve it again"
            )
    if limits is not None and now >= limits.until:
        raise ApprovalRefusedError(
            f"approval {approval.metadata.name!r} for on-demand runs ended on "
            f"{timestamp(limits.until)}"
        )
    people = {p.approver for p in proofs}
    named = settings.find(approval.spec.approved_by)
    if named is None or named.name not in people:
        raise ApprovalRefusedError(
            f"approvedBy names {approval.spec.approved_by!r}, who did not sign the approval"
        )
    if settings.four_eyes and len(people) < 2:
        raise ApprovalIncompleteError(
            f"signed by {named.name}; approvals.fourEyes needs a second approver to sign it too"
        )
    return proofs


def names(proofs: list[Proof]) -> str:
    """The approvers for a report's ``approvedBy``, each once."""
    return ", ".join(dict.fromkeys(p.approver for p in proofs))
