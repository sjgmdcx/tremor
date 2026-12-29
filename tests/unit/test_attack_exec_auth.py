"""The decoy's exec carries the decoy's token into the websocket handshake.

The generated exec method is validated against its real signature, so an unknown keyword
fails here, as it does on a cluster.
"""

from __future__ import annotations

from typing import Any

import pytest
from kubernetes import stream
from kubernetes.client import ApiClient, Configuration

from tremor.attack_executor import live_exec


class _StopBeforeTheWire(Exception):
    """Raised where the request would leave the process, so the test ends there."""


def test_the_exec_handshake_carries_the_decoy_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    decoy = ApiClient(
        Configuration(), header_name="Authorization", header_value="Bearer decoy-token"
    )

    def capture_call_api(*args: Any, **kwargs: Any) -> None:
        # The generated method passes its header parameters as one of its positional arguments.
        seen["headers"] = [a for a in (*args, *kwargs.values()) if isinstance(a, dict)]
        raise _StopBeforeTheWire

    def run_the_real_method(func: Any, *args: Any, **kwargs: Any) -> None:
        func(*args, **kwargs)

    monkeypatch.setattr(decoy, "call_api", capture_call_api)
    monkeypatch.setattr(stream, "stream", run_the_real_method)
    with pytest.raises(_StopBeforeTheWire):
        live_exec(decoy)("range", "attack-shell", ["sh", "-c", "echo ok"])
    assert any(h.get("authorization") == "Bearer decoy-token" for h in seen["headers"])


def test_a_refused_websocket_handshake_keeps_its_http_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The client reports a failed websocket handshake as status 0, with the HTTP status in the
    # reason. That status is the answer the cluster gave, so it is kept.
    from kubernetes.client.exceptions import ApiException

    def refused(_func: Any, *_args: Any, **_kwargs: Any) -> None:
        raise ApiException(status=0, reason="Handshake status 403 Forbidden -+-+- secret text")

    decoy = ApiClient(Configuration(), header_name="Authorization", header_value="Bearer x")
    monkeypatch.setattr(stream, "stream", refused)
    assert live_exec(decoy)("range", "attack-shell", ["sh"]) == (403, "")
