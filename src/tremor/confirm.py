"""Single-use confirmations for runs started by an agent.

A person creates a confirmation outside the agent's session, with ``tremor
confirm``. Tremor prints the token once and stores only its SHA-256 digest, the
file hash, the context and an expiry. The token is single-use and lasts ten
minutes by default. Tremor deletes the record when it is used.

This is a gate against an agent acting alone, not an identity check. Anyone who can
read the confirmation directory cannot use a token, because only the digest is
stored, but anyone who can write to it can create a confirmation. Keep that
directory outside the agent's writable paths.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from tremor.approval import file_hash
from tremor.schema import load_experiment

DEFAULT_TTL = timedelta(minutes=10)
TOKEN_BYTES = 32


class ConfirmError(Exception):
    """A confirmation is missing, expired, used, or does not match the run."""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _record_path(confirm_dir: Path | str, digest: str) -> Path:
    return Path(confirm_dir) / f"{digest}.json"


def create_confirmation(
    file: Path | str,
    context: str,
    confirm_dir: Path | str,
    *,
    now: datetime,
    ttl: timedelta = DEFAULT_TTL,
) -> str:
    """Create a single-use token for this file and context. Returns the token once."""
    if not context.strip():
        raise ConfirmError("a context is required")
    exp = load_experiment(file)
    directory = Path(confirm_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = secrets.token_urlsafe(TOKEN_BYTES)
    digest = _digest(token)
    record = {
        "experiment": exp.metadata.name,
        "fileHash": file_hash(file),
        "context": context,
        "expires": (now + ttl).isoformat(),
    }
    path = _record_path(directory, digest)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    return token


def consume_confirmation(
    token: str,
    file: Path | str,
    context: str,
    confirm_dir: Path | str,
    *,
    now: datetime,
) -> None:
    """Check the token against this file and context, then delete it so it cannot be reused."""
    if not token or len(token) > 200:
        raise ConfirmError("confirmation token is missing or malformed")
    path = _record_path(confirm_dir, _digest(token))
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfirmError("confirmation token is not valid or was already used") from exc
    if record.get("context") != context:
        raise ConfirmError("confirmation was made for a different context")
    if record.get("fileHash") != file_hash(file):
        raise ConfirmError("confirmation was made for different file bytes")
    if datetime.fromisoformat(record["expires"]) <= now:
        path.unlink(missing_ok=True)
        raise ConfirmError("confirmation token has expired")
    path.unlink(missing_ok=True)
