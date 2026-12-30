"""Feature 71: network steps, from an attacker pod to a listener inside the decoy namespace.

Feature 79 (``net-exfil-dns``, ``net-exfil-upload``) is tested here too: it is the same
attacker pod and the same listener, carrying a fixed, obviously fake data sample instead of
the noise the other steps send.
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tremor.attack_executor import STEP_CATALOGUE, run_steps
from tremor.attack_guard import Probe
from tremor.attack_judge import verdict
from tremor.attack_report import run_and_report, split_logs
from tremor.decoy_net import (
    DNS_PORT,
    HTTP_PORT,
    NET_TARGET_NAME,
    OPEN_PORTS,
    SCAN_PORTS,
    Listener,
    net_target_plan,
)
from tremor.net_probes import (
    FAKE_EXFIL_SAMPLE,
    NET_PROBE_SCRIPT,
    NET_STEPS,
    actions,
    net_probe_pod,
)
from tremor.schema import ATTACK_STEPS

GROUP = "tremor.example.github.io"
NAMESPACE = "range"
DECOY_LABELS = {f"{GROUP}/attack-range": "decoys"}
PROBES = [Probe("the internet", "1.1.1.1", 443, "unreachable")]
CONTROL = [Probe("the internet", "1.1.1.1", 443, "reachable")]
IMAGE = "example.invalid/tremor-runner:test"
POD_PATH = f"/api/v1/namespaces/{NAMESPACE}/pods"
TARGET_PATH = f"{POD_PATH}/{NET_TARGET_NAME}"
ACCOUNT = f"account system:serviceaccount:{NAMESPACE}:tremor-decoy"

NET_LINE = json.dumps(
    {
        "time": "2026-12-29T10:00:05.000Z",
        "source": "10.9.9.9",
        "destination": "10.1.2.3",
        "port": 8000,
        "protocol": "tcp",
        "action": "allowed",
    }
)
DNS_LINE = json.dumps(
    {
        "ts": 1.5,
        "id.orig_h": "10.9.9.9",
        "id.resp_h": "10.1.2.3",
        "id.resp_p": 5353,
        "proto": "udp",
        "query": "a.tremor-decoy.invalid",
        "qtype_name": "A",
    }
)


def test_the_network_steps_are_named_in_the_schema_and_catalogue() -> None:
    assert set(NET_STEPS) == {
        "net-port-scan",
        "net-service-scan",
        "net-outbound-call",
        "net-callback",
        "net-dns-lookups",
        "net-exfil-dns",
        "net-exfil-upload",
    }
    assert set(NET_STEPS) <= set(ATTACK_STEPS)
    assert set(NET_STEPS) <= set(STEP_CATALOGUE)


def test_the_port_scan_tries_enough_open_ports_for_the_scan_rule() -> None:
    # ARTEXXETRA's port-scan rule needs 20 different ports on one machine.
    ports = [a[1] for a in actions("net-port-scan")]
    assert ports == list(SCAN_PORTS)
    assert len(set(ports) & set(OPEN_PORTS)) >= 20


def test_the_dns_step_asks_for_many_long_names_under_a_reserved_domain() -> None:
    # dns-tunnel needs 30 different names of 50 characters or more under one domain.
    names = [a[2] for a in actions("net-dns-lookups")]
    assert len(set(names)) == len(names) >= 30
    for name in names:
        assert len(name) >= 50
        assert name.endswith(".tremor-decoy.invalid")
        assert max(len(label) for label in name.split(".")) <= 63


def test_the_fake_sample_is_small_fixed_and_obviously_fake() -> None:
    # Nothing is read from the cluster or the machine: the bytes are a repository constant.
    assert b"FAKE" in FAKE_EXFIL_SAMPLE
    assert b".invalid" in FAKE_EXFIL_SAMPLE  # the made-up emails use a reserved domain too
    assert len(FAKE_EXFIL_SAMPLE) < 1024


def test_the_exfil_dns_step_carries_the_fake_sample_not_noise() -> None:
    # Same shape as net-dns-lookups (dns-tunnel needs 30+ names of 50+ characters under one
    # domain), but the labels decode back to the fake sample instead of random hashes.
    names = [a[2] for a in actions("net-exfil-dns")]
    assert len(set(names)) == len(names) >= 30
    chunks = []
    for name in names:
        assert len(name) >= 50
        assert name.endswith(".exfil.tremor-decoy.invalid")
        assert max(len(label) for label in name.split(".")) <= 63
        chunk = name.split(".", 1)[0].split("-", 1)[1]
        if chunk not in chunks:
            chunks.append(chunk)
    joined = "".join(chunks).upper()
    decoded = base64.b32decode(joined + "=" * ((-len(joined)) % 8))
    assert decoded.startswith(FAKE_EXFIL_SAMPLE)


def test_the_exfil_upload_step_sends_the_fake_sample_whole() -> None:
    # net-outbound-call sends meaningless padding; this sends the real (fake) sample, so
    # the two are a different attack story even where no rule tells them apart.
    (action,) = actions("net-exfil-upload")
    kind, port, method, path, payload = action
    assert (kind, port, method, path) == ("raw-http", HTTP_PORT, "POST", "/exfil")
    assert base64.b64decode(payload) == FAKE_EXFIL_SAMPLE


@pytest.mark.parametrize("step", NET_STEPS)
def test_no_action_names_a_destination(step: str) -> None:
    # The runner supplies the only address. A request set holds ports, paths and names.
    for action in actions(step):
        assert action[0] in {"connect", "banner", "http", "raw-http", "dns"}
        assert not any("://" in str(part) for part in action)


def test_the_probe_script_talks_to_the_listener_and_the_listener_logs_it() -> None:
    lines: list[str] = []
    listener = Listener("127.0.0.1", lines.append, address="127.0.0.1")
    listener.start(tcp_ports=[0, 0], http_port=0, dns_port=0)
    try:
        banner_port, other_port = listener.tcp_ports
        sent = [
            ["connect", banner_port],
            ["banner", other_port],
            ["http", listener.http_port, "GET", "/callback/tremor", 0],
            ["http", listener.http_port, "POST", "/upload", 64],
            ["dns", listener.dns_port, "x.tremor-decoy.invalid"],
        ]
        out = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-I",
                "-c",
                NET_PROBE_SCRIPT,
                json.dumps(sent),
                "127.0.0.1",
                str(listener.http_port),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    finally:
        listener.stop()
    answers = [json.loads(line) for line in out.stdout.splitlines()]
    assert [a["status"] for a in answers] == ["ok"] * len(sent)
    split = split_logs("\n".join(lines))
    net, sensor = split["net"], split["sensor"]
    flows = [json.loads(line) for line in net]
    assert {f["port"] for f in flows} >= {banner_port, other_port, listener.http_port}
    assert all(f["source"] == "127.0.0.1" and f["destination"] == "127.0.0.1" for f in flows)
    assert all(f["protocol"] == "tcp" and f["action"] == "allowed" for f in flows)
    assert all(f["time"].endswith("Z") for f in flows)
    (lookup,) = [json.loads(line) for line in sensor]
    assert lookup["query"] == "x.tremor-decoy.invalid"
    assert lookup["id.orig_h"] == "127.0.0.1"
    assert lookup["id.resp_p"] == listener.dns_port
    assert isinstance(lookup["ts"], float)


def test_the_probe_script_sends_the_raw_exfil_upload_body_whole() -> None:
    # Unlike "http", "raw-http" sends the literal bytes given, not size-based padding.
    received: list[bytes] = []
    real_http = Listener._http

    def spying_http(self: Listener, conn: Any) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(4096)
        head, _, body = data.partition(b"\r\n\r\n")
        wanted = int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0])
        while len(body) < wanted:
            body += conn.recv(4096)
        if wanted:  # only the upload has a body; the warm-up GET /healthz does not
            received.append(body)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\nok\n")

    Listener._http = spying_http  # type: ignore[method-assign]
    try:
        listener = Listener("127.0.0.1", lambda _line: None, address="127.0.0.1")
        listener.start(tcp_ports=[], http_port=0, dns_port=0)
        try:
            # The action names the real HTTP_PORT; swap in the listener's own test port,
            # since its payload (what is under test here) does not depend on which port.
            (action,) = actions("net-exfil-upload")
            test_action: list[Any] = [
                listener.http_port if i == 1 else part for i, part in enumerate(action)
            ]
            out = subprocess.run(  # noqa: S603
                [
                    sys.executable,
                    "-I",
                    "-c",
                    NET_PROBE_SCRIPT,
                    json.dumps([test_action]),
                    "127.0.0.1",
                    str(listener.http_port),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
        finally:
            listener.stop()
    finally:
        Listener._http = real_http  # type: ignore[method-assign]
    answers = [json.loads(line) for line in out.stdout.splitlines()]
    assert [a["status"] for a in answers] == ["ok"]
    assert received == [FAKE_EXFIL_SAMPLE]


def test_flow_and_dns_lines_are_not_mistaken_for_other_logs() -> None:
    # A flow line has an "action" too, so it must not land in the application log.
    split = split_logs("\n".join([NET_LINE, "not json", DNS_LINE, "[1]"]))
    assert split == {"app": [], "web": [], "net": [NET_LINE], "sensor": [DNS_LINE]}


def test_the_listener_is_unprivileged_and_only_attackers_reach_it() -> None:
    pod, ingress, egress = net_target_plan(NAMESPACE, api_group=GROUP, image=IMAGE)
    spec = pod["spec"]
    assert spec["automountServiceAccountToken"] is False
    security = spec["containers"][0]["securityContext"]
    assert security["privileged"] is False
    assert security["runAsNonRoot"] is True
    attacker = {"matchLabels": {f"{GROUP}/attack-role": "attacker"}}
    ports = [
        {"protocol": "TCP", "port": SCAN_PORTS[0], "endPort": SCAN_PORTS[-1]},
        {"protocol": "UDP", "port": DNS_PORT},
    ]
    assert ingress["spec"]["ingress"] == [{"from": [{"podSelector": attacker}], "ports": ports}]
    assert egress["spec"]["podSelector"] == attacker
    (rule,) = egress["spec"]["egress"]
    assert rule["ports"] == ports
    assert rule["to"] == [{"podSelector": {"matchLabels": pod["metadata"]["labels"]}}]


def test_the_attacker_pod_is_labelled_unprivileged_and_runs_once() -> None:
    pod = net_probe_pod(
        NAMESPACE,
        name="attack-net-port-scan",
        image=IMAGE,
        api_group=GROUP,
        step="net-port-scan",
        target_ip="10.1.2.3",
    )
    assert pod["metadata"]["labels"] == {f"{GROUP}/attack-role": "attacker"}
    assert pod["spec"]["restartPolicy"] == "Never"
    assert pod["spec"]["automountServiceAccountToken"] is False
    assert pod["spec"]["containers"][0]["command"][-2:] == ["10.1.2.3", str(HTTP_PORT)]


class FakeCluster:
    """Answers the runner's requests for the listener and the attacker pod."""

    def __init__(self, *, target_ip: str = "10.1.2.3") -> None:
        self.target_ip = target_ip
        self.calls: list[tuple[str, str]] = []
        self.pod_name = ""

    def send(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        self.calls.append((method, path))
        if method == "GET" and path == TARGET_PATH:
            return 200, json.dumps({"status": {"podIP": self.target_ip}})
        if method == "GET" and path == f"{TARGET_PATH}/log":
            return 200, f"{NET_LINE}\n{DNS_LINE}\n"
        if method == "POST" and path == POD_PATH:
            self.pod_name = body["metadata"]["name"] if body else ""
            return 201, "{}"
        if method == "GET" and path.endswith("/log"):
            return 200, json.dumps({"action": "connect", "status": "ok"})
        if method == "GET" and self.pod_name and path.endswith(self.pod_name):
            return 200, json.dumps({"status": {"phase": "Succeeded", "podIP": "10.9.9.9"}})
        if method == "DELETE":
            return 200, "{}"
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


def test_a_network_step_runs_from_an_attacker_pod_and_keeps_the_listeners_log() -> None:
    cluster = FakeCluster()
    logs: list[str] = []
    result = _run(cluster, "net-port-scan", keep_log=logs.append)
    step = result.steps[0]
    assert (step.step, step.status, step.outcome) == ("net-port-scan", 201, "allowed")
    assert step.source == "10.9.9.9"
    assert ("DELETE", f"{POD_PATH}/{cluster.pod_name}") in cluster.calls
    assert logs == [f"{NET_LINE}\n{DNS_LINE}\n"]
    assert "listener logged 1 connections and 1 lookups" in step.detail


def test_a_network_step_is_skipped_without_a_runner() -> None:
    result = run_steps(
        lambda *_a: (403, ""),
        NAMESPACE,
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["net-port-scan"],
        attacker_image=IMAGE,
    )
    assert result.skipped == ["net-port-scan"]


@pytest.mark.parametrize("address", ["1.1.1.1", "not-an-address", "decoy.example"])
def test_nothing_is_sent_to_an_address_outside_the_cluster(address: str) -> None:
    cluster = FakeCluster(target_ip=address)
    step = _run(cluster, "net-outbound-call").steps[0]
    assert step.outcome == "error"
    assert "nothing was sent" in step.detail
    assert not any(method == "POST" for method, _path in cluster.calls)


def test_the_report_names_the_logs_written_beside_it(tmp_path: Path) -> None:
    cluster = FakeCluster()
    path = run_and_report(
        "net-port-scan",
        lambda *_a: (403, ""),
        NAMESPACE,
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        experiment="scan",
        report_dir=tmp_path,
        network_log=tmp_path / "network-scan.jsonl",
        runner_send=cluster.send,
        attacker_image=IMAGE,
    )
    record = json.loads(path.read_text())
    assert record["logs"] == {
        "net": str(tmp_path / "net-scan.jsonl"),
        "sensor": str(tmp_path / "sensor-scan.jsonl"),
    }
    assert (tmp_path / "net-scan.jsonl").read_text() == NET_LINE + "\n"
    assert (tmp_path / "sensor-scan.jsonl").read_text() == DNS_LINE + "\n"


@pytest.mark.parametrize(
    ("step", "rule"),
    [
        ("net-port-scan", "port-scan"),
        ("net-dns-lookups", "dns-tunnel"),
        ("net-exfil-dns", "dns-tunnel"),
    ],
)
def test_the_scan_and_dns_steps_are_judged_by_their_rules(step: str, rule: str) -> None:
    record = {
        "startedAt": "2026-12-29T10:00:00Z",
        "finishedAt": "2026-12-29T10:00:30Z",
        "steps": [{"step": step, "status": 201, "sourceAddress": "10.9.9.9"}],
    }
    seen = {
        "source": "10.9.9.9",
        "rule": rule,
        "first": "2026-12-29T10:00:05Z",
        "last": "2026-12-29T10:00:06Z",
    }
    assert verdict(record, [seen], ACCOUNT)["steps"][0]["detection"] == "noticed"
    assert verdict(record, [], ACCOUNT)["verdict"] == "refuted"


@pytest.mark.parametrize(
    "step", ["net-service-scan", "net-outbound-call", "net-callback", "net-exfil-upload"]
)
def test_steps_that_no_artex_rule_can_see_are_not_watched(step: str) -> None:
    record = {
        "startedAt": "2026-12-29T10:00:00Z",
        "finishedAt": "2026-12-29T10:00:30Z",
        "steps": [{"step": step, "status": 201, "sourceAddress": "10.9.9.9"}],
    }
    judged = verdict(record, [], ACCOUNT)
    assert judged["steps"][0]["detection"] == "not watched"
    assert judged["verdict"] == "upheld"
