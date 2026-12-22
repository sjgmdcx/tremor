"""Where the console reads reports from: a directory or volume, or a bucket."""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from tremor.console.sources import (
    MAX_REPORT_BYTES,
    BucketSource,
    DirectorySource,
    SourceError,
)

from .console_records import result, run_files, run_name, store

RUN = "20261221T100000.000000Z"


def test_a_directory_lists_only_finished_runs(tmp_path: Path) -> None:
    store(tmp_path, result())
    (tmp_path / "demo" / ".20261221T110000.000000Z.tmp").mkdir()  # being written
    (tmp_path / "demo" / "20261221T120000.000000Z").mkdir()  # no report.json yet
    (tmp_path / "demo" / "notes").mkdir()
    (tmp_path / "lost+found").mkdir()
    assert list(DirectorySource(tmp_path).list()) == [f"demo/{RUN}"]


def test_a_directory_lists_a_run_whose_name_was_taken(tmp_path: Path) -> None:
    out = tmp_path / "demo" / f"{RUN}-1"
    out.mkdir(parents=True)
    (out / "report.json").write_text("{}")
    assert list(DirectorySource(tmp_path).list()) == [f"demo/{RUN}-1"]


def test_a_changed_report_gets_a_new_version(tmp_path: Path) -> None:
    """tremor run replaces its in-progress record when the run ends."""
    run = store(tmp_path, result())
    source = DirectorySource(tmp_path)
    before = source.list()[run]
    (tmp_path / run / "report.json").write_text("{}")
    assert source.list()[run] != before


def test_a_missing_directory_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(SourceError, match="does not exist"):
        DirectorySource(tmp_path / "none").list()


def test_a_symlink_is_never_followed(tmp_path: Path) -> None:
    """Run Jobs write the volume. A link there must not reach the console's own files."""
    secret = tmp_path / "secret"
    secret.write_text("token")
    root = tmp_path / "reports"
    run = store(root, result())
    (root / run / "report.md").unlink()
    (root / run / "report.md").symlink_to(secret)
    (root / "linked").symlink_to(root / "demo")
    source = DirectorySource(root)
    assert list(source.list()) == [run]
    with pytest.raises(SourceError):
        source.read(run, "report.md")


def test_an_oversized_report_is_refused(tmp_path: Path) -> None:
    run = store(tmp_path, result())
    os.truncate(tmp_path / run / "report.json", MAX_REPORT_BYTES + 1)
    with pytest.raises(SourceError, match="larger than"):
        DirectorySource(tmp_path).read(run, "report.json")


class FakeBucket:
    """Answers ListObjectsV2 and GetObject, two keys a page."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects
        self.calls: list[tuple[str, str]] = []
        self.status = 200

    def __call__(
        self, method: str, url: str, body: bytes | None, headers: Mapping[str, str], proxy: bool
    ) -> tuple[int, bytes]:
        self.calls.append((method, url))
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256")
        if self.status != 200:
            return self.status, b"<Error><Code>AccessDenied</Code></Error>"
        parts = urlsplit(url)
        if not parts.query:
            return 200, self.objects[unquote(parts.path).lstrip("/")]
        query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        assert query["list-type"] == "2"
        keys = sorted(k for k in self.objects if k.startswith(query["prefix"]))
        start = int(query.get("continuation-token", "0").rstrip("="))
        page = keys[start : start + 2]
        items = "".join(
            f"<Contents><Key>{k}</Key><ETag>&quot;{len(self.objects[k])}&quot;</ETag></Contents>"
            for k in page
        )
        more = start + 2 < len(keys)
        token = f"<NextContinuationToken>{start + 2}==</NextContinuationToken>" if more else ""
        flag = "true" if more else "false"
        return 200, (
            f"<ListBucketResult><IsTruncated>{flag}</IsTruncated>{items}{token}</ListBucketResult>"
        ).encode()


def _bucket(fake: FakeBucket, prefix: str = "tremor-reports") -> BucketSource:
    return BucketSource(
        "acme-chaos",
        region="eu-west-1",
        prefix=prefix,
        environ={"AWS_ACCESS_KEY_ID": "AKIDEXAMPLE", "AWS_SECRET_ACCESS_KEY": "s3cr3t"},
        http=fake,
        sleep=lambda s: None,
        clock=lambda: datetime(2026, 12, 21, tzinfo=timezone.utc),
    )


@pytest.mark.parametrize("prefix", ["tremor-reports", ""])
def test_a_bucket_is_listed_page_by_page(prefix: str) -> None:
    objects: dict[str, bytes] = {"tremor-reports/.tremor-write-check": b"ok"}
    expected = []
    base = f"{prefix}/" if prefix else ""
    for minutes in range(3):
        run = result(minutes=minutes)
        expected.append(f"demo/{run_name(run)}")
        for name, body in run_files(run).items():
            objects[f"{base}demo/{run_name(run)}/{name}"] = body
    fake = FakeBucket(objects)
    source = _bucket(fake, prefix)
    assert sorted(source.list()) == expected
    assert source.read(expected[0], "report.json") == run_files(result())["report.json"]
    assert {method for method, _ in fake.calls} == {"GET"}


def test_a_refused_bucket_names_the_problem_and_no_credential() -> None:
    fake = FakeBucket({})
    fake.status = 403
    with pytest.raises(SourceError, match="AccessDenied") as caught:
        _bucket(fake).list()
    assert "s3cr3t" not in str(caught.value)
