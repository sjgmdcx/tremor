"""An in-cluster listener for the network attack steps to aim at.

It runs in the decoy namespace, from the runner image. It opens a range of TCP ports, answers
HTTP on one of them, sends a short banner on the others, and answers DNS lookups with
"no such name" without ever forwarding them. Every connection and lookup is written to
standard output as one JSON line, in the two forms ARTEXXETRA collects: a network flow line
(``-net-log``) and a Zeek DNS line (``-sensor-log``).

Network access is narrow, as for the decoy website: only pods labelled as attackers may reach
the listener, and they may reach nothing else in the namespace or outside it on their account.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import struct
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from tremor.attack_setup import PROBE_SA, probe_pod
from tremor.decoy_web import attacker_labels

#: The pod's name and its label value. Both are fixed, so the policies can select it.
NET_TARGET_NAME = "decoy-net"
#: The port that answers HTTP. The other open ports send a banner.
HTTP_PORT = 8000
#: The TCP ports the listener opens, and the wider range the port scan tries.
OPEN_PORTS = range(8000, 8024)
SCAN_PORTS = range(8000, 8030)
#: The port that answers DNS. Unprivileged, so the listener needs no capability.
DNS_PORT = 5353
#: The environment variable that carries the pod's own address into the listener.
ADDRESS_ENV = "TREMOR_DECOY_NET_ADDRESS"

_BANNER = b"SSH-2.0-decoy\r\n"
_HTTP_METHODS = (b"GET ", b"HEAD ", b"POST ")
_HTTP_ANSWER = b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\nok\n"
#: The most one connection is read, and the longest it is kept open.
_MAX_READ = 65536
_TIMEOUT = 5.0


def target_labels() -> dict[str, str]:
    return {"app.kubernetes.io/name": NET_TARGET_NAME}


def _utc_millis() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S") + f".{now.microsecond // 1000:03d}Z"


def _query_name(packet: bytes) -> tuple[str, int] | None:
    """The first question's name and the offset just past it, or None if it cannot be read."""
    labels: list[str] = []
    offset = 12
    while offset < len(packet):
        length = packet[offset]
        if length == 0:
            end = offset + 5  # the zero, then the type and class
            return (".".join(labels), end) if labels and end <= len(packet) else None
        if length > 63 or offset + 1 + length > len(packet):
            return None
        labels.append(packet[offset + 1 : offset + 1 + length].decode("ascii", "replace"))
        offset += 1 + length
    return None


class Listener:
    """The decoy's TCP and DNS listeners. ``write`` is given one log line at a time."""

    def __init__(self, host: str, write: Callable[[str], None], *, address: str) -> None:
        self.host = host
        self.address = address
        self._write = write
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._stopped = threading.Event()
        self.tcp_ports: list[int] = []
        self.http_port = 0
        self.dns_port = 0

    def start(self, *, tcp_ports: Sequence[int], http_port: int, dns_port: int) -> None:
        """Bind every port, then serve each in its own thread. Port 0 picks a free one."""
        for port in tcp_ports:
            self.tcp_ports.append(self._listen(port, self._banner))
        self.http_port = self._listen(http_port, self._http)
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind((self.host, dns_port))
        self.dns_port = int(udp.getsockname()[1])
        self._serve(udp, self._dns_loop)

    def stop(self) -> None:
        self._stopped.set()
        for sock in self._sockets:
            sock.close()

    def _serve(self, sock: socket.socket, loop: Callable[[socket.socket], None]) -> None:
        self._sockets.append(sock)
        sock.settimeout(0.5)
        threading.Thread(target=loop, args=(sock,), daemon=True).start()

    def _listen(self, port: int, handle: Callable[[socket.socket], None]) -> int:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((self.host, port))
        server.listen(32)

        def accept(sock: socket.socket) -> None:
            while not self._stopped.is_set():
                try:
                    conn, peer = sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                self._flow(str(peer[0]), int(sock.getsockname()[1]), "tcp")
                threading.Thread(target=self._answer, args=(conn, handle), daemon=True).start()

        self._serve(server, accept)
        return int(server.getsockname()[1])

    def _answer(self, conn: socket.socket, handle: Callable[[socket.socket], None]) -> None:
        with conn, contextlib.suppress(OSError):
            conn.settimeout(_TIMEOUT)
            handle(conn)

    def _banner(self, conn: socket.socket) -> None:
        conn.sendall(_BANNER)

    def _http(self, conn: socket.socket) -> None:
        data = b""
        while b"\r\n\r\n" not in data and len(data) < _MAX_READ:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        if not data.startswith(_HTTP_METHODS):
            return
        head, _, body = data.partition(b"\r\n\r\n")
        wanted = 0
        for line in head.split(b"\r\n"):
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length" and value.strip().isdigit():
                wanted = min(int(value.strip()), _MAX_READ)
        # Read the body before answering, so closing does not reset the connection.
        while len(body) < wanted:
            chunk = conn.recv(4096)
            if not chunk:
                break
            body += chunk
        conn.sendall(_HTTP_ANSWER)

    def _dns_loop(self, sock: socket.socket) -> None:
        while not self._stopped.is_set():
            try:
                packet, peer = sock.recvfrom(512)
            except TimeoutError:
                continue
            except OSError:
                return
            question = _query_name(packet)
            if question is None:
                continue
            name, end = question
            self._lookup(str(peer[0]), int(sock.getsockname()[1]), name)
            # The same question back, marked as an answer with "no such name". Never forwarded.
            header = packet[:2] + struct.pack("!HHHHH", 0x8183, 1, 0, 0, 0)
            with contextlib.suppress(OSError):
                sock.sendto(header + packet[12:end], peer)

    def _emit(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._write(json.dumps(record))

    def _flow(self, source: str, port: int, protocol: str) -> None:
        self._emit(
            {
                "time": _utc_millis(),
                "source": source,
                "destination": self.address,
                "port": port,
                "protocol": protocol,
                "action": "allowed",
            }
        )

    def _lookup(self, source: str, port: int, name: str) -> None:
        self._emit(
            {
                "ts": round(time.time(), 6),
                "id.orig_h": source,
                "id.resp_h": self.address,
                "id.resp_p": port,
                "proto": "udp",
                "query": name,
                "qtype_name": "A",
            }
        )


def split_artex_log(text: str) -> tuple[list[str], list[str]]:
    """The listener's log as flow lines (``-net-log``) and DNS lines (``-sensor-log``).

    Anything that is not one of the two is dropped.
    """
    net: list[str] = []
    sensor: list[str] = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if "query" in record and "ts" in record:
            sensor.append(line)
        elif "destination" in record and "time" in record:
            net.append(line)
    return net, sensor


def net_target_plan(namespace: str, *, api_group: str, image: str) -> list[dict[str, Any]]:
    """The listener pod and its two policies, in the order they must be applied."""
    pod = probe_pod(
        namespace,
        name=NET_TARGET_NAME,
        image=image,
        command=["python3", "-m", "tremor.decoy_net"],
        service_account=PROBE_SA,
    )
    pod["metadata"]["labels"] = target_labels()
    pod["spec"]["restartPolicy"] = "Always"
    container = pod["spec"]["containers"][0]
    container["securityContext"]["readOnlyRootFilesystem"] = True
    container["env"] = [
        {"name": ADDRESS_ENV, "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}},
        {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
    ]
    ports = [
        {"protocol": "TCP", "port": SCAN_PORTS[0], "endPort": SCAN_PORTS[-1]},
        {"protocol": "UDP", "port": DNS_PORT},
    ]
    attackers = {"matchLabels": attacker_labels(api_group)}
    ingress = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "tremor-decoy-net-ingress", "namespace": namespace},
        "spec": {
            "podSelector": {"matchLabels": target_labels()},
            "policyTypes": ["Ingress"],
            "ingress": [{"from": [{"podSelector": attackers}], "ports": ports}],
        },
    }
    egress = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "tremor-decoy-net-egress", "namespace": namespace},
        "spec": {
            "podSelector": attackers,
            "policyTypes": ["Egress"],
            "egress": [{"to": [{"podSelector": {"matchLabels": target_labels()}}], "ports": ports}],
        },
    }
    return [pod, ingress, egress]


def main() -> None:
    """Serve until stopped. Each connection and lookup is printed as one JSON line."""
    address = os.environ.get(ADDRESS_ENV, "")
    if not address:
        raise SystemExit(f"{ADDRESS_ENV} must hold the pod's address")

    def write(line: str) -> None:
        print(line, flush=True)

    listener = Listener("0.0.0.0", write, address=address)  # noqa: S104
    listener.start(
        tcp_ports=[p for p in OPEN_PORTS if p != HTTP_PORT], http_port=HTTP_PORT, dns_port=DNS_PORT
    )
    with contextlib.suppress(KeyboardInterrupt):
        threading.Event().wait()
    listener.stop()


if __name__ == "__main__":
    main()
