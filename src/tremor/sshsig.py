"""SSH signatures, as ``ssh-keygen -Y sign`` writes them.

The format is OpenSSH's PROTOCOL.sshsig. Checking is done here and not by calling
``ssh-keygen``, because the runner image has no shell tools. The cryptography is the
``cryptography`` package's; this module only takes the format apart.

A signature names the *namespace* it was made for, so one made for a git commit never
counts as something else.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

_MAGIC = b"SSHSIG"
_VERSION = 1
_BEGIN = "-----BEGIN SSH SIGNATURE-----"
_END = "-----END SSH SIGNATURE-----"
_DIGESTS = {"sha256": hashlib.sha256, "sha512": hashlib.sha512}
_ECDSA: dict[str, hashes.HashAlgorithm] = {
    "ecdsa-sha2-nistp256": hashes.SHA256(),
    "ecdsa-sha2-nistp384": hashes.SHA384(),
    "ecdsa-sha2-nistp521": hashes.SHA512(),
}
#: ``ssh-rsa`` signatures use SHA-1 and are not here on purpose.
_RSA: dict[str, hashes.HashAlgorithm] = {
    "rsa-sha2-256": hashes.SHA256(),
    "rsa-sha2-512": hashes.SHA512(),
}
KEY_TYPES = ("ssh-ed25519", *_ECDSA, "ssh-rsa")
MIN_RSA_BITS = 2048


class SignatureError(ValueError):
    """A signature or key is malformed, or the signature does not match."""


@dataclass(frozen=True)
class PublicKey:
    key_type: str
    #: The key in SSH wire format: what the base64 in an ``authorized_keys`` line holds.
    blob: bytes

    @property
    def fingerprint(self) -> str:
        """As ``ssh-keygen -l`` prints it."""
        digest = base64.b64encode(hashlib.sha256(self.blob).digest()).decode()
        return "SHA256:" + digest.rstrip("=")

    def load(self) -> Any:
        line = f"{self.key_type} {base64.b64encode(self.blob).decode()}"
        return serialization.load_ssh_public_key(line.encode())


def parse_public_key(line: str) -> PublicKey:
    """Read one line of a ``.pub`` file. The comment is ignored."""
    if "PRIVATE KEY" in line:
        raise SignatureError("this is a private key; give the line from the .pub file")
    parts = line.split()
    if len(parts) < 2:
        raise SignatureError("not an SSH public key: expected a type and base64 data")
    if parts[0] not in KEY_TYPES:
        raise SignatureError(f"{parts[0]} keys are not accepted; use one of {', '.join(KEY_TYPES)}")
    try:
        key = PublicKey(parts[0], base64.b64decode(parts[1], validate=True))
        loaded = key.load()
    except (ValueError, UnsupportedAlgorithm) as exc:
        raise SignatureError(f"not an SSH public key: {exc}") from exc
    if isinstance(loaded, rsa.RSAPublicKey) and loaded.key_size < MIN_RSA_BITS:
        raise SignatureError(f"RSA keys need at least {MIN_RSA_BITS} bits")
    return key


def _string(value: bytes) -> bytes:
    return len(value).to_bytes(4, "big") + value


class _Reader:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def take(self, count: int) -> bytes:
        if len(self._data) < count:
            raise SignatureError("the signature is cut short")
        value, self._data = self._data[:count], self._data[count:]
        return value

    def string(self) -> bytes:
        return self.take(int.from_bytes(self.take(4), "big"))

    def end(self) -> None:
        if self._data:
            raise SignatureError("the signature has extra data at the end")


def _signed_data(namespace: bytes, digest_name: str, message: bytes) -> bytes:
    digest = _DIGESTS[digest_name](message).digest()
    parts = (namespace, b"", digest_name.encode(), digest)
    return _MAGIC + b"".join(_string(p) for p in parts)


def _dearmour(text: str) -> bytes:
    lines = [line.strip() for line in text.strip().splitlines()]
    if len(lines) < 3 or lines[0] != _BEGIN or lines[-1] != _END:
        raise SignatureError("not an SSH signature")
    try:
        return base64.b64decode("".join(lines[1:-1]), validate=True)
    except binascii.Error as exc:
        raise SignatureError(f"not an SSH signature: {exc}") from exc


def verify(key: PublicKey, signature: str, message: bytes, namespace: str) -> None:
    """Raise :class:`SignatureError` unless ``key`` signed ``message`` for ``namespace``."""
    outer = _Reader(_dearmour(signature))
    if outer.take(len(_MAGIC)) != _MAGIC:
        raise SignatureError("not an SSH signature")
    if int.from_bytes(outer.take(4), "big") != _VERSION:
        raise SignatureError("this version of the SSH signature format is not known")
    signer, made_for = outer.string(), outer.string()
    outer.string()  # reserved, and ignored as the format says
    digest_name = outer.string().decode("ascii", "replace")
    inner = _Reader(outer.string())
    outer.end()
    algorithm, value = inner.string().decode("ascii", "replace"), inner.string()
    inner.end()
    if made_for != namespace.encode():
        raise SignatureError(
            f"the signature was made for {made_for.decode('utf-8', 'replace')!r}, not {namespace!r}"
        )
    if signer != key.blob:
        raise SignatureError("the signature was made by another key")
    if digest_name not in _DIGESTS:
        raise SignatureError(f"hash {digest_name!r} is not accepted")
    data = _signed_data(made_for, digest_name, message)
    try:
        _check(key, algorithm, value, data)
    except InvalidSignature as exc:
        raise SignatureError("the signature does not match what it should cover") from exc


def _check(key: PublicKey, algorithm: str, value: bytes, data: bytes) -> None:
    public = key.load()
    if isinstance(public, Ed25519PublicKey) and algorithm == key.key_type:
        public.verify(value, data)
    elif isinstance(public, ec.EllipticCurvePublicKey) and algorithm == key.key_type:
        numbers = _Reader(value)
        r, s = numbers.string(), numbers.string()
        numbers.end()
        der = encode_dss_signature(int.from_bytes(r, "big"), int.from_bytes(s, "big"))
        public.verify(der, data, ec.ECDSA(_ECDSA[algorithm]))
    elif isinstance(public, rsa.RSAPublicKey) and algorithm in _RSA:
        public.verify(value, data, padding.PKCS1v15(), _RSA[algorithm])
    else:
        raise SignatureError(f"{algorithm!r} signatures are not accepted for {key.key_type} keys")


def public_key_of(key: Ed25519PrivateKey) -> PublicKey:
    line = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    return parse_public_key(line.decode())


def sign(key: Ed25519PrivateKey, message: bytes, namespace: str) -> str:
    """Sign with a key held in memory, in the same format."""
    public = public_key_of(key)
    value = key.sign(_signed_data(namespace.encode(), "sha512", message))
    blob = (
        _MAGIC
        + _VERSION.to_bytes(4, "big")
        + _string(public.blob)
        + _string(namespace.encode())
        + _string(b"")
        + _string(b"sha512")
        + _string(_string(public.key_type.encode()) + _string(value))
    )
    body = base64.b64encode(blob).decode()
    lines = [body[i : i + 70] for i in range(0, len(body), 70)]
    return "\n".join([_BEGIN, *lines, _END]) + "\n"


def sign_with_ssh_keygen(key_file: Path | str, message: bytes, namespace: str) -> str:
    """Sign with a person's own key, through their ``ssh-keygen``.

    The key can be a private key, or a ``.pub`` file whose private half is in the SSH
    agent. ``ssh-keygen`` asks for a passphrase itself, so Tremor never sees one.
    """
    path = Path(key_file).expanduser()
    if not path.is_file():
        raise SignatureError(f"no SSH key at {path}")
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "message"
        target.write_bytes(message)
        command = ["ssh-keygen", "-q", "-Y", "sign", "-f", str(path), "-n", namespace, str(target)]
        try:
            result = subprocess.run(command, stdout=subprocess.DEVNULL, check=False)  # noqa: S603
        except FileNotFoundError as exc:
            raise SignatureError("ssh-keygen is not installed; it comes with OpenSSH") from exc
        if result.returncode != 0:
            raise SignatureError(f"ssh-keygen could not sign with {path}")
        return Path(f"{target}.sig").read_text(encoding="ascii")
