"""The runner's own requests go through the REST client, with the runner's credentials."""

from __future__ import annotations

from typing import Any

from tremor.attack_executor import live_runner_send


class _Response:
    status = 201
    data = b'{"kind": "Pod"}'


class _Rest:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _Response:
        self.calls.append({"method": method, "url": url, **kwargs})
        return _Response()


class _Configuration:
    host = "https://api.example:6443"

    def auth_settings(self) -> dict[str, Any]:
        # The shape the installed Kubernetes client returns for a bearer token.
        return {
            "BearerToken": {
                "type": "api_key",
                "in": "header",
                "key": "authorization",
                "value": "Bearer runner-token",
            }
        }


class _ApiClient:
    def __init__(self) -> None:
        self.configuration = _Configuration()
        self.rest_client = _Rest()

    def call_api(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("the runner's requests must not go through call_api")



def test_a_runner_request_goes_through_the_rest_client_with_its_credentials() -> None:
    api = _ApiClient()
    send = live_runner_send(api)
    status, text = send("POST", "/api/v1/namespaces/range/pods?dryRun=All", {"kind": "Pod"})
    assert (status, text) == (201, '{"kind": "Pod"}')
    [call] = api.rest_client.calls
    assert call["method"] == "POST"
    assert call["url"] == "https://api.example:6443/api/v1/namespaces/range/pods?dryRun=All"
    assert call["headers"]["authorization"] == "Bearer runner-token"
    assert call["body"] == {"kind": "Pod"}
