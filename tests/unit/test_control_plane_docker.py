"""The docker CLI shell used for control-plane faults: exact commands, quoting and errors."""

from __future__ import annotations

import subprocess

import pytest

from tremor.engines.base import EngineError
from tremor.engines.control_plane import DockerNodeShell


class Recorder:
    def __init__(self, *outputs: tuple[int, str]) -> None:
        self.outputs = list(outputs) or [(0, "")]
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        code, out = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="boom" if code else "")


def test_labels_come_from_docker_inspect() -> None:
    rec = Recorder((0, '{"io.x-k8s.kind.cluster":"tremor","io.x-k8s.kind.role":"control-plane"}'))
    labels = DockerNodeShell(run=rec).labels("tremor-control-plane")
    assert labels["io.x-k8s.kind.cluster"] == "tremor"
    assert rec.calls == [
        ["docker", "inspect", "--format", "{{json .Config.Labels}}", "tremor-control-plane"]
    ]


def test_move_runs_a_guarded_mv_in_the_container() -> None:
    rec = Recorder((0, "moved\n"))
    moved = DockerNodeShell(run=rec).move_if_present("n1", "/a/b.yaml", "/c/d.yaml")
    assert moved
    argv = rec.calls[0]
    assert argv[:5] == ["docker", "exec", "n1", "sh", "-c"]
    assert "if [ -e /a/b.yaml ]" in argv[5]
    assert "mkdir -p /c" in argv[5]
    assert "mv /a/b.yaml /c/d.yaml" in argv[5]


def test_move_reports_nothing_to_move() -> None:
    assert not DockerNodeShell(run=Recorder((0, ""))).move_if_present("n1", "/a", "/b/c")


def test_backstop_is_detached_and_sleeps_first() -> None:
    rec = Recorder()
    DockerNodeShell(run=rec).start_backstop("n1", 120, "/p/x.yaml", "/m/x.yaml")
    argv = rec.calls[0]
    assert argv[:6] == ["docker", "exec", "-d", "n1", "sh", "-c"]
    assert argv[6].startswith("sleep 120; ")
    assert "mv /p/x.yaml /m/x.yaml" in argv[6]


def test_list_dir_of_a_missing_directory_is_empty() -> None:
    assert DockerNodeShell(run=Recorder((0, ""))).list_dir("n1", "/nope") == []


def test_list_dir_entries() -> None:
    shell = DockerNodeShell(run=Recorder((0, "b.yaml\na.yaml\n")))
    assert shell.list_dir("n1", "/p") == ["a.yaml", "b.yaml"]


def test_paths_are_quoted() -> None:
    rec = Recorder((0, "no\n"))
    DockerNodeShell(run=rec).exists("n1", "/a b/$(x)")
    assert "'/a b/$(x)'" in rec.calls[0][5]


def test_non_zero_exit_is_an_engine_error() -> None:
    with pytest.raises(EngineError, match="exited 1"):
        DockerNodeShell(run=Recorder((1, ""))).labels("missing")


def test_missing_docker_binary_is_an_engine_error() -> None:
    def run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("docker")

    with pytest.raises(EngineError):
        DockerNodeShell(run=run).labels("n1")


def test_manual_command_is_plain_docker_exec() -> None:
    assert (
        DockerNodeShell().manual_move("n1", "/p/x.yaml", "/m/x.yaml")
        == "docker exec n1 mv /p/x.yaml /m/x.yaml"
    )
