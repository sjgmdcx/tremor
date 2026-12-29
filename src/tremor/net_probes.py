"""Feature 71: fixed actions for the network steps, run from an attacker pod.

Each step is a fixed list of actions against the listener in :mod:`tremor.decoy_net`, and
against nothing else. No action names a destination: the runner supplies the listener's
address, and the attacker pod's egress policy allows only the listener.

- ``net-port-scan``: connect to a range of ports (ARTEXXETRA's port-scan rule).
- ``net-service-scan``: read the banner from a few open ports and ask the HTTP one for its
  headers. No rule watches this.
- ``net-outbound-call``: post a small body to a server the pod has no reason to call. No rule
  can see it, as ARTEXXETRA's rules for this need a public destination or days of learning.
- ``net-callback``: one request back to the listener carrying a marker, as an out-of-band
  callback would. Not watched, for the same reason.
- ``net-dns-lookups``: many long names under one reserved domain, sent to the listener as
  resolver (ARTEXXETRA's dns-tunnel rule). The cluster's resolver is never used.

The attacker pod runs :data:`NET_PROBE_SCRIPT` with one list as its argument, so nothing a
run writes can change what is sent.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from tremor.attack_setup import PROBE_SA, probe_pod
from tremor.decoy_net import DNS_PORT, HTTP_PORT, SCAN_PORTS
from tremor.decoy_web import attacker_labels

NET_STEPS: tuple[str, ...] = (
    "net-port-scan",
    "net-service-scan",
    "net-outbound-call",
    "net-callback",
    "net-dns-lookups",
)

#: ``.invalid`` is reserved, so these names resolve nowhere.
_DNS_DOMAIN = "tremor-decoy.invalid"
_DNS_NAMES = tuple(
    f"{hashlib.sha256(f'tremor-{i}'.encode()).hexdigest()[:48]}.{_DNS_DOMAIN}" for i in range(40)
)

_ACTIONS: dict[str, tuple[tuple[Any, ...], ...]] = {
    "net-port-scan": tuple(("connect", port) for port in SCAN_PORTS),
    "net-service-scan": (
        *(("banner", port) for port in range(HTTP_PORT + 1, HTTP_PORT + 7)),
        ("http", HTTP_PORT, "HEAD", "/", 0),
    ),
    "net-outbound-call": (("http", HTTP_PORT, "POST", "/upload", 1024),),
    "net-callback": (("http", HTTP_PORT, "GET", "/callback/tremor-decoy", 0),),
    "net-dns-lookups": tuple(("dns", DNS_PORT, name) for name in _DNS_NAMES),
}


def actions(step: str) -> tuple[tuple[Any, ...], ...]:
    """The fixed actions a network step takes, in order. Raises KeyError for any other name."""
    return _ACTIONS[step]


#: Runs inside the attacker pod. It takes the actions as JSON, then the listener's address and
#: HTTP port. It waits for the listener, takes each action and prints one JSON line with the
#: result. A port that does not answer is "closed", which is a normal result for a scan.
NET_PROBE_SCRIPT = """\
import json, socket, struct, sys, time
actions = json.loads(sys.argv[1])
host, http_port = sys.argv[2], int(sys.argv[3])

def connect(port, timeout=2):
    return socket.create_connection((host, port), timeout=timeout)

def http(port, method, path, size):
    body = b"x" * size
    head = "%s %s HTTP/1.1\\r\\nHost: decoy\\r\\nContent-Length: %d\\r\\n\\r\\n" % (
        method, path, len(body))
    with connect(port) as sock:
        sock.sendall(head.encode() + body)
        if not sock.recv(64).startswith(b"HTTP/1.1 200"):
            raise OSError("no answer")

def dns(port, name):
    question = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\\0"
    packet = struct.pack("!HHHHHH", 0x5452, 0x0100, 1, 0, 0, 0) + question + b"\\0\\1\\0\\1"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        sock.sendto(packet, (host, port))
        sock.recvfrom(512)

for _ in range(60):
    try:
        http(http_port, "GET", "/healthz", 0)
        break
    except OSError:
        time.sleep(2)
else:
    print(json.dumps({"error": "target did not answer"}), flush=True)
    sys.exit(1)

for action in actions:
    kind, port = action[0], action[1]
    status = "ok"
    try:
        if kind == "connect":
            connect(port, 1).close()
        elif kind == "banner":
            with connect(port) as sock:
                if not sock.recv(64):
                    raise OSError("no banner")
        elif kind == "http":
            http(port, action[2], action[3], action[4])
        else:
            dns(port, action[2])
    except OSError:
        status = "closed"
    print(json.dumps({"action": kind, "port": port, "status": status}), flush=True)
"""


def net_probe_pod(
    namespace: str,
    *,
    name: str,
    image: str,
    api_group: str,
    step: str,
    target_ip: str,
) -> dict[str, Any]:
    """The attacker pod for one network step: labelled so the listener admits it, run once,
    with no token and no privileges. The runner deletes it afterwards."""
    command = [
        "python3",
        "-c",
        NET_PROBE_SCRIPT,
        json.dumps([list(a) for a in actions(step)]),
        target_ip,
        str(HTTP_PORT),
    ]
    pod = probe_pod(namespace, name=name, image=image, command=command, service_account=PROBE_SA)
    pod["metadata"]["labels"] = dict(attacker_labels(api_group))
    return pod
