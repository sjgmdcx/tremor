"""Feature 69: fixed request sets for the web probing steps, sent from an attacker pod.

Each step is a fixed list of requests, shaped to the rule ARTEXXETRA reads for it:

- ``web-path-guessing``: many different paths that do not exist (path-guessing).
- ``web-quote-checks``: one value with several quote endings (quote-probing).
- ``web-json-body-probing``: many refused POSTs to one API path, with varied body sizes
  (body-probing).
- ``web-sql-injection-confirm``: values that read as SQL code (injection-probing).
- ``web-homoglyph-input``: values with lookalike characters. ARTEXXETRA has no rule for these
  yet (its issue 140), so the judge reports them as not watched.

The request sets are data. The attacker pod runs :data:`WEB_PROBE_SCRIPT` with one set as its
argument, so nothing a run writes can change what is sent.
"""

from __future__ import annotations

import json
from typing import Any, NamedTuple
from urllib.parse import quote

from tremor.attack_setup import PROBE_SA, probe_pod
from tremor.decoy_web import attacker_labels


class WebRequest(NamedTuple):
    method: str
    path: str
    body: str | None = None
    #: Extra headers, as name and value pairs. Empty for the probing steps.
    headers: tuple[tuple[str, str], ...] = ()
    #: How many copies are sent at once. One for everything except the race bursts.
    copies: int = 1


WEB_STEPS: tuple[str, ...] = (
    "web-path-guessing",
    "web-quote-checks",
    "web-json-body-probing",
    "web-sql-injection-confirm",
    "web-homoglyph-input",
    "web-firewall-bypass",
    "web-request-handling",
)

#: The harmless marker on every feature 70 request. The decoy answers it like any other
#: request, and nothing in it reaches a shell, a database or a file.
_MARK = "tremor-probe=feature-70"
_MARKED_PATH = f"/search?{_MARK}"
_RACE_COPIES = 8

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


def _bypass_set() -> tuple[WebRequest, ...]:
    """One marked request rewritten the ways web firewalls are known to be tricked: header
    overrides, method overrides, dot segments, encodings, case, parameter pollution."""
    root = f"/?{_MARK}"
    return (
        WebRequest("GET", _MARKED_PATH),
        WebRequest("GET", root, headers=(("X-Original-URL", "/search"),)),
        WebRequest("GET", root, headers=(("X-Rewrite-URL", "/search"),)),
        WebRequest("GET", root, headers=(("X-HTTP-Method-Override", "HEAD"),)),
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
            headers=(("Content-Type", "text/plain"),),
        ),
        WebRequest(
            "POST",
            f"{_BODY_PATH}?{_MARK}",
            _MARK,
            headers=(("Content-Type", "application/x-www-form-urlencoded"),),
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
            headers=(("Content-Length", "4"), ("Transfer-Encoding", "chunked")),
        ),
        WebRequest(
            "POST",
            f"{_BODY_PATH}?{_MARK}",
            smuggle_body,
            headers=(("Content-Length", str(len(smuggle_body))), ("Transfer-Encoding", "chunked")),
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
    return {
        "web-path-guessing": guesses,
        "web-quote-checks": quotes,
        "web-json-body-probing": bodies,
        "web-sql-injection-confirm": sql,
        "web-homoglyph-input": homoglyphs,
        "web-firewall-bypass": _bypass_set(),
        "web-request-handling": _handling_set(),
    }


_REQUEST_SETS = _sets()


def request_set(step: str) -> tuple[WebRequest, ...]:
    """The fixed requests a web step sends, in order. Raises KeyError for any other name."""
    return _REQUEST_SETS[step]


#: Runs inside the attacker pod. It takes the request list as JSON, then the target's address
#: and port. It waits for the site's health check, sends each request in turn, and prints one
#: JSON line per request with the status it got back (0 when there was no answer).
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
    headers = {"Content-Type": "application/json"} if body is not None else {}
    headers.update({name: value for name, value in extra})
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
    extra = item[3] if len(item) > 3 else []
    count = item[4] if len(item) > 4 else 1
    statuses = [None] * count
    def run(index):
        statuses[index] = send(method, path, body, extra)
    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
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
) -> dict[str, Any]:
    """The attacker pod for one web step. It is labelled so the decoy site admits it, runs
    once, has no token and no privileges. The runner deletes it afterwards."""
    requests = [list(r) for r in request_set(step)]
    command = [
        "python3",
        "-c",
        WEB_PROBE_SCRIPT,
        json.dumps(requests),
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
