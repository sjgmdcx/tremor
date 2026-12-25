"""tremor steadybit as a server: who gets an answer, and what a bad call gets."""

from __future__ import annotations

import http.client
import json
import shutil
import ssl
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.steadybit import (
    ACTION_PATH,
    Extension,
    ServerSettings,
    SteadybitConfigError,
    check_settings,
    make_server,
)

from .steadybit_fakes import NS, FakeCluster, experiment
from .test_mcp_http import _make_cert, _serving

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


@pytest.fixture
def extension() -> Extension:
    return Extension(FakeCluster(experiment()), namespace=NS, cluster_name="prod-eu")


def _call(
    connection: http.client.HTTPConnection, method: str, path: str, body: Any = None, **headers: str
) -> tuple[int, Any]:
    connection.request(method, path, body=body, headers=headers)
    answer = connection.getresponse()
    return answer.status, json.loads(answer.read())


def test_it_answers_json(extension: Extension) -> None:
    with _serving(make_server(extension, ServerSettings(port=0))) as port:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        status, index = _call(connection, "GET", "/")
        assert status == 200
        assert index["actions"][0]["path"] == ACTION_PATH
        start = f"{ACTION_PATH}/start"
        assert _call(connection, "POST", start, body="{")[0] == 400
        assert _call(connection, "POST", start, body="[" * 100_000)[0] == 400
        assert _call(connection, "POST", start, body="{}")[0] == 400
        assert _call(connection, "GET", "/nowhere")[0] == 404
        connection.close()


def test_a_huge_body_is_not_read(extension: Extension) -> None:
    with _serving(make_server(extension, ServerSettings(port=0))) as port:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.putrequest("POST", f"{ACTION_PATH}/start")
        connection.putheader("Content-Length", str(10**9))
        connection.endheaders()
        assert connection.getresponse().status == 413
        connection.close()


@needs_openssl
def test_only_a_caller_with_the_right_certificate_gets_in(
    extension: Extension, tmp_path: Path
) -> None:
    files = {
        name: (tmp_path / f"{name}.crt", tmp_path / f"{name}.key")
        for name in ("server", "agent", "stranger")
    }
    for name, (cert, key) in files.items():
        _make_cert(cert, key, name)
    settings = ServerSettings(
        port=0,
        tls_cert=str(files["server"][0]),
        tls_key=str(files["server"][1]),
        client_ca=str(files["agent"][0]),
    )

    def index(who: str | None, port: int) -> int:
        context = ssl.create_default_context(cafile=settings.tls_cert)
        context.check_hostname = False
        if who is not None:
            context.load_cert_chain(*files[who])
        connection = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=context)
        try:
            return _call(connection, "GET", "/")[0]
        finally:
            connection.close()

    with _serving(make_server(extension, settings)) as port:
        assert index("agent", port) == 200
        for who in (None, "stranger"):
            with pytest.raises((ssl.SSLError, ConnectionError)):
                index(who, port)


@pytest.mark.parametrize(
    "settings",
    [
        ServerSettings(host="::"),
        ServerSettings(host="0.0.0.0"),  # noqa: S104 (that it is refused is the point)
        ServerSettings(host="::", tls_cert="c", tls_key="k"),
        ServerSettings(tls_cert="c", tls_key="k"),
        ServerSettings(client_ca="a"),
    ],
)
def test_it_is_never_open_to_everybody(settings: ServerSettings) -> None:
    with pytest.raises(SteadybitConfigError):
        check_settings(settings)


def test_the_command_refuses_an_open_bind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("tremor.steadybit.build_api", lambda context: FakeCluster())
    args = ["steadybit", "--cluster-name", "prod-eu", "--namespace", NS, "--host", "::"]
    assert cli.main(args) == 2
    assert "--client-ca" in capsys.readouterr().err


@needs_openssl
def test_a_missing_authority_is_reported(extension: Extension, tmp_path: Path) -> None:
    cert, key = tmp_path / "c", tmp_path / "k"
    _make_cert(cert, key)
    settings = ServerSettings(
        port=0, tls_cert=str(cert), tls_key=str(key), client_ca=str(tmp_path / "none")
    )
    with pytest.raises(SteadybitConfigError):
        make_server(extension, settings)
