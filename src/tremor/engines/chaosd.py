"""A small client for chaosd's HTTPS attack API, used by host-stress and runtime-outage.

chaosd runs on each host as ``chaosd server``. Without a certificate it serves
the attack API over plain HTTP with no authentication, so Tremor refuses plain
HTTP and talks only to the HTTPS listener (``--https-port``, default 31768),
verifying the server certificate against ``chaosd.caFile`` in the tool config.
With ``certFile`` and ``keyFile`` set, Tremor presents a client certificate for
chaosd's mTLS mode (``--CA``).

Endpoints used: ``POST /api/attack/stress`` and ``POST /api/attack/user_defined``,
with a body carrying our own ``uid`` (so the attack can be recovered even if the
response is lost), and ``DELETE /api/attack/{uid}`` to recover.

Verification status: the command attacks used by runtime-outage and the stress attacks
run against chaosd 1.7.0 in the ``kind-runtime`` CI job. Neither has been run on a
cloud node image.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
from collections.abc import Callable
from typing import Any, Protocol

from tremor.toolconfig import ChaosdConfig


class ChaosdError(Exception):
    """chaosd refused a request or could not be reached."""


class ChaosdNotFoundError(ChaosdError):
    """chaosd has no attack with this uid."""


class ChaosdAttackFailedError(ChaosdError):
    """chaosd recorded this attack as failed, so it will not run its recovery."""


class ChaosdClient(Protocol):
    def create_stress(self, host: str, body: dict[str, Any]) -> str:
        """Create a stress attack and return its uid."""
        ...

    def create_command(self, host: str, body: dict[str, Any]) -> str:
        """Create a user-defined command attack and return its uid."""
        ...

    def recover(self, host: str, uid: str) -> None:
        """Recover an attack. Raise :class:`ChaosdNotFoundError` if chaosd has no such uid."""
        ...

    def manual_recover(self, host: str, uid: str) -> str:
        """The command a person runs to recover the attack if Tremor could not."""
        ...


class _PinnedNameConnection(http.client.HTTPSConnection):
    """HTTPS to an IP address while verifying the certificate for another name."""

    def __init__(
        self, host: str, port: int, *, server_name: str, context: ssl.SSLContext, timeout: float
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._server_name = server_name
        self._ctx = context

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._ctx.wrap_socket(sock, server_hostname=self._server_name)


Connector = Callable[[str, int], http.client.HTTPConnection]


class HttpsChaosdClient:
    def __init__(self, config: ChaosdConfig, connector: Connector | None = None) -> None:
        self._config = config
        self._connector = connector or self._connect

    def _connect(self, host: str, port: int) -> http.client.HTTPConnection:
        ctx = ssl.create_default_context(cafile=self._config.ca_file)
        if self._config.cert_file:
            ctx.load_cert_chain(self._config.cert_file, self._config.key_file)
        return _PinnedNameConnection(
            host,
            port,
            server_name=self._config.server_name or host,
            context=ctx,
            timeout=self._config.timeout_seconds,
        )

    def _request(self, method: str, host: str, path: str, body: dict[str, Any] | None) -> Any:
        try:
            conn = self._connector(host, self._config.port)
            payload = None if body is None else json.dumps(body).encode()
            headers = {"Content-Type": "application/json"} if payload else {}
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            raise ChaosdError(f"chaosd on {host} unreachable: {exc}") from exc
        if resp.status == 404:
            raise ChaosdNotFoundError(path)
        if resp.status == 500 and b"can not recover error experiment" in raw:
            raise ChaosdAttackFailedError(f"chaosd on {host}: the attack {path} failed")
        if resp.status != 200:
            raise ChaosdError(f"chaosd on {host} answered {resp.status}: {raw[:200]!r}")
        try:
            return json.loads(raw or b"{}")
        except ValueError as exc:
            raise ChaosdError(f"chaosd on {host} sent a non-JSON body") from exc

    def create_stress(self, host: str, body: dict[str, Any]) -> str:
        return self._create(host, "stress", body)

    def create_command(self, host: str, body: dict[str, Any]) -> str:
        return self._create(host, "user_defined", body)

    def _create(self, host: str, kind: str, body: dict[str, Any]) -> str:
        data = self._request("POST", host, f"/api/attack/{kind}", body)
        uid = data.get("uid") if isinstance(data, dict) else None
        if uid != body.get("uid"):
            raise ChaosdError(f"chaosd on {host} returned uid {uid!r}, expected {body.get('uid')}")
        return str(uid)

    def recover(self, host: str, uid: str) -> None:
        self._request("DELETE", host, f"/api/attack/{uid}", None)

    def manual_recover(self, host: str, uid: str) -> str:
        cert = (
            f" --cert {self._config.cert_file} --key {self._config.key_file}"
            if self._config.cert_file
            else ""
        )
        port = self._config.port
        name = self._config.server_name
        resolve = f" --resolve {name}:{port}:{host}" if name else ""
        return (
            f"curl --cacert {self._config.ca_file}{cert}{resolve} -X DELETE "
            f"https://{name or host}:{port}/api/attack/{uid}"
        )
