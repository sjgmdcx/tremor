"""Feature 70: firewall bypass and request handling steps, sent from an attacker pod."""

from __future__ import annotations

from urllib.parse import unquote

import pytest

from tremor.attack_executor import STEP_CATALOGUE
from tremor.attack_judge import RULE_FOR_STEP
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import WEB_STEPS, request_set

BYPASS = "web-firewall-bypass"
HANDLING = "web-request-handling"
MARKER = "tremor-probe=feature-70"
HARMLESS_METHODS = {"GET", "HEAD", "OPTIONS", "POST"}


def _header(request: object, name: str) -> str | None:
    headers: dict[str, str] = request.headers or {}  # type: ignore[attr-defined]
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def test_the_two_new_steps_are_named_in_the_schema_catalogue_and_web_steps() -> None:
    for step in (BYPASS, HANDLING):
        assert step in WEB_STEPS
        assert step in ATTACK_STEPS
        assert step in STEP_CATALOGUE


def test_every_bypass_request_carries_the_harmless_marker() -> None:
    for request in request_set(BYPASS):
        assert MARKER in request.path or _header(request, "X-Tremor-Probe") == "feature-70"


def test_bypass_variants_rewrite_the_same_request_in_several_ways() -> None:
    requests = request_set(BYPASS)
    assert len(requests) >= 12
    shapes = {(r.method, r.path, tuple(sorted((r.headers or {}).items()))) for r in requests}
    assert len(shapes) == len(requests)


def test_bypass_covers_each_known_rewrite_family() -> None:
    requests = request_set(BYPASS)
    headers = {key.lower() for r in requests for key in (r.headers or {})}
    paths = [unquote(r.path) for r in requests]
    assert {"x-original-url", "x-rewrite-url", "x-http-method-override"} <= headers
    assert any("/./" in p or "/../" in p for p in paths)  # dot segments
    assert any("%00" in r.path or "\x00" in r.path for r in requests)  # null byte
    assert any("%252" in r.path for r in requests)  # double encoding
    assert any(r.path.split("?")[0] != r.path.split("?")[0].lower() for r in requests)  # case


def test_bypass_uses_only_harmless_verbs_and_no_request_writes_data() -> None:
    for request in request_set(BYPASS):
        assert request.method in HARMLESS_METHODS
        assert request.body is None or len(request.body) < 64


def test_handling_has_race_copies_and_smuggling_header_pairs() -> None:
    requests = request_set(HANDLING)
    races = [r for r in requests if r.copies >= 8]
    assert races, "expected at least one concurrent burst"
    assert all(r.method == "GET" for r in races)
    smuggling = [
        r
        for r in requests
        if _header(r, "Content-Length") is not None and _header(r, "Transfer-Encoding") is not None
    ]
    assert len(smuggling) >= 2
    assert all(MARKER in r.path or r.body is None or "tremor" in r.body for r in smuggling)


def test_handling_requests_stay_on_the_decoy_site() -> None:
    for step in (BYPASS, HANDLING):
        for request in request_set(step):
            assert request.path.startswith("/")
            assert "://" not in request.path


def test_no_rule_watches_the_new_steps_so_they_are_reported_as_not_watched() -> None:
    assert BYPASS not in RULE_FOR_STEP
    assert HANDLING not in RULE_FOR_STEP


@pytest.mark.parametrize("step", [BYPASS, HANDLING])
def test_new_steps_expand_to_one_attacker_pod_command_with_the_full_set(step: str) -> None:
    from tremor.web_probes import web_probe_pod

    pod = web_probe_pod(
        "range",
        name="attack-web",
        image="example.invalid/tremor-runner:test",
        api_group="tremor.example.github.io",
        step=step,
        target_ip="10.0.0.9",
        port=8080,
    )
    command = pod["spec"]["containers"][0]["command"]
    assert command[2].startswith("import ")
    assert "10.0.0.9" in command
