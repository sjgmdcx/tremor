"""tremor run records which cluster it ran on and holds a context name to its pin."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.cluster import ClusterIdentityError
from tremor.toolconfig import CONFIG_ENV

from .fakes import FakeClock, FakeEngine, FakeProber

UID = "3f1c2a34-9b1d-4a53-8a70-0f6f3d1f6f10"
OTHER = "aaaaaaaa-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    clock = FakeClock()
    fake = FakeEngine()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": fake)
    monkeypatch.setattr(cli, "build_node_engine", lambda context, exp, config: fake)
    return fake


@pytest.fixture
def exp_file(tmp_path: Path, valid_yaml: str) -> Path:
    path = tmp_path / "exp.yaml"
    path.write_text(valid_yaml, encoding="utf-8")
    return path


@pytest.fixture
def node_file(tmp_path: Path, valid_yaml: str) -> Path:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": "node-drain"}
    data["nodes"] = {"names": ["worker-1"]}
    path = tmp_path / "node.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.fixture
def allow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    def write(*entries: object) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump({"allowedContexts": list(entries)}), encoding="utf-8")
        path.chmod(0o600)
        monkeypatch.setenv(CONFIG_ENV, str(path))

    write()
    return write


def _cluster(monkeypatch: pytest.MonkeyPatch, uid: str | None) -> list[str | None]:
    calls: list[str | None] = []

    def read(context: str | None) -> str:
        calls.append(context)
        if uid is None:
            raise ClusterIdentityError("cannot read it: 403 Forbidden")
        return uid

    monkeypatch.setattr(cli, "read_cluster_uid", read)
    return calls


def _run(path: Path, tmp_path: Path, *extra: str) -> tuple[int, dict[str, Any] | None, str]:
    reports = tmp_path / "reports"
    code = cli.main(["run", str(path), "--yes", "--report-dir", str(reports), *extra])
    found = list(reports.rglob("report.json"))
    if not found:
        return code, None, ""
    data = json.loads(found[0].read_text(encoding="utf-8"))
    return code, data, found[0].with_name("report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_the_report_records_the_cluster(
    exp_file: Path,
    tmp_path: Path,
    allow: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    extra: list[str],
) -> None:
    calls = _cluster(monkeypatch, UID)
    code, data, text = _run(exp_file, tmp_path, "--context", "kind-tremor", *extra)
    assert code == 0
    assert data is not None
    assert data["clusterUid"] == UID
    assert f"| Cluster UID | `{UID}` |" in text
    assert calls == ["kind-tremor"]


def test_an_unreadable_identity_does_not_stop_a_run_that_needs_no_pin(
    exp_file: Path,
    tmp_path: Path,
    allow: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _cluster(monkeypatch, None)
    code, data, text = _run(exp_file, tmp_path, "--context", "kind-tremor")
    assert code == 0
    assert data is not None
    assert data["clusterUid"] is None
    assert "| Cluster UID | not recorded |" in text
    assert "403 Forbidden" in capsys.readouterr().err


@pytest.mark.parametrize("uid", [OTHER, None])
def test_a_renamed_context_is_refused_for_every_fault(
    exp_file: Path,
    tmp_path: Path,
    allow: Callable[..., None],
    engine: FakeEngine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    uid: str | None,
) -> None:
    """staging is pinned, and the kubeconfig's staging now points somewhere else."""
    allow({"name": "staging", "clusterUid": UID})
    _cluster(monkeypatch, uid)
    monkeypatch.setattr(cli, "build_engine", lambda *a: pytest.fail("engine was built"))
    code, data, _ = _run(exp_file, tmp_path, "--context", "staging")
    assert code == 2
    assert data is None
    assert "nothing was run" in capsys.readouterr().err


def test_a_pin_covers_the_current_context_too(
    exp_file: Path,
    tmp_path: Path,
    allow: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allow({"name": "staging", "clusterUid": UID})
    _cluster(monkeypatch, OTHER)
    monkeypatch.setattr(cli, "current_context", lambda: "staging")
    assert _run(exp_file, tmp_path)[0] == 2


def test_a_node_fault_may_be_allowed_by_uid_alone(
    node_file: Path,
    tmp_path: Path,
    allow: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allow({"clusterUid": UID})
    calls = _cluster(monkeypatch, UID)
    code, data, _ = _run(node_file, tmp_path, "--context", "whatever-i-called-it")
    assert code == 0
    assert data is not None
    assert data["clusterUid"] == UID
    assert calls == ["whatever-i-called-it"], "one read serves the check and the record"


def test_a_node_fault_on_another_cluster_is_refused(
    node_file: Path,
    tmp_path: Path,
    allow: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    allow({"clusterUid": UID})
    _cluster(monkeypatch, OTHER)
    code, data, _ = _run(node_file, tmp_path, "--context", "whatever-i-called-it")
    assert code == 2
    assert data is None
    assert OTHER in capsys.readouterr().err


def test_the_prompt_names_the_cluster(
    exp_file: Path,
    allow: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _cluster(monkeypatch, UID)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert cli.main(["run", str(exp_file), "--context", "kind-tremor"]) == 2
    assert UID in capsys.readouterr().out
