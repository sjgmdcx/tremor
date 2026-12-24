"""People with SSH keys, and approvals they have signed."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tremor import sshsig
from tremor.resources import approval_manifest
from tremor.signed_approval import NAMESPACE, Method, add_signature

ALICE = Ed25519PrivateKey.from_private_bytes(b"a" * 32)
BOB = Ed25519PrivateKey.from_private_bytes(b"b" * 32)
MALLORY = Ed25519PrivateKey.from_private_bytes(b"m" * 32)
CONSOLE = Ed25519PrivateKey.from_private_bytes(b"c" * 32)
KEYS = {"alice": ALICE, "bob": BOB, "mallory": MALLORY}


def key_line(key: Ed25519PrivateKey) -> str:
    import base64

    public = sshsig.public_key_of(key)
    return f"{public.key_type} {base64.b64encode(public.blob).decode()}"


def approver(name: str) -> dict[str, Any]:
    return {"name": name, "sshKeys": [key_line(KEYS[name])]}


#: The tool config's approvals section with alice and bob on the list.
APPROVALS: dict[str, Any] = {"approvers": [approver("alice"), approver("bob")]}


def approvals_yaml(**extra: Any) -> str:
    """The same section as text, to start or end a tool config file with."""
    return yaml.safe_dump({"approvals": {**APPROVALS, **extra}})


def sign(
    doc: dict[str, Any],
    by: str,
    *,
    key: Ed25519PrivateKey | None = None,
    at: datetime | None = None,
    method: Method = "ssh",
) -> dict[str, Any]:
    signer = key or KEYS[by]
    return add_signature(
        doc,
        approver=by,
        method=method,
        signed_at=at or datetime.now(timezone.utc),
        signer=lambda message: sshsig.sign(signer, message, NAMESPACE),
    )


def signed_approval(
    manifest: dict[str, Any],
    name: str,
    *by: str,
    namespace: str | None = None,
    at: datetime | None = None,
    on_demand: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An approval of ``manifest`` signed by each person in turn (alice if none is named)."""
    people = by or ("alice",)
    at = at or datetime.now(timezone.utc)
    doc = approval_manifest(
        manifest,
        approval_name=name,
        approved_by=people[0],
        namespace=namespace,
        approved_at=at,
        on_demand=on_demand,
    )
    for person in people:
        doc = sign(doc, person, at=at)
    return doc
