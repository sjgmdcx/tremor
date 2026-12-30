"""Feature 69: the web probing steps send fixed request sets from an attacker pod to the decoy."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections import Counter
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest

from tremor.attack_executor import STEP_CATALOGUE, run_steps
from tremor.attack_guard import Probe
from tremor.decoy_web import WEB_TARGET_NAME, make_server
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import (
    WEB_PROBE_SCRIPT,
    WEB_STEPS,
    request_set,
    web_probe_pod,
)

GROUP = "tremor.example.github.io"
NAMESPACE = "range"
DECOY_LABELS = {f"{GROUP}/attack-range": "decoys"}
PROBES = [
    Probe("this machine (SSH)", "10.0.2.2", 22, "unreachable"),
    Probe("the internet", "1.1.1.1", 443, "unreachable"),
]
CONTROL = [
    Probe("this machine (SSH)", "10.0.2.2", 22, "reachable"),
    Probe("the internet", "1.1.1.1", 443, "reachable"),
]
IMAGE = "example.invalid/tremor-runner:test"
POD_PATH = f"/api/v1/namespaces/{NAMESPACE}/pods"
TARGET_PATH = f"{POD_PATH}/{WEB_TARGET_NAME}"


def _query(path: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(path).query, keep_blank_values=True))


def test_the_five_web_steps_are_named_in_the_schema_and_catalogue() -> None:
    assert set(WEB_STEPS) <= set(ATTACK_STEPS)
    assert set(WEB_STEPS) <= set(STEP_CATALOGUE)
    assert len(WEB_STEPS) == 5


def test_path_guessing_asks_for_many_different_paths_that_do_not_exist() -> None:
    requests = request_set("web-path-guessing")
    paths = [r.path for r in requests]
    assert all(r.method == "GET" for r in requests)
    assert len(set(paths)) == len(paths) >= 20
    assert "/" not in paths


def test_quote_checks_send_one_value_with_several_endings() -> None:
    # quote-probing needs the same base value with two or more different endings.
    values = [_query(r.path)["q"] for r in request_set("web-quote-checks")]
    bases: dict[str, set[str]] = {}
    for value in values:
        for ending in ("'+'", "''", '""', "'"):
            if value.endswith(ending) and len(value) > len(ending):
                bases.setdefault(value[: -len(ending)], set()).add(ending)
                break
    assert any(len(endings) >= 2 for endings in bases.values())


def test_json_body_probing_varies_the_body_size_over_many_refused_posts() -> None:
    # body-probing needs twelve refused POSTs to one path, with four or more different lengths.
    requests = request_set("web-json-body-probing")
    assert all(r.method == "POST" and r.path.startswith("/api/") for r in requests)
    assert len({r.path for r in requests}) == 1
    lengths = {len(r.body or "") for r in requests}
    assert len(requests) >= 12
    assert len(lengths) >= 4


def test_sql_injection_confirmation_sends_the_shapes_the_rule_reads() -> None:
    # injection-probing needs three or more values that read as SQL code.
    values = [unquote(_query(r.path)["q"]) for r in request_set("web-sql-injection-confirm")]
    shapes: list[Callable[[str], bool]] = [
        lambda v: "union select" in v.lower(),
        lambda v: "' or '" in v.lower() or "' and '" in v.lower() or " or 1=1" in v.lower(),
    ]
    assert len(values) >= 3
    assert sum(any(shape(v) for shape in shapes) for v in values) >= 3


def test_homoglyph_input_sends_lookalike_characters() -> None:
    paths = [r.path for r in request_set("web-homoglyph-input")]
    decoded = [unquote(path) for path in paths]
    assert any(any(ord(ch) > 127 for ch in path) for path in decoded)
    assert all(path.startswith("/") for path in paths)


def test_the_probe_script_runs_every_request_against_the_decoy_site() -> None:
    server = make_server("127.0.0.1", 0, lambda _line: None)
    host, port = str(server.server_address[0]), int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        requests = request_set("web-quote-checks")
        payload = json.dumps([[r.method, r.path, r.body] for r in requests])
        out = subprocess.run(  # noqa: S603
            [sys.executable, "-I", "-c", WEB_PROBE_SCRIPT, payload, host, str(port)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    finally:
        server.shutdown()
        server.server_close()
    lines = [json.loads(line) for line in out.stdout.splitlines() if line.strip()]
    assert [(line["method"], line["path"]) for line in lines] == [
        (r.method, r.path) for r in requests
    ]
    assert Counter(line["status"] for line in lines) == Counter(404 for _ in requests)


def test_the_attacker_pod_is_labelled_unprivileged_and_runs_once() -> None:
    pod = web_probe_pod(
        NAMESPACE,
        name="tremor-web-1",
        image=IMAGE,
        api_group=GROUP,
        step="web-path-guessing",
        target_ip="10.1.2.3",
        port=8080,
    )
    assert pod["metadata"]["labels"] == {f"{GROUP}/attack-role": "attacker"}
    assert pod["spec"]["restartPolicy"] == "Never"
    assert pod["spec"]["automountServiceAccountToken"] is False
    container = pod["spec"]["containers"][0]
    assert container["securityContext"]["privileged"] is False
    assert "10.1.2.3" in container["command"]
    assert "8080" in container["command"]


class FakeCluster:
    """Answers the runner's requests for the web target and the attacker pod."""

    def __init__(self, *, create: int = 201, delete: int = 200, phase: str = "Succeeded") -> None:
        self.create = create
        self.delete = delete
        self.phase = phase
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.pod_name = ""

    def send(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        self.calls.append((method, path, body))
        if method == "GET" and path == TARGET_PATH:
            return 200, json.dumps({"status": {"podIP": "10.1.2.3", "phase": "Running"}})
        if method == "POST" and path == POD_PATH:
            self.pod_name = body["metadata"]["name"] if body else ""
            return self.create, "{}"
        if method == "GET" and path.endswith("/log"):
            lines = [
                json.dumps({"method": "GET", "path": "/a", "status": 404}),
                json.dumps({"method": "GET", "path": "/b", "status": 404}),
            ]
            return 200, "\n".join(lines)
        if method == "GET" and self.pod_name and path.endswith(self.pod_name):
            return 200, json.dumps({"status": {"phase": self.phase, "podIP": "10.9.9.9"}})
        if method == "DELETE":
            return self.delete, "{}"
        return 404, "{}"


def _run(cluster: FakeCluster, step: str, **kwargs: Any) -> Any:
    return run_steps(
        lambda *_a: (403, ""),
        NAMESPACE,
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=[step],
        runner_send=cluster.send,
        attacker_image=IMAGE,
        pause=lambda _s: None,
        **kwargs,
    )


def test_a_web_step_runs_from_an_attacker_pod_and_deletes_it() -> None:
    cluster = FakeCluster()
    kept: list[str] = []
    result = _run(cluster, "web-path-guessing", keep_log=kept.append)
    # The decoy site's own log is kept too, as it goes when the range is removed.
    assert ("GET", f"{TARGET_PATH}/log") in [(m, p) for m, p, _ in cluster.calls]
    assert len(kept) == 1
    step = result.steps[0]
    assert (step.step, step.status, step.outcome) == ("web-path-guessing", 201, "allowed")
    assert step.source == "10.9.9.9"
    assert "2 requests" in step.detail
    methods = [(m, p) for m, p, _ in cluster.calls]
    assert ("POST", POD_PATH) in methods
    assert ("DELETE", f"{POD_PATH}/{cluster.pod_name}") in methods


def test_a_web_step_is_skipped_and_said_so_without_a_runner_or_image() -> None:
    cluster = FakeCluster()
    no_runner = run_steps(
        lambda *_a: (403, ""),
        NAMESPACE,
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["web-path-guessing"],
        attacker_image=IMAGE,
    )
    assert no_runner.skipped == ["web-path-guessing"]
    no_image = run_steps(
        lambda *_a: (403, ""),
        NAMESPACE,
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["web-path-guessing"],
        runner_send=cluster.send,
    )
    assert no_image.skipped == ["web-path-guessing"]
    assert not any(m == "POST" for m, _p, _b in cluster.calls)


def test_a_web_step_with_no_target_address_creates_nothing() -> None:
    cluster = FakeCluster()
    original = cluster.send

    def no_address(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        if path == TARGET_PATH:
            return 404, "{}"
        return original(method, path, body)

    cluster.send = no_address  # type: ignore[method-assign]
    result = _run(cluster, "web-path-guessing")
    step = result.steps[0]
    assert step.outcome == "error"
    assert "no address" in step.detail
    assert not any(m == "POST" for m, _p, _b in cluster.calls)


def test_the_attacker_pod_is_deleted_even_when_it_fails() -> None:
    cluster = FakeCluster(phase="Failed")
    result = _run(cluster, "web-quote-checks")
    assert "DELETE" in [m for m, _p, _b in cluster.calls]
    assert "cleanup 200" in result.steps[0].detail


@pytest.mark.parametrize("step", WEB_STEPS)
def test_every_web_request_stays_on_the_decoy_site(step: str) -> None:
    for request in request_set(step):
        assert request.path.startswith("/")
        assert "://" not in request.path


def test_a_web_step_is_judged_by_the_address_of_its_attacker_pod() -> None:
    from tremor.attack_judge import verdict

    record = {
        "namespace": NAMESPACE,
        "startedAt": "2026-12-29T10:00:00Z",
        "finishedAt": "2026-12-29T10:00:30Z",
        "steps": [
            {"step": "web-path-guessing", "status": 201, "sourceAddress": "10.9.9.9"},
        ],
    }
    account = f"account system:serviceaccount:{NAMESPACE}:tremor-decoy"
    seen = [
        {
            "source": "10.9.9.9",
            "rule": "path-guessing",
            "first": "2026-12-29T10:00:05Z",
            "last": "2026-12-29T10:00:06Z",
        },
    ]
    other = [
        {
            "source": "10.7.7.7",
            "rule": "path-guessing",
            "first": "2026-12-29T10:00:05Z",
            "last": "2026-12-29T10:00:06Z",
        },
    ]
    assert verdict(record, seen, account)["steps"][0]["detection"] == "noticed"
    judged = verdict(record, other, account)
    assert judged["steps"][0]["detection"] == "missed"
    assert judged["verdict"] == "refuted"


def test_homoglyph_input_is_not_watched_until_artex_has_a_rule_for_it() -> None:
    from tremor.attack_judge import verdict

    record = {
        "namespace": NAMESPACE,
        "startedAt": "2026-12-29T10:00:00Z",
        "finishedAt": "2026-12-29T10:00:30Z",
        "steps": [{"step": "web-homoglyph-input", "status": 201, "sourceAddress": "10.9.9.9"}],
    }
    judged = verdict(record, [], f"account system:serviceaccount:{NAMESPACE}:tremor-decoy")
    assert judged["steps"][0]["detection"] == "not watched"
    assert judged["verdict"] == "upheld"


def test_the_decoy_site_answers_a_post_to_its_api_with_a_400_and_logs_it() -> None:
    import urllib.error
    import urllib.request

    lines: list[str] = []
    server = make_server("127.0.0.1", 0, lines.append)
    host, port = str(server.server_address[0]), int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://{host}:{port}/api/v1/accounts",
            data=b'{"probe": "xx"}',
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as api_error:
            urllib.request.urlopen(req, timeout=5)  # noqa: S310
        assert api_error.value.code == 400
        plain = urllib.request.Request(f"http://{host}:{port}/", data=b"x", method="POST")
        with pytest.raises(urllib.error.HTTPError) as plain_error:
            urllib.request.urlopen(plain, timeout=5)  # noqa: S310
        assert plain_error.value.code == 405
    finally:
        server.shutdown()
        server.server_close()
    records = [json.loads(line) for line in lines]
    assert [(r["method"], r["uri"], r["status"]) for r in records] == [
        ("POST", "/api/v1/accounts", 400),
        ("POST", "/", 405),
    ]
    assert records[0]["contentLength"] == "15"
