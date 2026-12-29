"""The decoy's exec carries the decoy's token into the websocket handshake."""

from __future__ import annotations

from typing import Any

import pytest
from kubernetes import stream
from kubernetes.client import ApiClient, Configuration

from tremor.attack_executor import live_exec


def test_the_exec_handshake_carries_the_decoy_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The websocket handshake only sends headers passed to stream(), not the client's defaults.
    seen: dict[str, Any] = {}

    def fake_stream(_func: Any, *args: Any, **kwargs: Any) -> str:
        seen.update(kwargs)
        return "tremor-shell-ok"

    monkeypatch.setattr(stream, "stream", fake_stream)
    decoy = ApiClient(
        Configuration(), header_name="Authorization", header_value="Bearer decoy-token"
    )
    status, output = live_exec(decoy)("range", "attack-shell", ["sh", "-c", "echo ok"])
    assert (status, output) == (200, "tremor-shell-ok")
    assert seen["headers"] == {"authorization": "Bearer decoy-token"}
