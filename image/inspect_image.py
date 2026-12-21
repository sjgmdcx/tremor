"""Check a built runner image before it is published.

Reads the OCI layout that `apko build` writes and checks every architecture: no shell or
package manager, a numeric non-root user, and a size within image/budget.json.

    python -m image.inspect_image out/oci --budget image/budget.json [--json summary.json]
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import tarfile
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

# Paths whose presence means the image is no longer distroless. Python's own `pip` is a
# package manager as far as a running container is concerned.
FORBIDDEN_NAMES = frozenset(
    {"sh", "ash", "bash", "dash", "zsh", "busybox", "apk", "pip", "su", "sudo"}
)
FORBIDDEN_PREFIXES = ("pip3",)
BIN_DIRS = frozenset({"bin", "sbin", "usr/bin", "usr/sbin", "usr/local/bin", "usr/local/sbin"})

INDEX_TYPES = frozenset(
    {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    }
)


@dataclass
class ImageSummary:
    arch: str
    digest: str
    user: str
    compressed_bytes: int
    uncompressed_bytes: int
    files: int
    largest: list[tuple[str, int]] = field(default_factory=list)


@dataclass
class Result:
    index_digest: str
    images: list[ImageSummary] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _blob(layout: Path, digest: str) -> Path:
    algo, _, hexdigest = digest.partition(":")
    return layout / "blobs" / algo / hexdigest


def _json(layout: Path, digest: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(_blob(layout, digest).read_text(encoding="utf-8"))
    return data


def _forbidden(name: str) -> bool:
    path = PurePosixPath(name.lstrip("./"))
    if str(path.parent) not in BIN_DIRS:
        return False
    return path.name in FORBIDDEN_NAMES or path.name.startswith(FORBIDDEN_PREFIXES)


def _non_root(user: str) -> bool:
    uid, _, gid = user.partition(":")
    if not uid.isdigit() or int(uid) == 0:
        return False
    return not gid or (gid.isdigit() and int(gid) != 0)


class _Counter:
    def __init__(self, raw: gzip.GzipFile) -> None:
        self.raw = raw
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        data = self.raw.read(size)
        self.count += len(data)
        return data


# Sizes are grouped by this many leading path parts, which separates site-packages
# entries and stdlib from each other: usr/lib/python3.13/site-packages/kubernetes.
GROUP_DEPTH = 5


def _scan_layer(path: Path, sizes: dict[str, int]) -> tuple[int, list[str], int]:
    """Uncompressed size, forbidden paths and file count of one gzip layer."""
    bad: list[str] = []
    files = 0
    with gzip.open(path, "rb") as raw:
        counter = _Counter(raw)
        with tarfile.open(fileobj=counter, mode="r|") as tar:  # type: ignore[call-overload]
            for member in tar:
                files += 1
                name = member.name.lstrip("./")
                if _forbidden(name):
                    bad.append(name)
                if member.isfile():
                    group = "/".join(PurePosixPath(name).parts[:GROUP_DEPTH])
                    sizes[group] = sizes.get(group, 0) + member.size
        while counter.read(1 << 20):
            pass
    return counter.count, bad, files


def _index(layout: Path) -> tuple[str, dict[str, Any]]:
    """Digest and content of the multi-architecture index.

    apko writes the index itself as index.json. After `wrap`, index.json points at it.
    """
    raw = (layout / "index.json").read_bytes()
    top: dict[str, Any] = json.loads(raw)
    entries = top["manifests"]
    if len(entries) == 1 and entries[0].get("mediaType") in INDEX_TYPES:
        digest = entries[0]["digest"]
        return digest, _json(layout, digest)
    return "sha256:" + hashlib.sha256(raw).hexdigest(), top


def wrap(layout: Path, ref_name: str) -> None:
    """Store apko's index as a blob and point index.json at it under `ref_name`.

    skopeo then copies every architecture with `--all oci:<layout>:<ref_name>` and the
    pushed index keeps the digest that was checked.
    """
    raw = (layout / "index.json").read_bytes()
    top = json.loads(raw)
    if len(top["manifests"]) == 1 and top["manifests"][0].get("mediaType") in INDEX_TYPES:
        return
    digest = hashlib.sha256(raw).hexdigest()
    (layout / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
    (layout / "blobs" / "sha256" / digest).write_bytes(raw)
    wrapped = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": top.get("mediaType", "application/vnd.oci.image.index.v1+json"),
                "digest": f"sha256:{digest}",
                "size": len(raw),
                "annotations": {"org.opencontainers.image.ref.name": ref_name},
            }
        ],
    }
    (layout / "index.json").write_text(json.dumps(wrapped), encoding="utf-8")


def inspect(layout: Path, budget: dict[str, int]) -> Result:
    index_digest, index = _index(layout)
    result = Result(index_digest=index_digest)
    for ref in index["manifests"]:
        arch = ref.get("platform", {}).get("architecture", "unknown")
        manifest = _json(layout, ref["digest"])
        config = _json(layout, manifest["config"]["digest"]).get("config", {})
        user = str(config.get("User", ""))
        compressed = sum(int(layer["size"]) for layer in manifest["layers"])
        uncompressed = 0
        files = 0
        sizes: dict[str, int] = {}
        for layer in manifest["layers"]:
            size, bad, count = _scan_layer(_blob(layout, layer["digest"]), sizes)
            uncompressed += size
            files += count
            result.problems.extend(f"{arch}: forbidden path {p}" for p in bad)
        if not _non_root(user):
            result.problems.append(f"{arch}: user {user!r} is not a numeric non-root uid")
        for key, actual in (("compressedBytes", compressed), ("uncompressedBytes", uncompressed)):
            if actual > budget[key]:
                result.problems.append(
                    f"{arch}: {key} {actual} is over the budget of {budget[key]} "
                    "(image/budget.json)"
                )
        largest = sorted(sizes.items(), key=lambda item: (-item[1], item[0]))[:15]
        result.images.append(
            ImageSummary(arch, ref["digest"], user, compressed, uncompressed, files, largest)
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m image.inspect_image", description=__doc__)
    parser.add_argument("layout", type=Path, help="OCI layout directory written by apko build")
    parser.add_argument("--budget", type=Path, required=True)
    parser.add_argument("--json", type=Path, help="write a summary for later workflow steps")
    parser.add_argument("--wrap", metavar="REF", help="name the index REF for skopeo afterwards")
    args = parser.parse_args(argv)
    budget = json.loads(args.budget.read_text(encoding="utf-8"))
    result = inspect(args.layout, budget)
    if args.wrap:
        wrap(args.layout, args.wrap)
    for image in result.images:
        print(
            f"{image.arch}: {image.compressed_bytes / 1e6:.1f} MB compressed, "
            f"{image.uncompressed_bytes / 1e6:.1f} MB uncompressed, {image.files} files, "
            f"user {image.user}, {image.digest}"
        )
    if result.images:
        print(f"largest directories ({result.images[0].arch}, uncompressed):")
        for path, size in result.images[0].largest:
            print(f"  {size / 1e6:7.1f} MB  {path}")
    print(
        f"budget: {budget['compressedBytes'] / 1e6:.1f} MB compressed, "
        f"{budget['uncompressedBytes'] / 1e6:.1f} MB uncompressed"
    )
    if args.json:
        summary = {
            "indexDigest": result.index_digest,
            "images": [asdict(image) for image in result.images],
            "problems": result.problems,
        }
        args.json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    for problem in result.problems:
        print(f"error: {problem}", file=sys.stderr)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
