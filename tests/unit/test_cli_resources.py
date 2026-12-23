"""validate, convert and approve for Experiment resources and old flat files."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from tremor import cli
from tremor.resources import (
    LEGACY_API_VERSION,
    ExperimentApproval,
    api_version,
    spec_hash,
    to_manifest,
)
from tremor.signed_approval import authenticate
from tremor.toolconfig import load_tool_config

from .freezes import use_config


@pytest.fixture
def resource_file(tmp_path: Path, valid_yaml: str) -> Path:
    path = tmp_path / "exp.tremor.yaml"
    path.write_text(yaml.safe_dump(to_manifest(yaml.safe_load(valid_yaml))), encoding="utf-8")
    return path


def test_validate_resource_has_no_warning(
    resource_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["validate", str(resource_file)]) == 0
    captured = capsys.readouterr()
    assert "ok" in captured.out
    assert captured.err == ""


def test_validate_legacy_file_says_how_to_convert(
    experiment_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["validate", str(experiment_file)]) == 0
    err = capsys.readouterr().err
    assert LEGACY_API_VERSION in err
    assert f"tremor convert {experiment_file} --in-place" in err


def test_convert_prints_the_resource(
    experiment_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["convert", str(experiment_file)]) == 0
    doc = yaml.safe_load(capsys.readouterr().out)
    assert doc["apiVersion"] == api_version()
    assert doc["spec"]["description"] == "One pod of the demo app is deleted."
    # The file itself is untouched.
    assert yaml.safe_load(experiment_file.read_text())["apiVersion"] == LEGACY_API_VERSION


def test_convert_in_place_with_namespace(
    experiment_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        cli.main(["convert", str(experiment_file), "--in-place", "--namespace", "tremor-system"])
        == 0
    )
    doc = yaml.safe_load(experiment_file.read_text())
    assert doc["apiVersion"] == api_version()
    assert doc["metadata"]["namespace"] == "tremor-system"
    assert "comments" in capsys.readouterr().err  # warns that YAML comments are dropped
    assert cli.main(["validate", str(experiment_file)]) == 0


def test_convert_leaves_a_resource_alone(
    resource_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = resource_file.read_text()
    assert cli.main(["convert", str(resource_file), "--in-place"]) == 0
    assert resource_file.read_text() == before
    assert "already" in capsys.readouterr().err


def test_convert_refuses_an_invalid_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("apiVersion: tremor/v1alpha1\nkind: Experiment\n", encoding="utf-8")
    assert cli.main(["convert", str(bad), "--in-place"]) == 2
    assert "invalid" in capsys.readouterr().err.lower()


def test_approve_as_resource_prints_an_approval(
    resource_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(
        [
            "approve",
            str(resource_file),
            "--by",
            "alice",
            "--as-resource",
            "--approval-name",
            "demo-run-1",
            "--namespace",
            "tremor-system",
        ]
    )
    assert code == 0
    doc = yaml.safe_load(capsys.readouterr().out)
    approval = ExperimentApproval.from_resource(doc)
    manifest = yaml.safe_load(resource_file.read_text())
    assert approval.metadata.name == "demo-run-1"
    assert approval.metadata.namespace == "tremor-system"
    assert approval.spec.spec_hash == spec_hash("demo-survives-pod-loss", manifest["spec"])
    assert approval.spec.approved_by == "alice"
    assert approval.spec.approved_at is not None


def test_approve_as_resource_names_the_approval_by_default(
    resource_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["approve", str(resource_file), "--by", "alice", "--as-resource"]) == 0
    name = yaml.safe_load(capsys.readouterr().out)["metadata"]["name"]
    assert name.startswith("demo-survives-pod-loss-")
    assert len(name) <= 63


def test_approve_as_resource_refuses_a_legacy_file(
    experiment_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["approve", str(experiment_file), "--by", "alice", "--as-resource"]) == 2
    assert "tremor convert" in capsys.readouterr().err


needs_ssh_keygen = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen")


def _key(tmp_path: Path, name: str) -> Path:
    path = tmp_path / f"id_{name}"
    command = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)]
    subprocess.run(command, check=True)  # noqa: S603
    return path


@pytest.fixture
def people(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Alice and bob, each with a key the tool config lists, and four eyes on."""
    keys = {name: _key(tmp_path, name) for name in ("alice", "bob", "mallory")}
    approvers = [
        {"name": n, "sshKeys": [keys[n].with_suffix(".pub").read_text().strip()]}
        for n in ("alice", "bob")
    ]
    config = yaml.safe_dump({"approvals": {"approvers": approvers, "fourEyes": True}})
    use_config(tmp_path, monkeypatch, config)
    return keys


def _approve(file: Path, by: str, *extra: str) -> int:
    return cli.main(["approve", str(file), "--by", by, "--as-resource", *extra])


@needs_ssh_keygen
def test_two_people_sign_an_approval(
    resource_file: Path,
    tmp_path: Path,
    people: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _approve(resource_file, "alice", "--sign-with", str(people["alice"])) == 0
    out = capsys.readouterr()
    assert "second approver" in out.err
    approval = tmp_path / "approval.yaml"
    approval.write_text(out.out, encoding="utf-8")
    countersign = ("--countersign", str(approval), "--sign-with", str(people["bob"]))
    assert _approve(resource_file, "bob", *countersign) == 0
    parsed = ExperimentApproval.from_resource(yaml.safe_load(approval.read_text()))
    proofs = authenticate(
        parsed,
        load_tool_config().approvals,
        now=datetime.now(timezone.utc),
        standing=False,
    )
    assert [p.approver for p in proofs] == ["alice", "bob"]


@needs_ssh_keygen
def test_signing_with_a_key_the_config_does_not_list_for_you_is_refused(
    resource_file: Path, people: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _approve(resource_file, "alice", "--sign-with", str(people["mallory"])) == 2
    out = capsys.readouterr()
    assert "none of alice's keys" in out.err
    assert out.out == ""


@needs_ssh_keygen
def test_countersigning_checks_the_experiment_you_reviewed(
    resource_file: Path,
    tmp_path: Path,
    people: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _approve(resource_file, "alice", "--sign-with", str(people["alice"])) == 0
    approval = tmp_path / "approval.yaml"
    approval.write_text(capsys.readouterr().out, encoding="utf-8")
    before = approval.read_text()
    other = yaml.safe_load(resource_file.read_text())
    other["spec"]["duration"] = "45s"
    resource_file.write_text(yaml.safe_dump(other), encoding="utf-8")
    countersign = ("--countersign", str(approval), "--sign-with", str(people["bob"]))
    assert _approve(resource_file, "bob", *countersign) == 2
    assert "another version" in capsys.readouterr().err
    assert approval.read_text() == before


@needs_ssh_keygen
def test_nobody_countersigns_their_own_approval(
    resource_file: Path,
    tmp_path: Path,
    people: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _approve(resource_file, "alice", "--sign-with", str(people["alice"])) == 0
    approval = tmp_path / "approval.yaml"
    approval.write_text(capsys.readouterr().out, encoding="utf-8")
    countersign = ("--countersign", str(approval), "--sign-with", str(people["alice"]))
    assert _approve(resource_file, "Alice", *countersign) == 2
    assert "already signed" in capsys.readouterr().err


def test_an_unsigned_resource_says_the_runner_will_refuse_it(
    resource_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _approve(resource_file, "alice") == 0
    assert "--sign-with" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra", [("--sign-with", "key"), ("--countersign", "a.yaml", "--sign-with", "key")]
)
def test_signing_is_for_resources_only(
    resource_file: Path, extra: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["approve", str(resource_file), "--by", "alice", *extra]) == 2
    assert "--as-resource" in capsys.readouterr().err


def test_approve_as_resource_checks_the_approver_list(
    resource_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("approvals:\n  approvers: [bob]\n", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(config))
    assert cli.main(["approve", str(resource_file), "--by", "alice", "--as-resource"]) == 2
    assert "approvers" in capsys.readouterr().err


def test_convert_moves_a_resource_to_the_configured_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valid_yaml: str
) -> None:
    from tremor.apigroup import API_GROUP_ENV, reset_cache
    from tremor.resources import to_manifest

    manifest = to_manifest(yaml.safe_load(valid_yaml))
    path = tmp_path / "exp.yaml"
    path.write_text("# keep me\n" + yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv(API_GROUP_ENV, "chaos.acme.example")
    reset_cache()

    assert cli.main(["convert", str(path), "--in-place"]) == 0
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# keep me\n")
    assert yaml.safe_load(text)["apiVersion"] == "chaos.acme.example/v1alpha1"


def test_bad_api_group_is_a_clear_error_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tremor.apigroup import API_GROUP_ENV, reset_cache

    monkeypatch.setenv(API_GROUP_ENV, "Not A Group")
    reset_cache()
    assert cli.main(["crds"]) == 2
    assert API_GROUP_ENV in capsys.readouterr().err
