from __future__ import annotations

import pytest

from tremor.patches import (
    PatchError,
    apply_patch,
    git_blob_sha,
    make_patch,
    parse_patch,
)

DEPLOYMENT = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: demo
spec:
  replicas: 1
  selector:
    matchLabels:
      app: demo
"""


def test_make_and_apply_round_trip() -> None:
    after = DEPLOYMENT.replace("replicas: 1", "replicas: 2")
    patch = make_patch({"deploy/demo.yaml": (DEPLOYMENT, after)})

    result = apply_patch(patch, {"deploy/demo.yaml": DEPLOYMENT})

    assert result == {"deploy/demo.yaml": after}
    assert "--- a/deploy/demo.yaml" in patch
    assert "+++ b/deploy/demo.yaml" in patch


def test_new_file_round_trip() -> None:
    patch = make_patch({"deploy/pdb.yaml": (None, "kind: PodDisruptionBudget\n")})

    files = parse_patch(patch)
    result = apply_patch(patch, {})

    assert files[0].is_new
    assert result == {"deploy/pdb.yaml": "kind: PodDisruptionBudget\n"}


def test_apply_refuses_when_context_does_not_match() -> None:
    patch = make_patch({"a.yaml": ("x: 1\ny: 2\n", "x: 1\ny: 3\n")})

    with pytest.raises(PatchError, match="does not apply"):
        apply_patch(patch, {"a.yaml": "x: 1\ny: 9\n"})


def test_apply_refuses_new_file_that_already_exists() -> None:
    patch = make_patch({"a.yaml": (None, "x: 1\n")})

    with pytest.raises(PatchError, match="already exists"):
        apply_patch(patch, {"a.yaml": "x: 0\n"})


def test_apply_refuses_missing_file() -> None:
    patch = make_patch({"a.yaml": ("x: 1\n", "x: 2\n")})

    with pytest.raises(PatchError, match="not found"):
        apply_patch(patch, {})


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../outside.yaml",
        "deploy/../../outside.yaml",
        ".git/config",
        ".github/workflows/ci.yml",
        "deploy\\win.yaml",
        "",
    ],
)
def test_unsafe_paths_are_refused(path: str) -> None:
    text = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-x\n+y\n"

    with pytest.raises(PatchError):
        parse_patch(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not a diff\n",
        "--- a/x\n+++ b/y\n@@ -1 +1 @@\n-x\n+y\n",
        "--- a/x\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n",
        "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-x\n",
        "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n x\n",
        "diff --git a/x b/x\nBinary files a/x and b/x differ\n",
    ],
    ids=["empty", "garbage", "rename", "delete", "short-hunk", "truncated", "binary"],
)
def test_malformed_or_unsupported_patches_are_refused(text: str) -> None:
    with pytest.raises(PatchError):
        parse_patch(text)


def test_same_file_twice_is_refused() -> None:
    one = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"

    with pytest.raises(PatchError, match="more than once"):
        parse_patch(one + one)


def test_git_blob_sha_matches_git() -> None:
    # `printf 'hello\n' | git hash-object --stdin`
    assert git_blob_sha("hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_file_without_trailing_newline_round_trips() -> None:
    patch = make_patch({"a.txt": ("one\ntwo", "one\nthree")})

    assert apply_patch(patch, {"a.txt": "one\ntwo"}) == {"a.txt": "one\nthree"}
