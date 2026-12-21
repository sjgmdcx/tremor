"""Every file that names the API group is generated from it, and nothing else names it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from tremor import manifests
from tremor.apigroup import DEFAULT_API_GROUP
from tremor.cli import main

ROOT = Path(__file__).resolve().parents[2]
#: The one place the default group is written down.
SOURCE_OF_TRUTH = Path("src/tremor/apigroup.py")
OWNER_SOURCE = Path("src/tremor/project.py")
#: Documentation that says where upstream lives. Not configuration: a fork still
#: merges from upstream and links to upstream's sibling repositories.
UPSTREAM_LINKS = {
    (
        "README.md",
        "- [tremor-experiments](https://github.com/sjgmdcx/tremor-experiments): pre-built "
        "experiment files to copy, adapt and run with Tremor. It is empty for now.",
    ),
}


def _checked_in_group() -> str:
    crd = yaml.safe_load((ROOT / "deploy/crds/experiments.yaml").read_text(encoding="utf-8"))
    return str(crd["spec"]["group"])


def _tracked_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"],  # noqa: S607
            cwd=ROOT,
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [Path(p) for p in out.decode().split("\0") if p]


def _copy_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel in manifests.generated_paths(ROOT):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / rel).read_bytes())
    return root


def test_generated_files_cover_crds_rbac_and_examples() -> None:
    paths = {str(p) for p in manifests.generated_paths(ROOT)}
    assert "deploy/crds/experiments.yaml" in paths
    assert "deploy/crds/experimentapprovals.yaml" in paths
    assert "deploy/runner/rbac.yaml" in paths
    assert "deploy/runner/runner.yaml" in paths
    assert "examples/kind/demo-pod-delete.tremor.yaml" in paths


def test_checked_in_files_are_current_for_their_group() -> None:
    group = _checked_in_group()
    stale = manifests.stale_files(ROOT, group)
    assert stale == [], f"stale: {stale}; run: uv run tremor manifests"


def test_upstream_ships_the_default_group() -> None:
    assert _checked_in_group() == DEFAULT_API_GROUP


def test_group_is_written_only_in_its_one_default() -> None:
    generated = set(manifests.generated_paths(ROOT))
    groups = {DEFAULT_API_GROUP, _checked_in_group()}
    offenders = []
    for rel in _tracked_files():
        if rel == SOURCE_OF_TRUTH or rel in generated:
            continue
        try:
            text = (ROOT / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if any(group in text for group in groups):
            offenders.append(str(rel))
    assert offenders == [], (
        f"the API group is written literally in {offenders}; derive it from "
        "tremor.apigroup.api_group() or generate the file with tremor manifests"
    )


def test_rbac_rules_use_the_group(tmp_path: Path) -> None:
    root = _copy_repo(tmp_path)
    manifests.write(root, "chaos.acme.example")
    docs = [
        d
        for d in yaml.safe_load_all((root / "deploy/runner/rbac.yaml").read_text(encoding="utf-8"))
        if d
    ]
    rules = [rule for d in docs if d["kind"] == "Role" for rule in d["rules"]]
    tremor_rules = [r for r in rules if "experiments" in r["resources"][0]]
    assert tremor_rules
    assert all(r["apiGroups"] == ["chaos.acme.example"] for r in tremor_rules)


def test_write_moves_every_dependent_file_to_a_new_group(tmp_path: Path) -> None:
    root = _copy_repo(tmp_path)
    changed = manifests.write(root, "chaos.acme.example")
    assert changed
    assert manifests.stale_files(root, "chaos.acme.example") == []
    for rel in manifests.generated_paths(root):
        text = (root / rel).read_text(encoding="utf-8")
        assert DEFAULT_API_GROUP not in text, rel
        assert "chaos.acme.example" in text, rel
    crd = yaml.safe_load((root / "deploy/crds/experiments.yaml").read_text(encoding="utf-8"))
    assert crd["metadata"]["name"] == "experiments.chaos.acme.example"


def test_write_keeps_example_comments(tmp_path: Path) -> None:
    root = _copy_repo(tmp_path)
    example = root / "examples/kind/demo-pod-delete.tremor.yaml"
    before = example.read_text(encoding="utf-8")
    manifests.write(root, "chaos.acme.example")
    after = example.read_text(encoding="utf-8")
    assert after == before.replace(DEFAULT_API_GROUP, "chaos.acme.example")


def test_cli_check_fails_when_stale_and_write_fixes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _copy_repo(tmp_path)
    monkeypatch.setenv("TREMOR_API_GROUP", "chaos.acme.example")
    from tremor.apigroup import reset_cache

    reset_cache()
    assert main(["manifests", "--root", str(root), "--check"]) == 1
    assert "deploy/runner/rbac.yaml" in capsys.readouterr().out
    assert main(["manifests", "--root", str(root)]) == 0
    assert main(["manifests", "--root", str(root), "--check"]) == 0


def test_fork_output_goes_to_a_fork_owned_directory(tmp_path: Path) -> None:
    """A fork never rewrites upstream paths, so merging upstream stays conflict-free."""
    root = _copy_repo(tmp_path)
    experiments = root / "experiments"
    experiments.mkdir()
    example = (root / "examples/kind/demo-pod-delete.tremor.yaml").read_text(encoding="utf-8")
    (experiments / "checkout.yaml").write_text(example, encoding="utf-8")
    (experiments / "notes.yaml").write_text("just: data\n", encoding="utf-8")
    upstream_before = {rel: (root / rel).read_bytes() for rel in manifests.generated_paths(root)}

    changed = manifests.write(
        root, "chaos.acme.example", out=Path("config/deploy"), experiments=[Path("experiments")]
    )

    assert {str(p) for p in changed} == {
        "config/deploy/crds/experiments.yaml",
        "config/deploy/crds/experimentapprovals.yaml",
        "config/deploy/runner/rbac.yaml",
        "experiments/checkout.yaml",
    }
    assert {rel: (root / rel).read_bytes() for rel in upstream_before} == upstream_before
    moved = yaml.safe_load((experiments / "checkout.yaml").read_text(encoding="utf-8"))
    assert moved["apiVersion"] == "chaos.acme.example/v1alpha1"
    assert (experiments / "notes.yaml").read_text(encoding="utf-8") == "just: data\n"
    assert (
        manifests.stale_files(
            root, "chaos.acme.example", out=Path("config/deploy"), experiments=[Path("experiments")]
        )
        == []
    )


def test_cli_fork_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _copy_repo(tmp_path)
    monkeypatch.setenv("TREMOR_API_GROUP", "chaos.acme.example")
    from tremor.apigroup import reset_cache

    reset_cache()
    args = ["manifests", "--root", str(root), "--out", "config/deploy"]
    assert main([*args, "--check"]) == 1
    assert main(args) == 0
    assert main([*args, "--check"]) == 0
    assert (root / "config/deploy/runner/rbac.yaml").exists()


def test_owner_is_written_only_in_its_one_default() -> None:
    from tremor.project import DEFAULT_OWNER

    generated = set(manifests.generated_paths(ROOT))
    offenders = []
    for rel in _tracked_files():
        if rel in (SOURCE_OF_TRUTH, OWNER_SOURCE) or rel in generated:
            continue
        try:
            text = (ROOT / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if DEFAULT_OWNER.lower() in line.lower() and (str(rel), line) not in UPSTREAM_LINKS:
                offenders.append(f"{rel}:{number}")
    assert offenders == [], (
        f"the owner is written literally at {offenders}; derive it from tremor.project.owner(), "
        "generate the file with tremor manifests, or use the workflow's repository owner"
    )


def test_owner_moves_the_runner_image(tmp_path: Path) -> None:
    root = _copy_repo(tmp_path)
    manifests.write(root, "chaos.acme.example", owner="acme")
    docs = [
        d
        for d in yaml.safe_load_all((root / "deploy/runner/runner.yaml").read_text("utf-8"))
        if d
    ]
    (deploy,) = [d for d in docs if d["kind"] == "Deployment"]
    (container,) = deploy["spec"]["template"]["spec"]["containers"]
    assert container["image"].startswith("ghcr.io/acme/tremor-runner@")
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["TREMOR_RUNNER_IMAGE"].startswith("ghcr.io/acme/tremor-runner@")
