"""Signing in to a published console through an OpenID Connect provider."""

from __future__ import annotations

import http.client
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import jwt
import pytest
from pydantic import ValidationError

from tremor import cli
from tremor.console.index import RunIndex
from tremor.console.server import make_server
from tremor.console.signin import SignIn
from tremor.console.sources import DirectorySource
from tremor.toolconfig import ToolConfig

from .console_records import result, store
from .fake_idp import CLIENT_ID, CLIENT_SECRET, FakeIdp
from .freezes import use_config

URL = "https://tremor.example.com"


class Browser:
    """Keeps cookies, sends the published host name and never follows redirects."""

    def __init__(self, port: int, idp: FakeIdp) -> None:
        self.port = port
        self.idp = idp
        self.cookies: dict[str, str] = {}
        self.set_cookies: list[str] = []

    def __call__(
        self,
        path: str,
        method: str = "GET",
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        sent = {"Host": "tremor.example.com", **(headers or {})}
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        data = None
        if method == "POST":
            sent = {"Origin": URL, "Content-Type": "application/json", **sent}
            data = json.dumps(body or {})
        try:
            conn.request(method, path, body=data, headers=sent)
            answer = conn.getresponse()
            for cookie in answer.headers.get_all("Set-Cookie") or []:
                self.set_cookies.append(cookie)
                name, _, value = cookie.split(";")[0].partition("=")
                if value:
                    self.cookies[name] = value
                else:
                    self.cookies.pop(name, None)
            return answer.status, dict(answer.getheaders()), answer.read()
        finally:
            conn.close()

    def sign_in(self) -> tuple[int, dict[str, str], bytes]:
        status, headers, _ = self("/auth/login")
        assert status == 302
        return self("/auth/callback?" + urlencode(self.idp.authorize(headers["Location"])))


def config(idp: FakeIdp, **sign_in: Any) -> ToolConfig:
    return ToolConfig.model_validate(
        {
            "approvals": {"approvers": [{"name": "alice", "signIn": "Alice@example.com"}]},
            "console": {
                "signIn": {
                    "issuer": idp.issuer,
                    "clientId": CLIENT_ID,
                    "url": URL,
                    "viewers": ["vera@example.com", "@ops.example.com"],
                    **sign_in,
                }
            },
        }
    )


@pytest.fixture
def idp() -> Iterator[FakeIdp]:
    provider = FakeIdp()
    yield provider
    provider.close()


@pytest.fixture
def clock() -> list[float]:
    return [time.time()]


@pytest.fixture
def browser(idp: FakeIdp, tmp_path: Path, clock: list[float]) -> Iterator[Browser]:
    reports = tmp_path / "reports"
    reports.mkdir()
    store(reports, result())
    server = make_server(
        RunIndex(DirectorySource(reports)),
        0,
        sign_in=SignIn(config(idp), CLIENT_SECRET, clock=lambda: clock[0]),
    )
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield Browser(server.server_address[1], idp)
    server.shutdown()
    server.server_close()


def test_nothing_is_readable_before_signing_in(browser: Browser) -> None:
    for path in ("runs", "findings", "runs/demo/20261221T100000.000000Z/report.json", "me"):
        status, _, body = browser(f"/api/v1/{path}")
        assert status == 401, path
        assert json.loads(body)["error"] == "sign in to use this console"


def test_an_approver_signs_in_and_reads_reports(browser: Browser) -> None:
    status, headers, _ = browser.sign_in()
    assert (status, headers["Location"]) == (302, "/")
    assert browser("/api/v1/runs")[0] == 200
    me = json.loads(browser("/api/v1/me")[2])
    assert me == {
        "signIn": True,
        "user": "alice@example.com",
        "approver": "alice",
        "approvals": False,
    }


def test_a_viewer_may_read_but_is_no_approver(browser: Browser, idp: FakeIdp) -> None:
    for email in ("vera@example.com", "anyone@ops.example.com"):
        idp.claims["email"] = email
        assert browser.sign_in()[0] == 302
        assert json.loads(browser("/api/v1/me")[2])["approver"] is None


def test_someone_else_with_an_account_is_turned_away(browser: Browser, idp: FakeIdp) -> None:
    for email in ("mallory@example.com", "x@evil-ops.example.com", "@ops.example.com.evil"):
        idp.claims["email"] = email
        status, _, body = browser.sign_in()
        assert status == 403
        assert b"viewers" in body
        assert browser("/api/v1/runs")[0] == 401


@pytest.mark.parametrize("verified", [False, None, "false"])
def test_an_unverified_email_is_not_an_identity(
    browser: Browser, idp: FakeIdp, verified: object
) -> None:
    idp.claims["email_verified"] = verified
    status, _, body = browser.sign_in()
    assert status == 403
    assert b"email_verified" in body


def test_cookies_are_hidden_from_scripts_and_other_sites(browser: Browser) -> None:
    browser.sign_in()
    assert browser.set_cookies
    for cookie in browser.set_cookies:
        assert cookie.startswith("__Host-")
        for attribute in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/"):
            assert attribute in cookie.split("; ")


def _forged(claims: dict[str, Any]) -> str:
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return jwt.encode(claims, other, algorithm="RS256", headers={"kid": "one"})


@pytest.mark.parametrize(
    "tamper",
    [
        lambda c: {**c, "aud": "another-app"},
        lambda c: {**c, "aud": [CLIENT_ID, "another-app"]},
        lambda c: {**c, "iss": "https://evil.example"},
        lambda c: {**c, "nonce": "replayed"},
        lambda c: {**c, "exp": c["iat"] - 3600},
        lambda c: {k: v for k, v in c.items() if k != "exp"},
        lambda c: {k: v for k, v in c.items() if k != "nonce"},
        _forged,
        lambda c: jwt.encode(c, "", algorithm="none"),
        lambda c: jwt.encode(c, "x" * 40, algorithm="HS256", headers={"kid": "one"}),
        lambda c: "not.a.token",
    ],
    ids=[
        "audience",
        "two-audiences",
        "issuer",
        "nonce",
        "expired",
        "no-expiry",
        "no-nonce",
        "wrong-key",
        "alg-none",
        "alg-hs256",
        "garbage",
    ],
)
def test_a_token_that_does_not_check_out_is_refused(
    browser: Browser, idp: FakeIdp, tamper: Any
) -> None:
    idp.tamper = tamper
    status, _, _ = browser.sign_in()
    assert status == 403
    assert browser("/api/v1/runs")[0] == 401


def test_a_callback_nobody_asked_for_is_refused(browser: Browser, idp: FakeIdp) -> None:
    """Otherwise a link could sign someone in as another person."""
    _, headers, _ = browser("/auth/login")
    query = idp.authorize(headers["Location"])
    victim = Browser(browser.port, idp)
    assert victim("/auth/callback?" + urlencode(query))[0] == 403
    assert browser("/auth/callback?" + urlencode({**query, "state": "other"}))[0] == 403
    assert idp.token_requests == 0


def test_a_sign_in_left_open_too_long_is_refused(
    browser: Browser, idp: FakeIdp, clock: list[float]
) -> None:
    _, headers, _ = browser("/auth/login")
    clock[0] += 11 * 60
    query = urlencode(idp.authorize(headers["Location"]))
    assert browser("/auth/callback?" + query)[0] == 403


def test_a_session_ends(browser: Browser, clock: list[float]) -> None:
    browser.sign_in()
    clock[0] += 7 * 3600
    assert browser("/api/v1/runs")[0] == 200
    clock[0] += 2 * 3600
    assert browser("/api/v1/runs")[0] == 401


def test_signing_out_ends_the_session_on_the_server(browser: Browser) -> None:
    browser.sign_in()
    kept = dict(browser.cookies)
    assert browser("/auth/logout", method="POST")[0] == 200
    browser.cookies = kept
    assert browser("/api/v1/runs")[0] == 401


def test_another_site_cannot_post(browser: Browser) -> None:
    browser.sign_in()
    for origin in ("https://evil.example", "null", "http://tremor.example.com"):
        assert browser("/auth/logout", method="POST", headers={"Origin": origin})[0] == 403
    assert browser("/api/v1/runs")[0] == 200


def test_only_the_published_name_is_served(browser: Browser) -> None:
    for host in ("localhost", "tremor.example.com.evil", "tremor.example.com:8443"):
        assert browser("/api/v1/runs", headers={"Host": host})[0] == 403


def test_a_provider_that_names_itself_otherwise_is_refused(browser: Browser, idp: FakeIdp) -> None:
    idp.issuer_says = "https://other.example"
    status, _, body = browser("/auth/login")
    assert status == 502
    assert b"issuer" in body


def test_new_provider_keys_are_fetched(browser: Browser, idp: FakeIdp, clock: list[float]) -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    browser.sign_in()
    new = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    idp.key, idp.kid = new, "two"
    idp.tamper = lambda c: jwt.encode(c, new, algorithm="RS256", headers={"kid": "two"})
    clock[0] += 61
    assert browser.sign_in()[0] == 302


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"issuer": "http://login.example.com"}, "https"),
        ({"url": "http://tremor.example.com"}, "https"),
        ({"url": "https://tremor.example.com/console"}, "path"),
        ({"clientSecret": "x"}, "clientSecret"),
        ({"viewers": ["*"]}, "viewers"),
        ({"viewers": ["@"]}, "viewers"),
    ],
)
def test_sign_in_config_that_is_refused(idp: FakeIdp, change: dict[str, Any], why: str) -> None:
    with pytest.raises(ValidationError, match=why):
        config(idp, **change)


def test_sign_in_must_be_configured_to_be_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "r").mkdir()
    use_config(tmp_path, monkeypatch, "")
    assert cli.main(["console", "--sign-in", "--report-dir", str(tmp_path / "r")]) == 2
    assert "console.signIn" in capsys.readouterr().err
