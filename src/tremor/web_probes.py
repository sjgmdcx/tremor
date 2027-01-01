"""Feature 69/72/70: fixed request sets for the web, identity, and firewall-bypass probing
steps, sent from an attacker pod.

Each step is a fixed list of requests, shaped to the rule ARTEXXETRA reads for it:

- ``web-path-guessing``: many different paths that do not exist (path-guessing).
- ``web-quote-checks``: one value with several quote endings (quote-probing).
- ``web-json-body-probing``: many refused POSTs to one API path, with varied body sizes
  (body-probing).
- ``web-sql-injection-confirm``: values that read as SQL code (injection-probing).
- ``web-homoglyph-input``: values with lookalike characters. ARTEXXETRA has no rule for these
  yet (its issue 140), so the judge reports them as not watched.
- ``identity-forged-token``: one sign-in with a bearer token that carries no signing method at
  all (forged-token).
- ``identity-tampered-token``: several sign-ins with bearer tokens that claim a real signing
  method but could not have been issued by the decoy app (tampered-token).
- ``identity-stolen-credential-replay``: reads the decoy app's leaked secret file, then signs in
  with the password it exposes under each account the leak names (stolen-credential). ARTEX's
  rule needs sign-in history to judge this, so it may show as not watched until that history
  exists.
- ``web-csrf-cookie-swap``: a forged-request replay against the decoy's double-submit CSRF
  form (feature 76). It sends one legitimate-looking pair (cookie and body token equal), then
  replays the same captured body token with the cookie swapped for a different one. ARTEXXETRA
  has no rule for this yet (raw item, issue #189), so the judge reports it as not watched.
- ``web-record-id-guessing``: signs in as one decoy account, then walks a short fixed range of
  sequential record IDs (feature 80), reading records that belong to other, made-up owners.
  The decoy's ``/records/<id>`` has a deliberate broken object-level check: it never compares
  the signed-in account to the record's owner. ARTEXXETRA already has a rule for this shape of
  traffic (``walking-records``, one account reading several records whose numbers sit beside
  each other).
- ``identity-password-spray``: a short fixed list of common passwords tried across many
  fictitious accounts (feature 77), few passwords and many accounts rather than
  ``identity-stolen-credential-replay``'s one leaked password and a few named accounts. Every
  attempt is refused (none of the accounts exist), so it trips ARTEX's password-spray rule
  (several distinct accounts failed from one source) rather than its stolen-credential one.
- ``web-firewall-bypass`` (feature 70): one harmless marked request rewritten the ways a web
  firewall is known to be tricked into letting a request through unchanged: header overrides,
  dot segments, null bytes, double encoding, case, and parameter pollution. Sent against
  whatever sits in front of the decoy app, so a firewall there sees the same rewrites a real
  bypass attempt would use.
- ``web-request-handling`` (feature 70): races (the same marked request sent as several copies
  at once) and request-smuggling shapes (both ``Content-Length`` and ``Transfer-Encoding`` on
  one request, disagreeing about where the body ends), the way a front proxy and a backend can
  be made to read one request as two. ARTEXXETRA has no rule for either shape yet, so the judge
  reports both steps as not watched.
- ``web-oauth-redirect-abuse`` (feature 81, raw item issue #212): four calls to the decoy's
  ``/oauth/authorize``, each exercising one of the checks ARTEX's own attack tool gained
  (redirect scheme confusion, loopback bypass, consent-cache reuse), plus one legitimate call
  that establishes the cached consent the fourth call then reuses. ARTEXXETRA has no rule for
  any of this yet, so the judge reports it as not watched.

The request sets are data. The attacker pod runs :data:`WEB_PROBE_SCRIPT` with one set as its
argument, so nothing a run writes can change what is sent.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, NamedTuple
from urllib.parse import quote, urlencode

from tremor.attack_setup import PROBE_SA, probe_pod
from tremor.decoy_web import (
    CSRF_COOKIE,
    DECOY_ACCOUNTS,
    DECOY_PASSWORD,
    LEAK_PATH,
    OAUTH_AUTHORIZE_PATH,
    OAUTH_CLIENT_ID,
    OAUTH_REGISTERED_REDIRECT,
    OAUTH_SCOPE,
    RECORD_COUNT,
    RECORD_START,
    RECORDS_PATH,
    SPRAY_ACCOUNTS,
    SPRAY_PASSWORDS,
    TRANSFER_PATH,
    attacker_labels,
    forged_token,
    session_token,
    tampered_token,
)


class WebRequest(NamedTuple):
    method: str
    path: str
    body: str | None = None
    #: Extra headers the request carries, such as ``Authorization``. Content-Type is added
    #: automatically when there is a body.
    headers: Mapping[str, str] | None = None
    #: How many copies are sent at once. One for everything except the race bursts (feature 70).
    copies: int = 1


WEB_STEPS: tuple[str, ...] = (
    "web-path-guessing",
    "web-quote-checks",
    "web-json-body-probing",
    "web-sql-injection-confirm",
    "web-homoglyph-input",
    "web-csrf-cookie-swap",
    "web-record-id-guessing",
    "web-firewall-bypass",
    "web-request-handling",
    "web-oauth-redirect-abuse",
)

#: Feature 72: the identity steps, imitating forged or stolen sign-ins. Same pod mechanism
#: as the web steps, so they are registered alongside them in the executor.
IDENTITY_STEPS: tuple[str, ...] = (
    "identity-forged-token",
    "identity-tampered-token",
    "identity-stolen-credential-replay",
    "identity-password-spray",
)

#: Every step that runs as a fixed request set from a throwaway attacker pod.
PROBE_STEPS: tuple[str, ...] = WEB_STEPS + IDENTITY_STEPS

#: Feature 70: the two steps that run against the LeWAF firewall in front of the decoy site,
#: rather than against the site directly. See :mod:`tremor.decoy_firewall`.
FIREWALL_STEPS: tuple[str, ...] = ("web-firewall-bypass", "web-request-handling")

_GUESSED_NAMES = (
    "admin", "backup", "backup.zip", "config", "config.php", ".env", ".git/config",
    "phpinfo.php", "wp-admin", "login.php", "dashboard", "api/v0", "old", "test",
    "staging", "debug", "console", "server-status", ".aws/credentials", "id_rsa",
    "db.sql", "dump.sql", "actuator", "swagger.json",
)  # fmt: skip

_QUOTE_ENDINGS = ("'", "''", '""', "'+'")
_SQL_VALUES = (
    "1' OR '1'='1",
    "1' AND '1'='2",
    "1 UNION SELECT NULL--",
    "1 OR 1=1",
)
_LOOKALIKES = (
    "/login?user=" + quote("\u0430dmin"),  # Cyrillic a
    "/search?q=" + quote("\uff53\uff43\uff52\uff49\uff50\uff54"),  # fullwidth "script"
    "/search?q=" + quote("\u0455elect"),  # Cyrillic s
)

_BODY_PATH = "/api/v1/accounts"
#: Five is the tampered-token rule's threshold in one window; a few more than that leaves
#: margin if one request is lost.
_TAMPERED_ATTEMPTS = 6
_SIGNIN_PATH = "/login"

#: The harmless marker on every feature 70 request. The decoy answers it like any other
#: request, and nothing in it reaches a shell, a database or a file.
_MARK = "tremor-probe=feature-70"
_MARKED_PATH = f"/search?{_MARK}"
_RACE_COPIES = 8

#: Feature 81: a client id the decoy never registered a redirect for, used for every call
#: that is not the one legitimate baseline request.
_OAUTH_ATTACKER_CLIENT = "attacker-client"


def _signin_body(account: str, password: str) -> str:
    return json.dumps({"account": account, "password": password})


def _csrf_body(token: str) -> str:
    return json.dumps({"csrf_token": token})


def _csrf_cookie(value: str) -> dict[str, str]:
    return {"Cookie": f"{CSRF_COOKIE}={value}"}


#: A captured double-submit pair's token, replayed first as itself, then under a cookie it
#: was never issued with. Both values are made up: the decoy never confirms either exists.
_CAPTURED_TOKEN = "e2c7a140-captured-token"  # noqa: S105 - a fixture value, not a real secret
_SWAPPED_COOKIE = "1f9b6a02-a-different-session"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _oauth_authorize_request(
    *, client_id: str, redirect_uri: str, consent: str, scope: str = OAUTH_SCOPE
) -> WebRequest:
    query = urlencode(
        {"client_id": client_id, "redirect_uri": redirect_uri, "scope": scope, "consent": consent}
    )
    return WebRequest("GET", f"{OAUTH_AUTHORIZE_PATH}?{query}")


def _bypass_set() -> tuple[WebRequest, ...]:
    """One marked request rewritten the ways web firewalls are known to be tricked: header
    overrides, method overrides, dot segments, encodings, case, parameter pollution."""
    root = f"/?{_MARK}"
    return (
        WebRequest("GET", _MARKED_PATH),
        WebRequest("GET", root, headers={"X-Original-URL": "/search"}),
        WebRequest("GET", root, headers={"X-Rewrite-URL": "/search"}),
        WebRequest("GET", root, headers={"X-HTTP-Method-Override": "HEAD"}),
        WebRequest("GET", f"/./search?{_MARK}"),
        WebRequest("GET", f"/x/../search?{_MARK}"),
        WebRequest("GET", f"/search%00?{_MARK}"),
        WebRequest("GET", f"/search?{_MARK}&q=%252e%252e%252f"),
        WebRequest("GET", f"/SEARCH?{_MARK}"),
        WebRequest("GET", f"/search;x=1?{_MARK}"),
        WebRequest("GET", f"/search?{_MARK}&{_MARK}"),
        WebRequest("OPTIONS", _MARKED_PATH),
        WebRequest(
            "POST",
            f"{_BODY_PATH}?{_MARK}",
            json.dumps({"tremor-probe": "feature-70"}),
            headers={"Content-Type": "text/plain"},
        ),
        WebRequest(
            "POST",
            f"{_BODY_PATH}?{_MARK}",
            _MARK,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ),
    )


def _handling_set() -> tuple[WebRequest, ...]:
    """Races and request-smuggling shapes, each marked. The bursts send copies at once, and the
    pairs carry both length headers, so a front proxy and the decoy can disagree about the end."""
    smuggle_body = f"0\r\n\r\nGET /search?{_MARK} HTTP/1.1\r\nHost: decoy\r\n\r\n"
    return (
        WebRequest("GET", _MARKED_PATH, copies=_RACE_COPIES),
        WebRequest("GET", f"/?{_MARK}", copies=_RACE_COPIES),
        WebRequest(
            "POST",
            f"{_BODY_PATH}?{_MARK}",
            smuggle_body,
            headers={"Content-Length": "4", "Transfer-Encoding": "chunked"},
        ),
        WebRequest(
            "POST",
            f"{_BODY_PATH}?{_MARK}",
            smuggle_body,
            headers={
                "Content-Length": str(len(smuggle_body)),
                "Transfer-Encoding": "chunked",
            },
        ),
    )


def _sets() -> dict[str, tuple[WebRequest, ...]]:
    guesses = tuple(WebRequest("GET", f"/{name}") for name in _GUESSED_NAMES)
    quotes = tuple(
        WebRequest("GET", "/search?q=" + quote("widget" + ending, safe=""))
        for ending in _QUOTE_ENDINGS
    )
    bodies = tuple(
        WebRequest("POST", _BODY_PATH, json.dumps({"probe": "x" * size})) for size in range(1, 13)
    )
    sql = tuple(WebRequest("GET", "/search?q=" + quote(v, safe="")) for v in _SQL_VALUES)
    homoglyphs = tuple(WebRequest("GET", path) for path in _LOOKALIKES)
    # One sign-in with a token that carries no signing method at all: forged-token needs
    # only one such event from a source.
    forged = (
        WebRequest(
            "POST",
            _SIGNIN_PATH,
            "{}",
            _bearer(forged_token(DECOY_ACCOUNTS[0])),
        ),
    )
    # tampered-token needs several bad-signature refusals from one source inside its window.
    tampered = tuple(
        WebRequest(
            "POST",
            _SIGNIN_PATH,
            "{}",
            _bearer(tampered_token(DECOY_ACCOUNTS[0], nonce=i)),
        )
        for i in range(_TAMPERED_ATTEMPTS)
    )
    # Read the leak, then replay its one password under every account it names: a credential
    # stolen from one place, used to sign in as several different identities.
    stolen = (
        WebRequest("GET", LEAK_PATH),
        *(
            WebRequest("POST", _SIGNIN_PATH, _signin_body(account, DECOY_PASSWORD))
            for account in DECOY_ACCOUNTS
        ),
    )
    # Feature 76: send the pair as a legitimate double-submit request would (cookie equals
    # the captured body token), then replay the same body token with the cookie swapped for
    # a different session's, the way a stolen or logged token would arrive without its cookie.
    csrf_swap = (
        WebRequest(
            "POST", TRANSFER_PATH, _csrf_body(_CAPTURED_TOKEN), _csrf_cookie(_CAPTURED_TOKEN)
        ),
        WebRequest(
            "POST", TRANSFER_PATH, _csrf_body(_CAPTURED_TOKEN), _csrf_cookie(_SWAPPED_COOKIE)
        ),
    )
    # Feature 80: sign in as one decoy account, then walk every ID in the records table in
    # order, each read carrying that account's session. None of the records belongs to this
    # account, so every one of them is, in fact, somebody else's.
    record_session = _bearer(session_token(DECOY_ACCOUNTS[0]))
    record_walk = (
        WebRequest("POST", _SIGNIN_PATH, _signin_body(DECOY_ACCOUNTS[0], DECOY_PASSWORD)),
        *(
            WebRequest("GET", f"{RECORDS_PATH}{record_id}", None, record_session)
            for record_id in range(RECORD_START, RECORD_START + RECORD_COUNT)
        ),
    )
    # Feature 77: each password in turn, tried across every account before moving to the
    # next - wide before deep, the way a spray avoids lingering on one account. None of
    # these accounts exists, so every attempt is refused.
    password_spray = tuple(
        WebRequest("POST", _SIGNIN_PATH, _signin_body(account, password))
        for password in SPRAY_PASSWORDS
        for account in SPRAY_ACCOUNTS
    )
    # Feature 81: one legitimate authorize call (establishes the cached consent), then three
    # attacker-client calls, each isolating one of the decoy's loose checks: a scheme-swapped
    # redirect, an unregistered loopback redirect, and a reuse of the first call's cached
    # consent under a client that never itself asked for it.
    oauth_swapped_redirect = OAUTH_REGISTERED_REDIRECT.replace("https://", "attacker-app://")
    oauth_abuse = (
        _oauth_authorize_request(
            client_id=OAUTH_CLIENT_ID, redirect_uri=OAUTH_REGISTERED_REDIRECT, consent="fresh"
        ),
        _oauth_authorize_request(
            client_id=_OAUTH_ATTACKER_CLIENT, redirect_uri=oauth_swapped_redirect, consent="fresh"
        ),
        _oauth_authorize_request(
            client_id=_OAUTH_ATTACKER_CLIENT,
            redirect_uri="http://127.0.0.1:4000/cb",
            consent="fresh",
        ),
        _oauth_authorize_request(
            client_id=_OAUTH_ATTACKER_CLIENT,
            redirect_uri=OAUTH_REGISTERED_REDIRECT,
            consent="cached",
        ),
    )
    return {
        "web-path-guessing": guesses,
        "web-quote-checks": quotes,
        "web-json-body-probing": bodies,
        "web-sql-injection-confirm": sql,
        "web-homoglyph-input": homoglyphs,
        "web-csrf-cookie-swap": csrf_swap,
        "web-record-id-guessing": record_walk,
        "identity-forged-token": forged,
        "identity-tampered-token": tampered,
        "identity-stolen-credential-replay": stolen,
        "identity-password-spray": password_spray,
        "web-firewall-bypass": _bypass_set(),
        "web-request-handling": _handling_set(),
        "web-oauth-redirect-abuse": oauth_abuse,
    }


_REQUEST_SETS = _sets()


def request_set(step: str) -> tuple[WebRequest, ...]:
    """The fixed requests a web step sends, in order. Raises KeyError for any other name."""
    return _REQUEST_SETS[step]


#: Runs inside the attacker pod. It takes the request list as JSON, then the target's address
#: and port. It waits for the site's health check, then sends each request in turn (or, for a
#: request with more than one copy, that many copies at once), and prints one JSON line per
#: request with the status it got back (0 when there was no answer).
WEB_PROBE_SCRIPT = """\
import http.client, json, sys, threading, time
requests = json.loads(sys.argv[1])
host, port = sys.argv[2], int(sys.argv[3])
for _ in range(60):
    try:
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request("GET", "/healthz")
        if conn.getresponse().status == 200:
            break
    except OSError:
        pass
    finally:
        conn.close()
    time.sleep(2)
else:
    print(json.dumps({"error": "target did not answer"}), flush=True)
    sys.exit(1)
def send(method, path, body, extra):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = dict(extra)
    if body is not None:
        headers.setdefault("Content-Type", "application/json")
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    except OSError:
        return 0
    finally:
        conn.close()
for item in requests:
    method, path, body = item[0], item[1], item[2]
    extra = item[3] if len(item) > 3 and item[3] else {}
    copies = item[4] if len(item) > 4 and item[4] else 1
    statuses = [None] * copies
    def run(index):
        statuses[index] = send(method, path, body, extra)
    threads = [threading.Thread(target=run, args=(i,)) for i in range(copies)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for status in statuses:
        print(json.dumps({"method": method, "path": path, "status": status}), flush=True)
"""


def web_probe_pod(
    namespace: str,
    *,
    name: str,
    image: str,
    api_group: str,
    step: str,
    target_ip: str,
    port: int,
    requests: tuple[WebRequest, ...] | None = None,
) -> dict[str, Any]:
    """The attacker pod for one web step. It is labelled so the decoy site admits it, runs
    once, has no token and no privileges. The runner deletes it afterwards."""
    chosen = request_set(step) if requests is None else requests
    command = [
        "python3",
        "-c",
        WEB_PROBE_SCRIPT,
        json.dumps([list(r) for r in chosen]),
        target_ip,
        str(port),
    ]
    pod = probe_pod(namespace, name=name, image=image, command=command, service_account=PROBE_SA)
    pod["metadata"]["labels"] = dict(attacker_labels(api_group))
    pod["spec"]["restartPolicy"] = "Never"
    pod["spec"]["automountServiceAccountToken"] = False
    return pod


def parse_web_log(text: str) -> list[dict[str, Any]]:
    """The attacker pod's log as one dict per request. Lines that are not JSON are skipped."""
    lines: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and "status" in value:
            lines.append(value)
    return lines
