"""The clean-up timer: takes a run's toxic away if the run did not."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from tremor.toxic_timer import timer_job

from tremor import cli, toxic_timer

from .psa import restricted_violations

NOW = datetime(2027, 1, 4, 12, 0, tzinfo=timezone.utc)


class Toxiproxy:
    """The part of a Toxiproxy API that the timer uses, over real HTTP."""

    def __init__(self) -> None:
        self.toxics = {"tremor-a", "somebody-elses"}
        self.failures = 0
        self.calls: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                outer.calls.append((self.command, self.path))
                code = outer.answer(self.command, self.path)
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_DELETE = _answer

            def log_message(self, *_: Any) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, method: str, path: str) -> int:
        if self.failures:
            self.failures -= 1
            return 500
        if path == "/proxies/redis":
            return 200
        name = path.removeprefix("/proxies/redis/toxics/")
        if method != "DELETE" or name not in self.toxics:
            return 404
        self.toxics.remove(name)
        return 204


@pytest.fixture
def toxiproxy() -> Iterator[Toxiproxy]:
    found = Toxiproxy()
    yield found
    found.server.shutdown()
    found.server.server_close()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Time stands still but for sleeps, which are listed."""
    slept: list[float] = []
    monkeypatch.setattr(toxic_timer, "_now", lambda: NOW + timedelta(seconds=sum(slept)))
    monkeypatch.setattr(toxic_timer, "_sleep", slept.append)
    return slept


def _run(*urls: str, toxic: str = "tremor-a", extra: tuple[str, ...] = ()) -> int:
    until = (NOW + timedelta(seconds=90)).isoformat()
    argv = ["toxic-timer", "--until", until, "--proxy", "redis", "--toxic", toxic]
    for url in urls:
        argv += ["--api", url]
    return cli.main([*argv, *extra])


def test_it_waits_and_then_takes_its_own_toxic_away(
    toxiproxy: Toxiproxy, clock: list[float]
) -> None:
    assert _run(toxiproxy.url) == 0
    assert sum(clock) >= 90
    assert toxiproxy.toxics == {"somebody-elses"}
    assert toxiproxy.calls == [("DELETE", "/proxies/redis/toxics/tremor-a")]


def test_a_toxic_that_is_gone_already_is_fine(toxiproxy: Toxiproxy) -> None:
    toxiproxy.toxics.clear()
    assert _run(toxiproxy.url) == 0


def test_a_restarted_timer_whose_time_has_passed_acts_at_once(
    toxiproxy: Toxiproxy, monkeypatch: pytest.MonkeyPatch, clock: list[float]
) -> None:
    monkeypatch.setattr(toxic_timer, "_now", lambda: NOW + timedelta(hours=1))
    assert _run(toxiproxy.url) == 0
    assert clock == []


def test_it_tries_again_after_an_error(toxiproxy: Toxiproxy) -> None:
    toxiproxy.failures = 3
    assert _run(toxiproxy.url) == 0
    assert "tremor-a" not in toxiproxy.toxics


def test_one_pod_that_is_gone_does_not_keep_the_toxic_in_another(
    toxiproxy: Toxiproxy, capsys: Any
) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        gone = f"http://127.0.0.1:{unused.getsockname()[1]}"
        assert _run(gone, toxiproxy.url) == 1
    assert "tremor-a" not in toxiproxy.toxics
    assert gone in capsys.readouterr().err


def test_the_check_reads_and_changes_nothing(toxiproxy: Toxiproxy, clock: list[float]) -> None:
    assert _run(toxiproxy.url, extra=("--check",)) == 0
    assert toxiproxy.calls == [("GET", "/proxies/redis")]
    assert clock == []


def test_the_check_fails_when_it_cannot_reach_a_pod(toxiproxy: Toxiproxy) -> None:
    """Then the timer could not clear anything, so there must be no fault."""
    toxiproxy.failures = 1000
    assert _run(toxiproxy.url, extra=("--check",)) == 1


@pytest.mark.parametrize("toxic", ["somebody-elses", "tremor-../../reset", "tremor-a?x"])
def test_it_takes_away_nothing_but_tremors_toxics(toxiproxy: Toxiproxy, toxic: str) -> None:
    with pytest.raises(SystemExit):
        _run(toxiproxy.url, toxic=toxic)
    assert toxiproxy.calls == []


def _job(**kw: Any) -> dict[str, Any]:
    settings: dict[str, Any] = {
        "name": "tremor-a",
        "namespace": "tremor-system",
        "image": "ghcr.io/example/tremor-runner:1",
        "service_account": None,
        "labels": {"x": "y"},
        "seconds": 300,
        "until": NOW,
        "proxy": "redis",
        "toxic": "tremor-a",
        "apis": ["http://10.0.0.1:8474"],
    }
    return timer_job(**{**settings, **kw})


def test_the_job_has_no_rights_and_passes_pod_security_restricted() -> None:
    for account in (None, "tremor-job"):
        pod = _job(service_account=account)["spec"]["template"]["spec"]
        assert pod["automountServiceAccountToken"] is False
        assert pod.get("serviceAccountName") == account
        assert "volumes" not in pod
        assert restricted_violations(pod) == []
        for container in (*pod["containers"], *pod["initContainers"]):
            assert not container.keys() & {"env", "envFrom", "command", "volumeMounts"}


def test_the_job_survives_a_lost_node_and_ends_in_time() -> None:
    spec = _job()["spec"]
    assert spec["backoffLimit"] >= 3
    assert spec["activeDeadlineSeconds"] > 300 + toxic_timer.RETRY_SECONDS
    assert spec["ttlSecondsAfterFinished"] > 0


def test_the_job_can_be_told_from_a_run(toxiproxy: Toxiproxy) -> None:
    """The network policy, the job guard and the runner all go by this label."""
    job = _job()
    for labels in (job["metadata"]["labels"], job["spec"]["template"]["metadata"]["labels"]):
        assert labels["app.kubernetes.io/component"] == "toxic-timer"
        assert labels["app.kubernetes.io/managed-by"] == "tremor"
    assert json.dumps(job)
