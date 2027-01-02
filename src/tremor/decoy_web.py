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

import base64
import json
import os
import secrets
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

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

#: Feature 72: made-up accounts the decoy app's sign-in answers for. None is a real identity.
DECOY_ACCOUNTS: tuple[str, ...] = ("steward-bot", "legacy-ops", "temp-contractor")
#: The one password those accounts share, as if a leak had reset them all to the same value.
DECOY_PASSWORD = "R3set-Me-2026!"  # noqa: S105 - a fixture, not a real secret
#: Where the leak is served. The name matches the secret-file shapes ARTEXXETRA's
#: stolen-credential rule reads from a web log.
LEAK_PATH = "/.env"
_LEAK_BODY = (
    "\n".join(f"DECOY_ACCOUNT={name}" for name in DECOY_ACCOUNTS)
    + f"\nDECOY_PASSWORD={DECOY_PASSWORD}\n"
).encode()
_SIGNIN_PATH = "/login"
_LOGIN_REFUSED = b'{"error": "refused"}\n'

#: Feature 82: the one field ``/login`` reads besides ``account`` and ``password``. Any
#: truthy value switches on a short, harmless diagnostics block in a successful sign-in's
#: response, the way a debug flag left behind in a production sign-in endpoint would be
#: found by trying common names against an otherwise normal request. The endpoint never
#: documents this field and silently ignores every other unknown one (``admin``, ``role``
#: and the like), exactly as the accounts API already ignores fields it does not expect, so
#: this is a genuine hidden parameter for the parameter-mining step to turn up, not a
#: simulated one.
DEBUG_PARAM = "debug"


def debug_diagnostics(payload: Any) -> dict[str, str] | None:
    """The extra field a successful sign-in gains when ``payload`` sets the debug flag."""
    if not isinstance(payload, dict) or not payload.get(DEBUG_PARAM):
        return None
    return {"build": "2024.11-rc3", "host": "decoy-web-0"}


#: Feature 80: a small records page with a broken object-level check (an IDOR). Each record
#: belongs to one obviously fake owner, but the endpoint never compares that owner to the
#: signed-in account: any session that signed in successfully can read any record by its
#: number. The flaw is in the decoy app only; the log carries who asked, which record, and
#: who really owns it, so a future ARTEXXETRA rule could compare the two instead of only
#: counting consecutive numbers the way ``walking-records`` does today.
RECORDS_PATH = "/records/"
RECORD_START = 4001
RECORD_COUNT = 18
_RECORD_OWNERS: tuple[str, ...] = (
    "alice-ng",
    "bea-osei",
    "casper-lund",
    "dara-finch",
    "elmo-vance",
)
#: id -> owner. None of the owners is a sign-in account: they stand for other customers,
#: never for the decoy identity doing the walk.
RECORDS: dict[int, str] = {
    RECORD_START + i: _RECORD_OWNERS[i % len(_RECORD_OWNERS)] for i in range(RECORD_COUNT)
}

#: Feature 77: fictitious account names used only by the password-spray step. Distinct
#: from DECOY_ACCOUNTS so the two identity steps stay clearly different shapes: a spray
#: tries few passwords across many accounts, feature 72's replay tries one leaked
#: password across a few named ones. None of these ever signs in.
SPRAY_ACCOUNTS: tuple[str, ...] = (
    "j.ahmadi", "k.oyelaran", "m.castellano", "s.pavlenko", "d.okafor",
    "r.lindqvist", "t.nakamura", "a.fernsby", "p.goud", "l.marchetti",
)  # fmt: skip
#: A short fixed list of common passwords, none of them DECOY_PASSWORD. A spray tries
#: each of these in turn across every account above, rather than lingering on one account.
SPRAY_PASSWORDS: tuple[str, ...] = (
    "Password1!",
    "Welcome123",
    "Summer2026!",
    "Qwerty123!",
)

#: Feature 76: a double-submit CSRF form. ``GET`` issues a cookie and a hidden field that
#: start out equal; ``POST`` refuses unless the cookie it is sent with still matches the
#: field. No ARTEXXETRA rule reads this yet (raw item, issue #189); see attack_judge.py.
CSRF_COOKIE = "tremor_csrf"
TRANSFER_FORM_PATH = "/transfer-form"
TRANSFER_PATH = "/transfer"
_TRANSFER_OK = b'{"ok": true}\n'
_TRANSFER_REFUSED = b'{"error": "refused"}\n'
#: Characters no real key name needs. Mirrors ARTEXXETRA's oddKeyName check in detect/token.go.
_ODD_KEY_CHARS = ("..", "/", "\\", "'", '"', ";", "|", "$", "<", ">")

#: Feature 81: a decoy OAuth-style authorize endpoint. One real client is "registered" with
#: one exact redirect URI; the decoy's checks are deliberately loose in three ways, mirroring
#: the raw backlog item (issue #212): it ignores the redirect's scheme when the host and path
#: otherwise match, it trusts any loopback redirect outright regardless of registration, and
#: its consent cache is keyed on scope alone, so a client that never asked for consent can
#: reuse another client's. No ARTEXXETRA rule reads any of this yet; see attack_judge.py.
OAUTH_AUTHORIZE_PATH = "/oauth/authorize"
OAUTH_CLIENT_ID = "decoy-native-app"
OAUTH_REGISTERED_REDIRECT = "https://staging.example.invalid/callback"
OAUTH_SCOPE = "profile"
#: Hosts the decoy treats as loopback, and so trusts without checking registration at all.
_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def forged_token(account: str) -> str:
    """A bearer token with no signing method at all. ARTEX calls this one forged outright."""
    header = _b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    payload = _b64url(json.dumps({"sub": account}).encode())
    return f"{header}.{payload}."


def tampered_token(account: str, *, nonce: int) -> str:
    """A bearer token that claims a real signing method, with a signature nobody could produce.

    The decoy has no real signing secret, so every such token is refused the same way: as a
    bad signature. Several of these from one source are what ARTEX's tampered-token rule counts.
    """
    header = _b64url(json.dumps({"alg": "HS256", "kid": "2025-12"}).encode())
    payload = _b64url(json.dumps({"sub": account, "nonce": nonce}).encode())
    signature = _b64url(f"not-a-real-signature-{nonce}".encode())
    return f"{header}.{payload}.{signature}"


def _decode_segment(segment: str) -> dict[str, Any]:
    padded = segment + "=" * (-len(segment) % 4)
    data = json.loads(base64.urlsafe_b64decode(padded.encode()))
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def judge_bearer_token(token: str) -> tuple[bool, str, str, str]:
    """Judge one bearer token as the decoy app's sign-in would.

    Returns ``(accepted, reason, algorithm, key_id)``. Never accepts: the decoy holds no
    signing secret of its own, so a syntactically fine token is refused as tampered, exactly
    like one from a real server whose key has changed.
    """
    parts = token.split(".")
    if len(parts) != 3:
        return False, "malformed token", "", ""
    try:
        header = _decode_segment(parts[0])
    except (ValueError, UnicodeDecodeError):
        return False, "malformed token", "", ""
    algorithm = str(header.get("alg", ""))
    key_id = str(header.get("kid", ""))
    if algorithm.lower() == "none":
        return False, "unsigned token", algorithm, key_id
    if any(ch in key_id for ch in _ODD_KEY_CHARS):
        return False, "unknown key", algorithm, key_id
    return False, "bad signature", algorithm, key_id


def judge_signin(account: str, password: str) -> tuple[bool, str]:
    """Judge one account/password sign-in. Returns ``(accepted, reason)``."""
    if account not in DECOY_ACCOUNTS:
        return False, "unknown account"
    if password != DECOY_PASSWORD:
        return False, "wrong password"
    return True, ""


def session_token(account: str) -> str:
    """The decoy's one-piece 'session' for a signed-in account.

    It is not a real session: there is no store behind it, and it proves nothing beyond
    the account's own name. It only has to let the record endpoint log who asked without
    the decoy holding state across requests; the deliberate flaw is downstream of this, in
    ``judge_record_access`` never comparing that account to a record's owner.
    """
    return f"sess-{account}"


def _account_for_session(session: str) -> str:
    account = session.removeprefix("sess-")
    return account if session.startswith("sess-") and account in DECOY_ACCOUNTS else ""


def judge_record_access(session: str, record_id: int) -> tuple[bool, str, str]:
    """Judge one ``GET`` of a record as the decoy app's (broken) check would.

    Returns ``(accepted, reason, owner)``. ``owner`` is the record's real owner whenever the
    record exists, whatever the call turns out. The decoy accepts whenever the session names
    a known account and the record exists, with no comparison between that account and the
    owner at all: that missing comparison is the deliberate flaw this step targets.
    """
    account = _account_for_session(session)
    owner = RECORDS.get(record_id, "")
    if not account:
        return False, "no session", owner
    if record_id not in RECORDS:
        return False, "unknown record", owner
    return True, "", owner


def record_log_line(
    *,
    when: datetime,
    source: str,
    account: str,
    record_id: int,
    owner: str,
    result: str,
    reason: str,
) -> str:
    """One record-walk read, in the app-log shape ARTEXXETRA's ``walking-records`` rule
    reads (``account``, ``action``, ``object``, ``result``). ``owner`` rides along too, kept
    by Tremor and dropped by ARTEX's reader today, for a future rule that would compare it
    with ``account`` instead of only counting consecutive numbers.
    """
    record = {
        "time": utc_millis(when),
        "source": source,
        "account": account,
        "action": "record-read",
        "object": f"record/{record_id}",
        "result": result,
        "reason": reason,
        "method": "GET",
        "path": f"{RECORDS_PATH}{record_id}",
        "owner": owner,
    }
    return json.dumps(record, sort_keys=True)


def new_csrf_token() -> str:
    """A fresh token for one double-submit CSRF form. Not a secret; it only has to be hard
    to guess, since its security comes from matching the cookie, not from being unknown."""
    return secrets.token_hex(16)


def csrf_form_page(token: str) -> str:
    """The transfer form, with the token in a hidden field matching the cookie just set."""
    return (
        "<!doctype html>\n<html><head><title>Staging site</title></head>\n"
        "<body><h1>Transfer</h1>\n"
        f'<form method="post" action="{TRANSFER_PATH}">\n'
        f'<input type="hidden" name="csrf_token" value="{token}">\n'
        '<button type="submit">Send</button>\n</form></body></html>\n'
    )


def judge_csrf(cookie_value: str, body_token: str) -> tuple[bool, str]:
    """Judge one double-submit CSRF POST as the decoy app would. Returns ``(accepted, reason)``.

    The check is a straight match: the token the form's hidden field carried in the body must
    be the same one the ``CSRF_COOKIE`` cookie still carries. A captured token replayed with a
    different (swapped) cookie, or no cookie at all, is refused.
    """
    if not cookie_value:
        return False, "missing csrf cookie"
    if not body_token:
        return False, "missing csrf field"
    if cookie_value != body_token:
        return False, "cookie does not match token"
    return True, ""


def csrf_log_line(
    *,
    when: datetime,
    source: str,
    cookie_token: str,
    body_token: str,
    result: str,
    reason: str,
) -> str:
    """One double-submit CSRF check, in a shape a future ARTEXXETRA rule could read: it would
    need to watch refused ``/transfer`` POSTs whose cookie and body token both arrived
    non-empty but different, from one source, separately from a plain missing-cookie refusal.
    """
    record = {
        "time": utc_millis(when),
        "source": source,
        "action": "csrf-check",
        "result": result,
        "reason": reason,
        "method": "POST",
        "path": TRANSFER_PATH,
        "cookieToken": cookie_token,
        "bodyToken": body_token,
    }
    return json.dumps(record, sort_keys=True)


def judge_oauth_authorize(
    *,
    client_id: str,
    redirect_uri: str,
    scope: str,
    consent: str,
    cached_scopes: set[str],
) -> tuple[bool, str]:
    """Judge one authorize call as the decoy app's (flawed) checks would.

    Returns ``(accepted, reason)``. ``reason`` is empty only for a plain exact match; every
    other accepted reason names which loose check let the call through, so a future ARTEX rule
    could tell a clean sign-in from one of these. Does not mutate ``cached_scopes``: the caller
    adds ``scope`` to it after a ``consent="fresh"`` acceptance, since only the caller knows
    whether this call is the one a real rule would treat as the user's own grant.
    """
    registered = urlsplit(OAUTH_REGISTERED_REDIRECT)
    given = urlsplit(redirect_uri)
    if given.hostname in _LOOPBACK_HOSTS:
        redirect_reason = "loopback redirect treated as trusted"
    elif (given.hostname, given.path) == (registered.hostname, registered.path):
        redirect_reason = (
            "" if given.scheme == registered.scheme else "redirect scheme ignored in match"
        )
    else:
        return False, "redirect_uri not registered"
    if consent == "fresh":
        return True, redirect_reason
    if consent == "cached":
        if scope in cached_scopes:
            # Accepted with no fresh grant from this client at all: the cache does not check
            # who is asking, only whether the scope was ever approved for anyone.
            return True, "consent reused from cache, not scoped to client"
        return False, "no consent on file"
    return False, "unknown consent value"


def oauth_log_line(
    *,
    when: datetime,
    source: str,
    client_id: str,
    redirect_uri: str,
    scope: str,
    consent: str,
    result: str,
    reason: str,
) -> str:
    """One authorize call, in a shape a future ARTEXXETRA rule could read: it would need to
    watch accepted calls whose reason is not empty, or a scope accepted under ``consent=cached``
    for a client that never itself sent ``consent=fresh`` for that scope.
    """
    record = {
        "time": utc_millis(when),
        "source": source,
        "action": "oauth-authorize",
        "result": result,
        "reason": reason,
        "method": "GET",
        "path": OAUTH_AUTHORIZE_PATH,
        "clientId": client_id,
        "redirectUri": redirect_uri,
        "scope": scope,
        "consent": consent,
    }
    return json.dumps(record, sort_keys=True)


def identity_log_line(
    *,
    when: datetime,
    source: str,
    account: str,
    result: str,
    reason: str,
    algorithm: str,
    key_id: str,
) -> str:
    """One sign-in attempt, in the form ARTEXXETRA's application log reader takes."""
    record = {
        "time": utc_millis(when),
        "source": source,
        "account": account,
        "action": "sign-in",
        "result": result,
        "method": "POST",
        "path": _SIGNIN_PATH,
        "reason": reason,
        "algorithm": algorithm,
        "keyId": key_id,
    }
    return json.dumps(record, sort_keys=True)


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
    #: Feature 81: scopes ever granted fresh consent, for the life of this server. Shared by
    #: every request, which is exactly the flaw: it is not kept per client.
    oauth_cached_scopes: set[str] = set()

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
            if path == TRANSFER_FORM_PATH:
                token = new_csrf_token()
                body = csrf_form_page(token).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Set-Cookie", f"{CSRF_COOKIE}={token}; Path=/")
                self.end_headers()
                if send_body:
                    self.wfile.write(body)
                self._log(200, len(body), when)
                return
            if path == OAUTH_AUTHORIZE_PATH:
                self._oauth_authorize(when, send_body=send_body)
                return
            if path.startswith(RECORDS_PATH):
                self._record_read(path[len(RECORDS_PATH) :], when, send_body=send_body)
                return
            if path == "/":
                status, body, ctype = 200, _HOME_PAGE.encode(), "text/html"
            elif path == LEAK_PATH:
                # Served as a real file would be: a careless staging site exposing one.
                status, body, ctype = 200, _LEAK_BODY, "text/plain"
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

        def _identity_log(
            self,
            when: datetime,
            *,
            account: str,
            result: str,
            reason: str,
            algorithm: str,
            key_id: str,
        ) -> None:
            line = identity_log_line(
                when=when,
                source=self.client_address[0],
                account=account,
                result=result,
                reason=reason,
                algorithm=algorithm,
                key_id=key_id,
            )
            with lock:
                write(line)

        def _login(self) -> None:
            when = clock()
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(length, MAX_BODY_BYTES)) if length else b""
            if length > MAX_BODY_BYTES:
                self.close_connection = True
            auth = self.headers.get("Authorization", "")
            payload: Any = None
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
                accepted, reason, algorithm, key_id = judge_bearer_token(token)
                account = ""
                try:
                    claims = _decode_segment(token.split(".")[1])
                    account = str(claims.get("sub", ""))
                except (ValueError, IndexError, UnicodeDecodeError):
                    pass
            else:
                try:
                    payload = json.loads(body or b"{}")
                except ValueError:
                    payload = {}
                account = str(payload.get("account", "")) if isinstance(payload, dict) else ""
                password = str(payload.get("password", "")) if isinstance(payload, dict) else ""
                accepted, reason = judge_signin(account, password)
                algorithm, key_id = "", ""
            # Logged before the response is sent, so both log lines are already written by
            # the time the caller can see a reply and act on it.
            self._identity_log(
                when,
                account=account,
                result="success" if accepted else "failure",
                reason=reason,
                algorithm=algorithm,
                key_id=key_id,
            )
            if accepted:
                status = 200
                body_obj: dict[str, Any] = {"ok": True, "session": session_token(account)}
                diagnostics = debug_diagnostics(payload)
                if diagnostics is not None:
                    body_obj[DEBUG_PARAM] = diagnostics
                resp = json.dumps(body_obj).encode()
            else:
                status, resp = 401, _LOGIN_REFUSED
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            self._log(status, len(resp), when)

        def _record_read(self, id_text: str, when: datetime, *, send_body: bool) -> None:
            auth = self.headers.get("Authorization", "")
            session = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            try:
                record_id = int(id_text)
            except ValueError:
                record_id = -1
            accepted, reason, owner = judge_record_access(session, record_id)
            line = record_log_line(
                when=when,
                source=self.client_address[0],
                account=_account_for_session(session),
                record_id=record_id,
                owner=owner,
                result="success" if accepted else "denied",
                reason=reason,
            )
            with lock:
                write(line)
            if accepted:
                status = 200
                body = json.dumps(
                    {"id": record_id, "owner": owner, "note": "decoy record, not real data"}
                ).encode()
            elif reason == "unknown record":
                status, body = 404, b'{"error": "not found"}\n'
            else:
                status, body = 401, b'{"error": "unauthorized"}\n'
            self._respond(status, body, ctype="application/json", send_body=send_body)
            self._log(status, len(body), when)

        def _oauth_authorize(self, when: datetime, *, send_body: bool) -> None:
            query = parse_qs(urlsplit(self.path).query)

            def one(name: str) -> str:
                values = query.get(name) or [""]
                return values[0]

            client_id, redirect_uri, scope, consent = (
                one("client_id"),
                one("redirect_uri"),
                one("scope"),
                one("consent"),
            )
            with lock:
                accepted, reason = judge_oauth_authorize(
                    client_id=client_id,
                    redirect_uri=redirect_uri,
                    scope=scope,
                    consent=consent,
                    cached_scopes=oauth_cached_scopes,
                )
                if accepted and consent == "fresh":
                    oauth_cached_scopes.add(scope)
                line = oauth_log_line(
                    when=when,
                    source=self.client_address[0],
                    client_id=client_id,
                    redirect_uri=redirect_uri,
                    scope=scope,
                    consent=consent,
                    result="accepted" if accepted else "refused",
                    reason=reason,
                )
                write(line)
            if accepted:
                status = 200
                body = json.dumps({"code": secrets.token_hex(8)}).encode()
            else:
                status, body = 400, json.dumps({"error": reason}).encode()
            self._respond(status, body, ctype="application/json", send_body=send_body)
            self._log(status, len(body), when)

        def _cookie_value(self, name: str) -> str:
            raw = self.headers.get("Cookie", "")
            for part in raw.split(";"):
                part = part.strip()
                if part.startswith(f"{name}="):
                    return part[len(name) + 1 :]
            return ""

        def _csrf_log(
            self, when: datetime, *, cookie_token: str, body_token: str, result: str, reason: str
        ) -> None:
            line = csrf_log_line(
                when=when,
                source=self.client_address[0],
                cookie_token=cookie_token,
                body_token=body_token,
                result=result,
                reason=reason,
            )
            with lock:
                write(line)

        def _transfer(self) -> None:
            when = clock()
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(length, MAX_BODY_BYTES)) if length else b""
            if length > MAX_BODY_BYTES:
                self.close_connection = True
            try:
                payload = json.loads(body or b"{}")
            except ValueError:
                payload = {}
            body_token = str(payload.get("csrf_token", "")) if isinstance(payload, dict) else ""
            cookie_token = self._cookie_value(CSRF_COOKIE)
            accepted, reason = judge_csrf(cookie_token, body_token)
            self._csrf_log(
                when,
                cookie_token=cookie_token,
                body_token=body_token,
                result="accepted" if accepted else "refused",
                reason=reason,
            )
            status, resp = (200, _TRANSFER_OK) if accepted else (403, _TRANSFER_REFUSED)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            self._log(status, len(resp), when)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == _SIGNIN_PATH:
                self._login()
            elif path == TRANSFER_PATH:
                self._transfer()
            elif path.startswith("/api/"):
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
