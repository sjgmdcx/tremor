"""The runner image build: melange recipes from uv.lock, the apko config and the image checks.

Nothing here runs melange, apko or a container runtime. The image workflow does that.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from image import inspect_image, recipes

ROOT = Path(__file__).parents[2]
IMAGE = ROOT / "image"
WORKFLOW = ROOT / ".github" / "workflows" / "image.yml"


# --- recipes from uv.lock -------------------------------------------------------------


def test_committed_recipes_match_uv_lock() -> None:
    expected = recipes.render_all(recipes.load_lock(ROOT / "uv.lock"))
    on_disk = {
        p.relative_to(IMAGE / "melange").as_posix(): p.read_text(encoding="utf-8")
        for p in (IMAGE / "melange").rglob("*.yaml")
    }
    assert on_disk == expected, "run `uv run python -m image.recipes --write` and commit"


def test_closure_is_runtime_only_for_the_image_python() -> None:
    closure = recipes.runtime_closure(recipes.load_lock(ROOT / "uv.lock"))
    names = {p.name for p in closure}
    assert {"pydantic", "pydantic-core", "pyyaml", "kubernetes"} <= names
    # Dev tools and packages only needed below Python 3.11 stay out.
    assert not names & {"pytest", "mypy", "ruff", "async-timeout", "tremor"}


def test_every_compiled_dependency_has_a_build_decision() -> None:
    lock = recipes.load_lock(ROOT / "uv.lock")
    for pkg in recipes.runtime_closure(lock):
        if pkg.has_compiled_wheels:
            assert pkg.name in recipes.BUILD_DECISIONS, pkg.name


def test_a_new_compiled_dependency_without_a_decision_is_refused() -> None:
    pkg = recipes.LockedPackage(
        name="fastthing",
        version="1.0",
        sdist_url="https://files.pythonhosted.org/fastthing-1.0.tar.gz",
        sdist_sha256="0" * 64,
        has_compiled_wheels=True,
        dependencies=(),
    )
    with pytest.raises(recipes.RecipeError, match="fastthing"):
        recipes.render_dependency(pkg)


def test_a_dependency_without_a_licence_is_refused() -> None:
    pkg = recipes.LockedPackage(
        name="unlicensed",
        version="1.0",
        sdist_url="https://files.pythonhosted.org/unlicensed-1.0.tar.gz",
        sdist_sha256="0" * 64,
        has_compiled_wheels=False,
        dependencies=(),
    )
    with pytest.raises(recipes.RecipeError, match="licence"):
        recipes.render_dependency(pkg)


def _recipe(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((IMAGE / "melange" / f"{name}.yaml").read_text())
    return data


def test_dependency_recipe_builds_the_locked_sdist_and_pins_its_dependencies() -> None:
    lock = {p.name: p for p in recipes.runtime_closure(recipes.load_lock(ROOT / "uv.lock"))}
    pydantic = lock["pydantic"]
    recipe = _recipe("deps/tremor-py-pydantic")
    assert recipe["package"]["version"] == pydantic.version
    fetch = next(step for step in recipe["pipeline"] if step.get("uses") == "fetch")
    assert fetch["with"]["uri"] == pydantic.sdist_url
    assert fetch["with"]["expected-sha256"] == pydantic.sdist_sha256
    runtime = recipe["package"]["dependencies"]["runtime"]
    assert f"tremor-py-pydantic-core={lock['pydantic-core'].version}-r0" in runtime
    assert recipes.PYTHON in runtime


def test_pure_fallbacks_are_used_where_the_speedups_are_optional() -> None:
    text = (IMAGE / "melange" / "deps" / "tremor-py-pyyaml.yaml").read_text()
    assert "PYYAML_FORCE_LIBYAML=0" in text


def test_the_unused_async_kubernetes_client_and_its_dependencies_are_left_out() -> None:
    closure = recipes.runtime_closure(recipes.load_lock(ROOT / "uv.lock"))
    names = {p.name for p in closure}
    assert not names & {"aiohttp", "aiohttp-retry", "yarl", "multidict", "frozenlist"}
    assert "idna" in names  # requests still needs it
    recipe = _recipe("deps/tremor-py-kubernetes")
    steps = "\n".join(step.get("runs", "") for step in recipe["pipeline"])
    assert "site-packages/kubernetes/aio" in steps
    assert not (IMAGE / "melange" / "deps" / "tremor-py-aiohttp.yaml").exists()


def test_signature_checks_use_wolfis_openssl_and_leave_the_build_tools_out() -> None:
    """The PyPI wheel carries its own OpenSSL, which Wolfi's fixes would not reach."""
    names = {p.name for p in recipes.runtime_closure(recipes.load_lock(ROOT / "uv.lock"))}
    assert {"cryptography", "cffi", "pyjwt"} <= names
    packages = _recipe("deps/tremor-py-cryptography")["environment"]["contents"]["packages"]
    assert {"rust", "openssl-dev"} <= set(packages)
    # Of cffi only the compiled backend is used at run time; the parser is for builds.
    assert "pycparser" not in names
    steps = "\n".join(s.get("runs", "") for s in _recipe("deps/tremor-py-cffi")["pipeline"])
    assert 'site-packages/cffi"' in steps


def test_packages_depend_on_the_minimal_python_runtime() -> None:
    # python-3.13-base is the interpreter and standard library, without the extras
    # (sqlite, readline, the bundled pip wheel) that python-3.13 adds.
    assert recipes.PYTHON == "python-3.13-base"
    for path in (IMAGE / "melange").rglob("*.yaml"):
        runtime = yaml.safe_load(path.read_text())["package"]["dependencies"]["runtime"]
        assert "python-3.13" not in runtime, path.name


def test_pydantic_core_is_compiled_from_source_with_rust() -> None:
    recipe = _recipe("deps/tremor-py-pydantic-core")
    assert "rust" in recipe["environment"]["contents"]["packages"]


def test_tremor_recipe_depends_on_exact_dependency_versions_and_runs_the_unit_tests() -> None:
    recipe = _recipe("tremor")
    runtime = recipe["package"]["dependencies"]["runtime"]
    assert any(dep.startswith("tremor-py-kubernetes=") for dep in runtime)
    steps = "\n".join(step.get("runs", "") for step in recipe["pipeline"])
    assert "pytest" in steps
    assert "tests/unit" in steps


# --- apko config ----------------------------------------------------------------------


def _apko() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((IMAGE / "apko.yaml").read_text())
    return data


def test_apko_image_has_no_shell_or_package_manager_and_runs_as_non_root() -> None:
    config = _apko()
    packages = set(config["contents"]["packages"])
    assert "tremor" in packages
    assert not packages & {"busybox", "wolfi-base", "apk-tools", "bash", "dash"}
    assert config["accounts"]["run-as"] == "65532"
    (user,) = config["accounts"]["users"]
    assert user["uid"] == 65532
    assert config["entrypoint"]["command"].split()[1:] == ["-m", "tremor"]
    assert set(config["archs"]) == {"x86_64", "aarch64"}


def test_tremor_runs_as_a_module() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "tremor", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.startswith("tremor ")


# --- the Go runner's image ---------------------------------------------------------------


def test_the_go_image_is_one_binary_run_as_non_root() -> None:
    python, golang = _apko(), yaml.safe_load((IMAGE / "runner-go" / "apko.yaml").read_text())
    assert golang["contents"]["packages"] == [
        "wolfi-baselayout",
        "ca-certificates-bundle",
        "tremor-runner-go",
    ]
    assert golang["accounts"] == python["accounts"]
    assert golang["archs"] == python["archs"]
    assert golang["entrypoint"]["command"] == "/usr/bin/tremor-runner"


def test_the_go_package_is_tested_static_and_has_tremors_version() -> None:
    recipe = yaml.safe_load((IMAGE / "runner-go" / "melange.yaml").read_text())
    assert recipe["package"]["version"] == _recipe("tremor")["package"]["version"]
    assert recipe["environment"]["environment"]["CGO_ENABLED"] == "0"
    assert recipe["environment"]["environment"]["GOTOOLCHAIN"] == "local"
    steps = "\n".join(step["runs"] for step in recipe["pipeline"])
    assert steps.index("go test ./...") < steps.index("go build")


def test_the_workflow_builds_checks_and_publishes_both_images() -> None:
    jobs = _workflow()["jobs"]
    for job in ("image", "publish"):
        names = {i["name"] for i in jobs[job]["strategy"]["matrix"]["include"]}
        assert names == {"tremor-runner", "tremor-runner-go"}
    for include in jobs["image"]["strategy"]["matrix"]["include"]:
        assert (ROOT / include["config"] / "apko.yaml").is_file()
        assert (ROOT / include["config"] / "budget.json").is_file()


# --- image checks ---------------------------------------------------------------------


def _blob(layout: Path, data: bytes) -> dict[str, Any]:
    digest = hashlib.sha256(data).hexdigest()
    (layout / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
    (layout / "blobs" / "sha256" / digest).write_bytes(data)
    return {"digest": f"sha256:{digest}", "size": len(data)}


def _layer(files: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return gzip.compress(raw.getvalue(), mtime=0)


def _layout(
    tmp_path: Path, files: dict[str, bytes], user: str = "65532", apko: bool = False
) -> Path:
    layout = tmp_path / "oci"
    layout.mkdir()
    manifests = []
    for arch in ("amd64", "arm64"):
        config = _blob(
            layout,
            json.dumps({"architecture": arch, "os": "linux", "config": {"User": user}}).encode(),
        )
        layer = _blob(layout, _layer(files))
        manifest = _blob(
            layout,
            json.dumps(
                {
                    "schemaVersion": 2,
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "config": {"mediaType": "application/vnd.oci.image.config.v1+json", **config},
                    "layers": [
                        {"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", **layer}
                    ],
                }
            ).encode(),
        )
        manifests.append(
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "platform": {"architecture": arch, "os": "linux"},
                **manifest,
            }
        )
    index_bytes = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": manifests,
        }
    ).encode()
    if apko:
        # apko writes the multi-architecture index itself as index.json.
        (layout / "index.json").write_bytes(index_bytes)
        return layout
    index = _blob(layout, index_bytes)
    (layout / "index.json").write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "manifests": [{"mediaType": "application/vnd.oci.image.index.v1+json", **index}],
            }
        )
    )
    return layout


CLEAN = {"usr/bin/python3.13": b"\x7fELF", "usr/lib/python3.13/site-packages/tremor/x.py": b""}
BUDGET = {"compressedBytes": 10_000_000, "uncompressedBytes": 10_000_000}


def test_clean_image_passes_and_reports_each_architecture(tmp_path: Path) -> None:
    result = inspect_image.inspect(_layout(tmp_path, CLEAN), BUDGET)
    assert result.ok, result.problems
    assert {image.arch for image in result.images} == {"amd64", "arm64"}
    assert all(re.fullmatch(r"sha256:[0-9a-f]{64}", image.digest) for image in result.images)
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", result.index_digest)


def test_apko_layout_is_read_and_wrapped_for_skopeo(tmp_path: Path) -> None:
    layout = _layout(tmp_path, CLEAN, apko=True)
    expected = "sha256:" + hashlib.sha256((layout / "index.json").read_bytes()).hexdigest()
    result = inspect_image.inspect(layout, BUDGET)
    assert result.ok, result.problems
    assert len(result.images) == 2
    assert result.index_digest == expected
    # Wrapped, index.json names the index by ref so `skopeo copy --all oci:DIR:REF` copies
    # every architecture and keeps the digest.
    inspect_image.wrap(layout, "tremor-runner")
    top = json.loads((layout / "index.json").read_text())
    (entry,) = top["manifests"]
    assert entry["digest"] == expected
    assert entry["annotations"]["org.opencontainers.image.ref.name"] == "tremor-runner"
    assert inspect_image.inspect(layout, BUDGET).index_digest == expected


@pytest.mark.parametrize(
    "path", ["bin/sh", "usr/bin/bash", "bin/busybox", "sbin/apk", "usr/bin/pip3.13"]
)
def test_shell_or_package_manager_fails(tmp_path: Path, path: str) -> None:
    result = inspect_image.inspect(_layout(tmp_path, {**CLEAN, path: b"x"}), BUDGET)
    assert not result.ok
    assert any(path in problem for problem in result.problems)


@pytest.mark.parametrize("user", ["", "0", "root", "0:0", "nonroot"])
def test_root_or_non_numeric_user_fails(tmp_path: Path, user: str) -> None:
    result = inspect_image.inspect(_layout(tmp_path, CLEAN, user=user), BUDGET)
    assert not result.ok
    assert any("user" in problem for problem in result.problems)


def test_image_over_the_size_budget_fails(tmp_path: Path) -> None:
    big = {**CLEAN, "usr/lib/big": bytes(range(256)) * 4096}
    result = inspect_image.inspect(
        _layout(tmp_path, big), {"compressedBytes": 10_000_000, "uncompressedBytes": 100_000}
    )
    assert not result.ok
    assert any("budget" in problem for problem in result.problems)


def test_committed_budget_is_set() -> None:
    budget = json.loads((IMAGE / "budget.json").read_text())
    assert 0 < budget["compressedBytes"] < budget["uncompressedBytes"]


# --- workflow -------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data


def test_workflow_uses_no_docker() -> None:
    text = WORKFLOW.read_text(encoding="utf-8").lower()
    assert "docker" not in text.replace("docker://", "")


def test_workflow_checks_the_image_before_publishing_and_signs_keyless() -> None:
    workflow = _workflow()
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "image.inspect_image" in text
    assert "/budget.json" in text
    assert "cosign sign" in text
    assert not re.search(r"cosign [^\n]*--key[\s=]", text), "signing must be keyless"
    publish = workflow["jobs"]["publish"]
    assert publish["permissions"]["id-token"] == "write"
    assert publish["permissions"]["packages"] == "write"
    assert "image" in publish["needs"]
    # Pull requests build and check the image but never publish or sign it.
    assert "github.event_name != 'pull_request'" in publish["if"]


# --- example pod ----------------------------------------------------------------------


def test_example_pod_meets_pod_security_restricted() -> None:
    namespace = yaml.safe_load((ROOT / "examples" / "runner" / "namespace.yaml").read_text())
    pod = yaml.safe_load((ROOT / "examples" / "runner" / "pod.yaml").read_text())
    assert pod["metadata"]["namespace"] == namespace["metadata"]["name"]
    assert namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    spec = pod["spec"]
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["securityContext"]["runAsUser"] == 65532
    assert spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert spec["automountServiceAccountToken"] is False
    (container,) = spec["containers"]
    context = container["securityContext"]
    assert context["allowPrivilegeEscalation"] is False
    assert context["readOnlyRootFilesystem"] is True
    assert context["capabilities"]["drop"] == ["ALL"]
    assert "add" not in context["capabilities"]


def test_largest_directories_are_reported(tmp_path: Path) -> None:
    files = {**CLEAN, "usr/lib/python3.13/site-packages/kubernetes/client/models/x.py": b"x" * 5000}
    result = inspect_image.inspect(_layout(tmp_path, files), BUDGET)
    (top, size), *_ = result.images[0].largest
    assert top == "usr/lib/python3.13/site-packages/kubernetes"
    assert size == 5000


def test_publish_signs_the_digest_the_registry_serves_not_the_local_one() -> None:
    # apko's index is Docker-typed and skopeo refuses to keep its digest, so the
    # published digest is read back from the registry and used for signing.
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "--preserve-digests" not in text
    assert "skopeo inspect --raw" in text
    assert "PUBLISHED_INDEX" in text
    assert "jq -r .indexDigest" not in text
