"""A harmless stand-in website for web and identity attack steps to aim at.

The target is a small standard-library web server that runs in the decoy namespace, from
the runner image, so no extra image is needed. It serves one harmless page and answers every
other request with a 404 or 405. A POST to an ``/api/`` path gets a 400, as an API refuses a
body it does not take, so body probing shows up in the log. It writes one JSON line per request
to standard output, in the form ARTEXXETRA's web log reader takes, so ``kubectl logs`` can feed
ARTEXXETRA. The health check is not logged. A request body is read only to discard it, and at
most ``MAX_BODY_BYTES`` of it.

Network access is narrow. Only pods labelled as attackers may reach the target, and the
attacker pods may reach the target and nothing else. Egress is opened by a separate policy
that selects attacker pods only, so the deny-all policy from :mod:`tremor.attack_setup` still
holds for every other pod. The attacker reaches the target by pod IP, so no DNS is needed.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tremor.attack_setup import PROBE_SA

#: The pod's name and its label value. Both are fixed, so the policies can select it.
WEB_TARGET_NAME = "decoy-web"
#: The port the target listens on.
WEB_PORT = 8080
#: The environment variable that sets the port inside the pod.
PORT_ENV = "TREMOR_DECOY_WEB_PORT"

_HOME_PAGE = (
    "<!doctype html>\n"
    "<html><head><title>Staging site</title></head>\n"
    "<body><h1>Staging site</h1>\n"
    "<p>This is a decoy web target. It holds no accounts and no data.</p>\n"
    "</body></html>\n"
)
_NOT_FOUND = b"not found\n"
_NOT_ALLOWED = b"method not allowed\n"
_HEALTH = b"ok\n"
_API_REFUSED = b'{"error": "unexpected field"}\n'
#: The most request body the site reads, to discard it. A larger one closes the connection.
MAX_BODY_BYTES = 65536


def attacker_labels(api_group: str) -> dict[str, str]:
    """The labels an attacker pod must carry to reach the target, and the only pods that can."""
    return {f"{api_group}/attack-role": "attacker"}


def target_labels(name: str = WEB_TARGET_NAME) -> dict[str, str]:
    """The labels on a target pod. Policies select the target by these."""
    return {"app.kubernetes.io/name": name}


def utc_millis(when: datetime) -> str:
    utc = when.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S") + f".{utc.microsecond // 1000:03d}Z"


def access_log_line(
    *,
    when: datetime,
    source: str,
    method: str,
    uri: str,
    protocol: str,
    status: int,
    size: int,
    referer: str,
    user_agent: str,
    content_length: str,
    transfer_encoding: str,
    content_type: str,
) -> str:
    """One request as a JSON object, using the field names ARTEXXETRA's web log reader takes."""
    import json

    record = {
        "time": utc_millis(when),
        "source": source,
        "user": "",
        "method": method,
        "uri": uri,
        "protocol": protocol,
        "status": status,
        "bytes": size,
        "referer": referer,
        "userAgent": user_agent,
        "contentLength": content_length,
        "transferEncoding": transfer_encoding,
        "contentType": content_type,
    }
    return json.dumps(record, sort_keys=True)


def make_server(
    host: str,
    port: int,
    write: Callable[[str], None],
    *,
    now: Callable[[], datetime] | None = None,
) -> ThreadingHTTPServer:
    """A server that answers requests and passes one log line per request to ``write``."""
    clock = now or (lambda: datetime.now(timezone.utc))
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "decoy"
        sys_version = ""

        def _respond(self, status: int, body: bytes, *, ctype: str, send_body: bool) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def _log(self, status: int, size: int, when: datetime) -> None:
            line = access_log_line(
                when=when,
                source=self.client_address[0],
                method=self.command,
                uri=self.path,
                protocol=self.request_version,
                status=status,
                size=size,
                referer=self.headers.get("Referer", ""),
                user_agent=self.headers.get("User-Agent", ""),
                content_length=self.headers.get("Content-Length", ""),
                transfer_encoding=self.headers.get("Transfer-Encoding", ""),
                content_type=self.headers.get("Content-Type", ""),
            )
            with lock:
                write(line)

        def _serve(self, send_body: bool) -> None:
            when = clock()
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._respond(200, _HEALTH, ctype="text/plain", send_body=send_body)
                return
            if path == "/":
                status, body, ctype = 200, _HOME_PAGE.encode(), "text/html"
            else:
                status, body, ctype = 404, _NOT_FOUND, "text/plain"
            self._respond(status, body, ctype=ctype, send_body=send_body)
            self._log(status, len(body), when)

        def do_GET(self) -> None:
            self._serve(send_body=True)

        def do_HEAD(self) -> None:
            self._serve(send_body=False)

        def _refuse(self) -> None:
            when = clock()
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(_NOT_ALLOWED)))
            self.end_headers()
            self.wfile.write(_NOT_ALLOWED)
            self._log(405, len(_NOT_ALLOWED), when)

        def _api_refused(self) -> None:
            when = clock()
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                self.close_connection = True
            else:
                self.rfile.read(length)
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_API_REFUSED)))
            self.end_headers()
            self.wfile.write(_API_REFUSED)
            self._log(400, len(_API_REFUSED), when)

        def do_POST(self) -> None:
            if self.path.split("?", 1)[0].startswith("/api/"):
                self._api_refused()
            else:
                self._refuse()

        do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

        def log_message(self, format: str, *args: Any) -> None:
            # Standard error would repeat the request in a second format. The JSON line is the log.
            return

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def web_target_plan(
    namespace: str,
    *,
    api_group: str,
    image: str,
    port: int = WEB_PORT,
    name: str = WEB_TARGET_NAME,
    module: str = "tremor.decoy_web",
) -> list[dict[str, Any]]:
    """The target pod and its two policies, in the order they must be applied.

    ``name`` and ``module`` let another stand-in, such as the mock AI app, use the same
    pod and the same narrow network rules.
    """
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace, "labels": target_labels(name)},
        "spec": {
            "serviceAccountName": PROBE_SA,
            "automountServiceAccountToken": False,
            "hostNetwork": False,
            "hostPID": False,
            "hostIPC": False,
            "restartPolicy": "Always",
            "containers": [
                {
                    "name": "web",
                    "image": image,
                    "command": ["python3", "-m", module],
                    "env": [
                        {"name": PORT_ENV, "value": str(port)},
                        {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
                    ],
                    "ports": [{"containerPort": port, "protocol": "TCP"}],
                    "securityContext": {
                        "privileged": False,
                        "allowPrivilegeEscalation": False,
                        "runAsNonRoot": True,
                        "runAsUser": 65534,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                }
            ],
        },
    }
    # Only attacker pods may reach the target, and only on its port.
    ingress = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": f"tremor-{name}-ingress", "namespace": namespace},
        "spec": {
            "podSelector": {"matchLabels": target_labels(name)},
            "policyTypes": ["Ingress"],
            "ingress": [
                {
                    "from": [{"podSelector": {"matchLabels": attacker_labels(api_group)}}],
                    "ports": [{"protocol": "TCP", "port": port}],
                }
            ],
        },
    }
    # Attacker pods may send to the target and nothing else.
    egress = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": f"tremor-{name}-egress", "namespace": namespace},
        "spec": {
            "podSelector": {"matchLabels": attacker_labels(api_group)},
            "policyTypes": ["Egress"],
            "egress": [
                {
                    "to": [{"podSelector": {"matchLabels": target_labels(name)}}],
                    "ports": [{"protocol": "TCP", "port": port}],
                }
            ],
        },
    }
    return [pod, ingress, egress]


def main() -> None:
    """Serve until stopped. Each request is printed as one JSON line."""
    port = int(os.environ.get(PORT_ENV, str(WEB_PORT)))

    def write(line: str) -> None:
        print(line, flush=True)

    server = make_server("0.0.0.0", port, write)  # noqa: S104
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
