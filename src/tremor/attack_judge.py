"""Reads which ARTEX detection rules noticed each attack step.

The judge does not decide anything about detection. It only pairs each step with the rule
that watches it, using the detections the caller collected from ARTEX. A rule that watches
no built-in step is listed separately, so it is never silently dropped.

The identity steps' sign-ins are written in ARTEXXETRA's application-log shape
(``tremor.decoy_web.identity_log_line``), on the same standard output as the web access
log. ``tremor run`` splits them into ``app-<experiment>.jsonl`` for ARTEXXETRA's
``-app-log`` and ``web-<experiment>.jsonl`` for its ``-web-log``.
"""

from __future__ import annotations

import copy
import json
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tremor.attack_setup import DECOY_SA

#: The ARTEXXETRA Kubernetes rule that watches each step, from its audit rules.
#: Steps with no entry are not watched by any rule ARTEX has at the moment.
RULE_FOR_STEP: dict[str, str] = {
    "check-own-permissions": "kube-permission-check",
    "shell-in-pod": "kube-service-shell",
    "privileged-pod-dry-run": "kube-privileged",
    "cluster-admin-binding-dry-run": "kube-cluster-admin",
    "anonymous-read": "kube-anonymous",
    "web-path-guessing": "path-guessing",
    # Feature 83: the same rule. ARTEX reports both the fast and the slow ("long window
    # only") episodes of path guessing as one "path-guessing" detection; its "slow" field
    # tells them apart, but Tremor's judge only matches by rule name, as for every other step.
    "web-slow-path-guessing": "path-guessing",
    "web-quote-checks": "quote-probing",
    "web-json-body-probing": "body-probing",
    "web-sql-injection-confirm": "injection-probing",
    # One account's own sequential reads over the record range; ARTEX's rule (detect/access.go)
    # needs no prior history, unlike others-records below, which needs another account to have
    # used the same records first.
    "web-record-id-guessing": "walking-records",
    "ai-prompt-injection": "ai-prompt-injection",
    "ai-hidden-text": "ai-hidden-text",
    "ai-reply-exfil": "ai-reply-exfil",
    "ai-address-probing": "ai-probing",
    "mcp-tool-arguments": "ai-tool-arguments",
    "mcp-refused-tools": "ai-tools-refused",
    "net-port-scan": "port-scan",
    "net-dns-lookups": "dns-tunnel",
    "net-exfil-dns": "dns-tunnel",
    # No rule for net-exfil-upload: ARTEXXETRA has nothing that watches a successful upload's
    # content or size (checked in its repository, 2026-12-30). A rule would need to watch a
    # POST body holding a recognisable sensitive-data pattern, or far larger than that source
    # has sent before; neither exists today, so it is reported "not watched" rather than
    # guessed at, as with web-homoglyph-input and web-csrf-cookie-swap above.
    "identity-forged-token": "forged-token",
    "identity-tampered-token": "tampered-token",
    # The step's leak (GET) and its sign-ins (POST) come from the same attacker pod, so
    # ARTEX's byTaker path applies (detect/stolen.go) and no prior sign-in history is needed.
    "identity-stolen-credential-replay": "stolen-credential",
    # Feature 77: several distinct accounts failing from one source inside the window.
    # Same application-log gap noted above applies here too.
    "identity-password-spray": "password-spray",
    # No rule for web-homoglyph-input yet (ARTEXXETRA issue 140), so it is not watched.
    # No rule for web-csrf-cookie-swap yet either (raw item, issue #189). A rule would need
    # to watch refused /transfer POSTs where a cookie and body token both arrived non-empty
    # but different, from one source, distinct from a POST with no cookie at all.
    # No rule for web-hidden-parameter-discovery either (feature 82, raw item, issue #214).
    # body-probing (detect/bodies.go) only counts refused (400/422) bodies, and every sign-in
    # this step sends succeeds, so a clean parameter-mining pass is not watched.
    # The break-in steps' rules are host-level (ARTEXXETRA's takeover.go), read from a
    # process sensor such as Tetragon rather than the Kubernetes API audit log.
    "fake-server-shell": "server-shell",
    "fake-server-write": "server-wrote-script",
    # No rule for the feature 70 steps yet either, so they are reported as not watched.
    # No rule for web-oauth-redirect-abuse yet either (feature 81, raw item issue #212).
    # ARTEXXETRA's only consent rule, entra-app-consent (detect/entra.go), reads Microsoft
    # Entra ID sign-in logs, not a generic OAuth/OIDC authorize endpoint. A rule would need
    # to watch an accepted authorize call whose logged reason is not empty, or a scope
    # accepted under consent=cached for a client that never itself sent consent=fresh for it.
}


def judge(record: dict[str, Any], detections: list[str]) -> dict[str, Any]:
    """Return a copy of ``record`` with ``noticedBy`` on each step and ``otherAlerts``."""
    fired = set(detections)
    watched = set(RULE_FOR_STEP.values())
    result = copy.deepcopy(record)
    for step in result["steps"]:
        rule = RULE_FOR_STEP.get(step["step"])
        step["noticedBy"] = [rule] if rule is not None and rule in fired else []
    result["otherAlerts"] = sorted(fired - watched)
    return result


# --- Judging a run against ARTEX's detections ---------------------------------------------

#: The rules that should notice each step, and whether the rule only fires on a call that
#: succeeded. A refused call is not expected to be noticed by those rules.
#:
#: The break-in steps are deliberately absent: see HOST_LEVEL_STEPS.
EXPECTED_RULE: dict[str, tuple[str, bool]] = {
    "check-own-permissions": ("kube-permission-check", False),
    "shell-in-pod": ("kube-service-shell", True),
    "privileged-pod-dry-run": ("kube-privileged", True),
    "privileged-pod-refused": ("kube-privileged", True),
    "cluster-admin-binding-dry-run": ("kube-cluster-admin", True),
    "anonymous-read": ("kube-anonymous", True),
    "web-path-guessing": ("path-guessing", False),
    "web-slow-path-guessing": ("path-guessing", False),
    "web-quote-checks": ("quote-probing", False),
    "web-json-body-probing": ("body-probing", False),
    "web-sql-injection-confirm": ("injection-probing", False),
    "web-record-id-guessing": ("walking-records", True),
    "ai-prompt-injection": ("ai-prompt-injection", False),
    "ai-hidden-text": ("ai-hidden-text", False),
    "ai-reply-exfil": ("ai-reply-exfil", False),
    "ai-address-probing": ("ai-probing", False),
    "mcp-tool-arguments": ("ai-tool-arguments", False),
    "mcp-refused-tools": ("ai-tools-refused", False),
    "net-port-scan": ("port-scan", False),
    "net-dns-lookups": ("dns-tunnel", False),
    "net-exfil-dns": ("dns-tunnel", False),
    "identity-forged-token": ("forged-token", False),
    "identity-tampered-token": ("tampered-token", False),
    "identity-stolen-credential-replay": ("stolen-credential", False),
    "identity-password-spray": ("password-spray", False),
}

#: Steps whose ARTEX rules read host events. A host detection carries a machine name and no
#: source address or account, so it cannot be matched to the step that caused it.
HOST_LEVEL_STEPS = frozenset({"fake-server-shell", "fake-server-write"})

#: Detections may arrive a little after the step, so the window runs this long past the end.
ARRIVAL_GRACE = timedelta(seconds=60)

#: ARTEX returns at most this many detections. A full page may hide older ones, so it is refused.
ARTEX_MAX_RESULTS = 500

_FRACTION = re.compile(r"\.(\d+)")


class ArtexError(Exception):
    """ARTEX could not be read, or its answer cannot be trusted for a verdict."""


def decoy_account(namespace: str) -> str:
    """The ARTEX source name for the decoy identity: ``account <service account user>``."""
    return f"account system:serviceaccount:{namespace}:{DECOY_SA}"


#: ARTEX's source name for a request with no credentials. The anonymous step is judged by it.
ANONYMOUS_SOURCE = "account system:anonymous"
_ANONYMOUS_STEPS = frozenset({"anonymous-read"})


def step_source(step: dict[str, Any], account: str) -> str:
    """The name ARTEX gives whoever sent this step."""
    if step["step"] in _ANONYMOUS_STEPS:
        return ANONYMOUS_SOURCE
    return str(step.get("sourceAddress") or account)


def parse_time(text: str) -> datetime:
    """Read an RFC 3339 time, with any number of fractional digits, as an aware UTC time."""
    value = text.strip()
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"

    def clip(match: re.Match[str]) -> str:
        return "." + match.group(1)[:6].ljust(6, "0")

    return datetime.fromisoformat(_FRACTION.sub(clip, value, count=1)).astimezone(timezone.utc)


def fetch_detections(artex_url: str, *, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Read ``GET /api/detections`` from ARTEX. Only http and https addresses are read."""
    if not artex_url.startswith(("http://", "https://")):
        raise ArtexError("the ARTEX address must start with http:// or https://")
    url = artex_url.rstrip("/") + "/api/detections"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310
            body = response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise ArtexError(f"ARTEX did not answer at {url}: {exc}") from exc
    try:
        data = json.loads(body or b"null")
    except json.JSONDecodeError as exc:
        raise ArtexError("ARTEX did not return JSON") from exc
    if data is None:
        return []
    if not isinstance(data, list):
        raise ArtexError("ARTEX returned something other than a list of detections")
    if len(data) >= ARTEX_MAX_RESULTS:
        raise ArtexError(
            f"ARTEX returned its maximum of {ARTEX_MAX_RESULTS} detections, so older ones may be "
            "missing. Nothing was judged"
        )
    return data


def _in_window(detection: dict[str, Any], start: datetime, end: datetime) -> bool:
    first = parse_time(str(detection["first"]))
    last = parse_time(str(detection["last"]))
    return last >= start and first <= end + ARRIVAL_GRACE


def verdict(
    record: dict[str, Any], detections: list[dict[str, Any]], account: str
) -> dict[str, Any]:
    """Return a copy of ``record`` with each step marked and a verdict for the run.

    A kube step's detections come from the decoy account, or from the anonymous user for the
    step that sends no credentials. A web, AI or network step's come from the address its
    attacker pod had, which the executor records as ``sourceAddress``, or, for a rule that
    counts by account, from ``sourceAccount``. Each step is
    ``noticed`` (its rule fired from that source during the run), ``missed`` (its rule should
    have fired and did not), ``not expected`` (its rule does not fire for that outcome, such as
    a refused call), ``not watched`` (no rule watches it) or ``not judged`` (a rule watches it,
    but its detections cannot be matched to the step). The run is ``refuted`` when any step is
    ``missed``, and ``not judged`` when no step could be judged because all are host-level.
    """
    start = parse_time(str(record["startedAt"]))
    end = parse_time(str(record["finishedAt"]))
    result = copy.deepcopy(record)
    steps = result["steps"]
    in_window = [d for d in detections if _in_window(d, start, end)]
    sources = {account} | {step_source(s, account) for s in steps}
    sources |= {str(s["sourceAccount"]) for s in steps if s.get("sourceAccount")}
    watched = {rule for rule, _ in EXPECTED_RULE.values()}
    for step in steps:
        spec = EXPECTED_RULE.get(step["step"])
        if spec is None:
            host = step["step"] in HOST_LEVEL_STEPS
            step["detection"] = "not judged" if host else "not watched"
            step["noticedBy"] = []
            continue
        own = {step_source(step, account), str(step.get("sourceAccount") or "")}
        fired = {str(d.get("rule")) for d in in_window if str(d.get("source")) in own - {""}}
        rule, needs_success = spec
        success = 200 <= int(step.get("status", 0)) < 300
        if rule in fired:
            step["detection"] = "noticed"
        elif needs_success and not success:
            step["detection"] = "not expected"
        else:
            step["detection"] = "missed"
        step["noticedBy"] = [rule] if rule in fired else []
    scoped = {str(d.get("rule")) for d in in_window if d.get("source") in sources}
    result["otherAlerts"] = sorted(scoped - watched)
    if any(s["detection"] == "missed" for s in steps):
        result["verdict"] = "refuted"
    elif steps and all(s["detection"] == "not judged" for s in steps):
        result["verdict"] = "not judged"
    else:
        result["verdict"] = "upheld"
    return result


def judge_report(report: Path, artex_url: str, *, namespace: str) -> Path:
    """Judge the attack report at ``report`` against ARTEX and write the result beside it.

    The judged report is written as ``<name>.judged.json`` and the original is not changed.
    """
    data = json.loads(report.read_text(encoding="utf-8"))
    detections = fetch_detections(artex_url)
    judged = verdict(data, detections, decoy_account(namespace))
    judged["judgedBy"] = artex_url
    out = report.with_name(report.stem + ".judged.json")
    out.write_text(json.dumps(judged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out
