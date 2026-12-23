"""Signing in to a published console with the organisation's own identity provider.

OpenID Connect's authorization code flow with PKCE. The provider says who somebody is;
the tool config says what that lets them do: ``approvals.approvers`` with a ``signIn``
may approve and read, ``console.signIn.viewers`` may read, and everybody else is turned
away, whatever account they hold with the provider.

A sign-in in progress lives in a signed cookie, so strangers cannot fill this process's
memory. Sessions live in memory: signing out ends one for good, and a restart ends them all.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from typing import Any
from urllib.parse import quote_plus, urlencode, urlsplit

import jwt

from tremor.console.sources import SourceError
from tremor.toolconfig import ConsoleSignInSettings, ToolConfig

CLIENT_SECRET_ENV = "TREMOR_CONSOLE_CLIENT_SECRET"  # noqa: S105 (a variable name)
CALLBACK = "/auth/callback"
SESSION_SECONDS = 8 * 3600
LOGIN_SECONDS = 10 * 60
MAX_SESSIONS = 10_000
_TIMEOUT_SECONDS = 10.0
_MAX_ANSWER_BYTES = 1024 * 1024
_REFRESH_KEYS_SECONDS = 60.0
_LEEWAY_SECONDS = 60
#: Asymmetric only. With these a client secret or an unsigned token can never pass.
_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "EdDSA")


class SignInRefusedError(Exception):
    """This person or this attempt may not sign in. The message may be shown."""


class ProviderError(SourceError):
    """The identity provider did not answer as it should."""


@dataclass(frozen=True)
class User:
    identity: str
    #: Their name in ``approvals.approvers``, or None for someone who may only read.
    approver: str | None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A provider that redirects would send the client secret somewhere else."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _fetch(url: str, form: dict[str, str] | None = None, authorization: str | None = None) -> Any:
    headers = {"Accept": "application/json"}
    if authorization is not None:
        headers["Authorization"] = authorization
    data = None if form is None else urlencode(form).encode()
    request = urllib.request.Request(url, data=data, headers=headers)  # noqa: S310
    host = urlsplit(url).netloc
    try:
        with _OPENER.open(request, timeout=_TIMEOUT_SECONDS) as answer:
            body = json.loads(answer.read(_MAX_ANSWER_BYTES))
    except urllib.error.HTTPError as exc:
        raise ProviderError(f"the identity provider {host} answered {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise ProviderError(f"the identity provider {host} did not answer as expected") from exc
    if not isinstance(body, dict):
        raise ProviderError(f"the identity provider {host} did not answer as expected")
    return body


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SignIn:
    def __init__(
        self,
        config: ToolConfig,
        client_secret: str | None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if config.console.sign_in is None:
            raise SourceError("--sign-in needs console.signIn in the tool config")
        self.settings: ConsoleSignInSettings = config.console.sign_in
        self._approvers = {
            e.sign_in.strip().lower(): e.name
            for e in config.approvals.entries()
            if e.sign_in is not None
        }
        self._viewers = [v.strip().lower() for v in self.settings.viewers]
        self._client_secret = client_secret
        self._clock = clock
        self._seal_key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[User, float]] = {}
        self._provider: dict[str, Any] | None = None
        self._keys: dict[str | None, jwt.PyJWK] = {}
        self._keys_read = float("-inf")

    # --- where the console is ---------------------------------------------------------

    @property
    def origin(self) -> str:
        return self.settings.url

    @property
    def host(self) -> str:
        return urlsplit(self.settings.url).netloc

    @property
    def published(self) -> bool:
        """False for a console tried out on this machine, whose address is loopback."""
        return self.settings.url.startswith("https://")

    # --- cookies ----------------------------------------------------------------------

    def _cookie_name(self, what: str) -> str:
        # Browsers accept a __Host- cookie only over https, from this host itself.
        return f"__Host-tremor-{what}" if self.published else f"tremor-{what}"

    def _set_cookie(self, what: str, value: str, max_age: int) -> str:
        parts = [f"{self._cookie_name(what)}={value}", "Path=/", f"Max-Age={max_age}"]
        parts += ["HttpOnly", "SameSite=Lax"]
        return "; ".join([*parts, "Secure"] if self.published else parts)

    def _read_cookie(self, what: str, header: str | None) -> str | None:
        try:
            cookie = SimpleCookie(header or "").get(self._cookie_name(what))
        except CookieError:
            return None
        return cookie.value if cookie is not None else None

    def _seal(self, body: dict[str, Any]) -> str:
        data = _b64(json.dumps(body).encode())
        return f"{data}.{_b64(hmac.digest(self._seal_key, data.encode(), 'sha256'))}"

    def _unseal(self, text: str | None) -> dict[str, Any] | None:
        data, _, mac = (text or "").partition(".")
        try:
            good = hmac.compare_digest(
                _unb64(mac), hmac.digest(self._seal_key, data.encode(), "sha256")
            )
            body = json.loads(_unb64(data)) if good else None
        except (binascii.Error, ValueError):
            return None
        return body if isinstance(body, dict) else None

    # --- the provider -----------------------------------------------------------------

    def _discover(self) -> dict[str, Any]:
        if self._provider is None:
            issuer = self.settings.issuer
            found = _fetch(issuer.rstrip("/") + "/.well-known/openid-configuration")
            if found.get("issuer") != issuer:
                raise ProviderError(
                    f"the identity provider says its issuer is {found.get('issuer')!r}, but "
                    f"console.signIn.issuer is {issuer!r}"
                )
            for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                url = found.get(name)
                secure = "https://" if issuer.startswith("https://") else "http"
                if not isinstance(url, str) or not url.startswith(secure):
                    raise ProviderError(f"the identity provider gives no https {name}")
            self._provider = found
        return self._provider

    def _signing_key(self, kid: str | None) -> jwt.PyJWK:
        with self._lock:
            stale = self._clock() - self._keys_read > _REFRESH_KEYS_SECONDS
            if kid not in self._keys and stale:
                keys = _fetch(self._discover()["jwks_uri"]).get("keys")
                self._keys_read = self._clock()
                try:
                    found = jwt.PyJWKSet(keys if isinstance(keys, list) else []).keys
                except jwt.PyJWTError as exc:
                    raise ProviderError("the identity provider's keys cannot be used") from exc
                self._keys = {k.key_id: k for k in found if k.public_key_use in {None, "sig"}}
            key = self._keys.get(kid)
        if key is None:
            raise SignInRefusedError("the sign-in was signed with a key the provider does not list")
        return key

    def _claims(self, token: object, nonce: str) -> dict[str, Any]:
        if not isinstance(token, str):
            raise ProviderError("the identity provider sent no ID token")
        client = self.settings.client_id
        try:
            header = jwt.get_unverified_header(token)
            key = self._signing_key(header.get("kid"))
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key.key,
                algorithms=list(_ALGORITHMS),
                audience=client,
                issuer=self.settings.issuer,
                leeway=_LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "nonce"]},
            )
        except (jwt.PyJWTError, TypeError, ValueError) as exc:
            raise SignInRefusedError(f"the sign-in could not be verified: {exc}") from exc
        if not hmac.compare_digest(str(claims["nonce"]).encode(), nonce.encode()):
            raise SignInRefusedError("the sign-in was made for another attempt")
        audience = claims["aud"]
        alone = isinstance(audience, str) or len(audience) == 1
        if claims.get("azp", client if alone else None) != client:
            raise SignInRefusedError("the sign-in was made for another application")
        return claims

    def _user(self, claims: dict[str, Any]) -> User:
        claim = self.settings.claim
        value = claims.get(claim)
        if not isinstance(value, str) or not value.strip():
            raise SignInRefusedError(f"the identity provider sent no {claim} claim")
        if claim == "email" and claims.get("email_verified") not in (True, "true"):
            raise SignInRefusedError(
                "the identity provider does not say this email address is verified "
                "(email_verified). Set console.signIn.claim to one it vouches for"
            )
        identity = value.strip().lower()
        approver = self._approvers.get(identity)
        allowed = any(
            identity == v
            or (v.startswith("@") and identity.endswith(v) and identity.count("@") == 1)
            for v in self._viewers
        )
        if approver is None and not allowed:
            raise SignInRefusedError(
                f"{value} is not an approver with a signIn, nor in console.signIn.viewers"
            )
        return User(value.strip(), approver)

    # --- what the server calls ----------------------------------------------------------

    def start(self) -> tuple[str, str]:
        """Where to send someone to sign in, and the cookie that ties the answer to them."""
        endpoint = self._discover()["authorization_endpoint"]
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        query = {
            "response_type": "code",
            "client_id": self.settings.client_id,
            "redirect_uri": self.origin + CALLBACK,
            "scope": " ".join(self.settings.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256",
        }
        until = self._clock() + LOGIN_SECONDS
        sealed = self._seal({"state": state, "nonce": nonce, "verifier": verifier, "until": until})
        joiner = "&" if urlsplit(endpoint).query else "?"
        return endpoint + joiner + urlencode(query), self._set_cookie(
            "login", sealed, LOGIN_SECONDS
        )

    def finish(self, query: dict[str, str], cookie_header: str | None) -> list[str]:
        """The provider has sent someone back: check it, and return the cookies to set."""
        pending = self._unseal(self._read_cookie("login", cookie_header))
        state = query.get("state", "")
        if (
            pending is None
            or self._clock() > pending["until"]
            or not hmac.compare_digest(str(pending["state"]).encode(), state.encode())
        ):
            raise SignInRefusedError("this sign-in was not started here, or took too long")
        if "code" not in query:
            raise SignInRefusedError("the identity provider did not sign you in")
        user = self._user(self._redeem(query["code"], pending))
        session = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            live = {k: v for k, v in self._sessions.items() if v[1] > now}
            if len(live) >= MAX_SESSIONS:
                raise SignInRefusedError("too many people are signed in")
            self._sessions = {**live, self._session_key(session): (user, now + SESSION_SECONDS)}
        return [
            self._set_cookie("session", session, SESSION_SECONDS),
            self._set_cookie("login", "", 0),
        ]

    def _redeem(self, code: str, pending: dict[str, Any]) -> dict[str, Any]:
        provider = self._discover()
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.origin + CALLBACK,
            "client_id": self.settings.client_id,
            "code_verifier": str(pending["verifier"]),
        }
        authorization = None
        if self._client_secret:
            # The specification's default when the provider does not say.
            methods = provider.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
            if "client_secret_basic" in methods:
                pair = f"{quote_plus(self.settings.client_id)}:{quote_plus(self._client_secret)}"
                authorization = "Basic " + base64.b64encode(pair.encode()).decode()
            else:
                form["client_secret"] = self._client_secret
        answer = _fetch(provider["token_endpoint"], form, authorization)
        return self._claims(answer.get("id_token"), str(pending["nonce"]))

    @staticmethod
    def _session_key(session: str) -> str:
        return hashlib.sha256(session.encode()).hexdigest()

    def user(self, cookie_header: str | None) -> User | None:
        session = self._read_cookie("session", cookie_header)
        if session is None:
            return None
        with self._lock:
            user, until = self._sessions.get(self._session_key(session), (None, 0.0))
        return user if until > self._clock() else None

    def end(self, cookie_header: str | None) -> str:
        session = self._read_cookie("session", cookie_header)
        if session is not None:
            with self._lock:
                self._sessions.pop(self._session_key(session), None)
        return self._set_cookie("session", "", 0)
