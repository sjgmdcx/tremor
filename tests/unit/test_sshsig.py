"""SSH signatures: read and check what ``ssh-keygen -Y sign`` writes."""

from __future__ import annotations

import base64
import shutil
import subprocess
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tremor import sshsig

MESSAGE = b"tear down one pod"
NAMESPACE = "tremor-test"


def _public(key: Ed25519PrivateKey) -> sshsig.PublicKey:
    line = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    return sshsig.parse_public_key(line.decode() + " alice@laptop")


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def test_a_signature_is_accepted_from_its_own_key(key: Ed25519PrivateKey) -> None:
    signature = sshsig.sign(key, MESSAGE, NAMESPACE)
    assert signature.startswith("-----BEGIN SSH SIGNATURE-----\n")
    sshsig.verify(_public(key), signature, MESSAGE, NAMESPACE)


def test_a_changed_message_is_refused(key: Ed25519PrivateKey) -> None:
    signature = sshsig.sign(key, MESSAGE, NAMESPACE)
    with pytest.raises(sshsig.SignatureError, match="does not match"):
        sshsig.verify(_public(key), signature, MESSAGE + b"s", NAMESPACE)


def test_a_signature_made_for_something_else_is_refused(key: Ed25519PrivateKey) -> None:
    """A signed git commit, for example, must not pass as an approval."""
    signature = sshsig.sign(key, MESSAGE, "git")
    with pytest.raises(sshsig.SignatureError, match="made for 'git'"):
        sshsig.verify(_public(key), signature, MESSAGE, NAMESPACE)


def test_another_key_is_refused(key: Ed25519PrivateKey) -> None:
    signature = sshsig.sign(Ed25519PrivateKey.generate(), MESSAGE, NAMESPACE)
    with pytest.raises(sshsig.SignatureError, match="another key"):
        sshsig.verify(_public(key), signature, MESSAGE, NAMESPACE)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not a signature",
        "-----BEGIN SSH SIGNATURE-----\n!!!!\n-----END SSH SIGNATURE-----",
        "-----BEGIN SSH SIGNATURE-----\nU1NIU0lH\n-----END SSH SIGNATURE-----",
    ],
)
def test_garbage_is_a_signature_error(key: Ed25519PrivateKey, text: str) -> None:
    with pytest.raises(sshsig.SignatureError):
        sshsig.verify(_public(key), text, MESSAGE, NAMESPACE)


def test_truncation_and_trailing_bytes_are_refused(key: Ed25519PrivateKey) -> None:
    lines = sshsig.sign(key, MESSAGE, NAMESPACE).splitlines()
    raw = base64.b64decode("".join(lines[1:-1]))
    for changed in [raw[:n] for n in range(len(raw))] + [raw + b"\0"]:
        body = base64.b64encode(changed).decode()
        text = f"{lines[0]}\n{body}\n{lines[-1]}\n"
        with pytest.raises(sshsig.SignatureError):
            sshsig.verify(_public(key), text, MESSAGE, NAMESPACE)


def test_fingerprint_and_type_of_a_public_key(key: Ed25519PrivateKey) -> None:
    public = _public(key)
    assert public.key_type == "ssh-ed25519"
    assert public.fingerprint.startswith("SHA256:")
    assert not public.fingerprint.endswith("=")


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("", "not an SSH public key"),
        ("ssh-ed25519", "not an SSH public key"),
        ("ssh-ed25519 AAAA", "not an SSH public key"),
        ("ssh-dss AAAAB3NzaC1kc3M=", "ssh-dss keys are not accepted"),
        ("sk-ssh-ed25519@openssh.com AAAA", "keys are not accepted"),
        ("-----BEGIN OPENSSH PRIVATE KEY-----", "private key"),
    ],
)
def test_public_keys_that_are_refused(line: str, why: str) -> None:
    with pytest.raises(sshsig.SignatureError, match=why):
        sshsig.parse_public_key(line)


def test_a_key_whose_type_is_mislabelled_is_refused(key: Ed25519PrivateKey) -> None:
    blob = base64.b64encode(_public(key).blob).decode()
    with pytest.raises(sshsig.SignatureError, match="not an SSH public key"):
        sshsig.parse_public_key(f"ssh-rsa {blob}")


def test_short_rsa_keys_are_refused(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    small = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # noqa: S505
    line = small.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    with pytest.raises(sshsig.SignatureError, match="2048"):
        sshsig.parse_public_key(line.decode())


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
@pytest.mark.parametrize(
    "args",
    [
        ["-t", "ed25519"],
        ["-t", "ecdsa", "-b", "256"],
        ["-t", "ecdsa", "-b", "384"],
        ["-t", "ecdsa", "-b", "521"],
        ["-t", "rsa", "-b", "2048"],
    ],
    ids=lambda a: "-".join(a[1::2]),
)
def test_signatures_from_ssh_keygen_are_read(tmp_path: Path, args: list[str]) -> None:
    path = tmp_path / "id"
    keygen = ["ssh-keygen", "-q", "-N", "", "-f", str(path), *args]
    subprocess.run(keygen, check=True)  # noqa: S603
    text = sshsig.sign_with_ssh_keygen(path, MESSAGE, NAMESPACE)
    public = sshsig.parse_public_key((tmp_path / "id.pub").read_text(encoding="utf-8"))
    sshsig.verify(public, text, MESSAGE, NAMESPACE)
    with pytest.raises(sshsig.SignatureError):
        sshsig.verify(public, text, MESSAGE + b"!", NAMESPACE)


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")
def test_ssh_keygen_accepts_what_sign_writes(key: Ed25519PrivateKey, tmp_path: Path) -> None:
    (tmp_path / "sig").write_text(sshsig.sign(key, MESSAGE, NAMESPACE), encoding="utf-8")
    blob = base64.b64encode(_public(key).blob).decode()
    (tmp_path / "allowed").write_text(f"console ssh-ed25519 {blob}\n", encoding="utf-8")
    command = ["ssh-keygen", "-Y", "verify", "-f", str(tmp_path / "allowed"), "-I", "console"]
    result = subprocess.run(  # noqa: S603
        [*command, "-n", NAMESPACE, "-s", str(tmp_path / "sig")],
        input=MESSAGE,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_a_missing_key_file_is_a_signature_error(tmp_path: Path) -> None:
    with pytest.raises(sshsig.SignatureError):
        sshsig.sign_with_ssh_keygen(tmp_path / "nope", MESSAGE, NAMESPACE)
