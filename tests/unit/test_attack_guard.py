"""Checks that must pass before an attack-step experiment may run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tremor.attack_guard import (
    GuardError,
    Probe,
    check_decoy_namespace,
    check_isolation,
    parse_probe_output,
)

GROUP = "tremor.example.github.io"
DECOY = [
    Probe("internet", "1.1.1.1", 443, "unreachable"),
    Probe("machine", "10.0.2.2", 22, "unreachable"),
]
CONTROL = [
    Probe("internet", "1.1.1.1", 443, "reachable"),
    Probe("machine", "10.0.2.2", 22, "reachable"),
]


def test_isolation_passes_when_decoy_is_cut_off_and_control_reaches_every_target() -> None:
    result = check_isolation(DECOY, CONTROL)
    assert result.ok
    assert result.reached == []


def test_isolation_fails_when_any_target_is_reachable_from_the_decoy() -> None:
    decoy = [Probe("internet", "1.1.1.1", 443, "reachable")]
    control = [Probe("internet", "1.1.1.1", 443, "reachable")]
    result = check_isolation(decoy, control)
    assert not result.ok
    assert result.reached == ["internet"]


def test_isolation_refuses_with_no_probes() -> None:
    # No evidence of isolation is not isolation.
    assert not check_isolation([], []).ok


def test_unresolvable_target_fails_the_check_and_is_not_counted_as_isolated() -> None:
    decoy = [Probe("typo", "no-such-host.invalid", 443, "unresolved")]
    control = [Probe("typo", "no-such-host.invalid", 443, "unresolved")]
    result = check_isolation(decoy, control)
    assert not result.ok
    assert result.unresolved == ["typo"]


def test_unresolved_control_fails_the_check() -> None:
    result = check_isolation(
        [Probe("internet", "1.1.1.1", 443, "unreachable")],
        [Probe("internet", "1.1.1.1", 443, "unresolved")],
    )
    assert not result.ok
    assert result.unresolved == ["internet"]


def test_a_target_the_control_cannot_reach_fails_the_check() -> None:
    # The target might be dead, so the decoy's silence proves nothing.
    result = check_isolation(
        [Probe("machine", "10.0.2.2", 22, "unreachable")],
        [Probe("machine", "10.0.2.2", 22, "unreachable")],
    )
    assert not result.ok
    assert result.unproven == ["machine"]


def test_a_missing_control_result_fails_the_check() -> None:
    result = check_isolation(DECOY, [])
    assert not result.ok
    assert sorted(result.unproven) == ["internet", "machine"]


def test_parse_probe_output_reads_one_line_per_target() -> None:
    text = "\n".join(
        [
            json.dumps({"name": "internet", "status": "unreachable"}),
            json.dumps({"name": "machine", "status": "reachable"}),
        ]
    )
    probes = parse_probe_output(text, [("internet", "1.1.1.1", 443), ("machine", "10.0.2.2", 22)])
    assert probes == [
        Probe("internet", "1.1.1.1", 443, "unreachable"),
        Probe("machine", "10.0.2.2", 22, "reachable"),
    ]


def test_parse_probe_output_refuses_a_target_with_no_result() -> None:
    text = json.dumps({"name": "internet", "status": "unreachable"})
    with pytest.raises(GuardError, match="no result for machine"):
        parse_probe_output(text, [("internet", "1.1.1.1", 443), ("machine", "10.0.2.2", 22)])


def test_parse_probe_output_refuses_an_unknown_status() -> None:
    text = json.dumps({"name": "internet", "status": "probably-fine"})
    with pytest.raises(GuardError, match="unknown status"):
        parse_probe_output(text, [("internet", "1.1.1.1", 443)])


def test_decoy_namespace_passes_when_labelled_for_decoys() -> None:
    labels = {f"{GROUP}/attack-range": "decoys"}
    check_decoy_namespace("range", labels, api_group=GROUP)


@pytest.mark.parametrize("name", ["kube-system", "kube-public", "default", "kube-node-lease"])
def test_decoy_namespace_refuses_protected_names_even_when_labelled(name: str) -> None:
    labels = {f"{GROUP}/attack-range": "decoys"}
    with pytest.raises(GuardError, match="protected"):
        check_decoy_namespace(name, labels, api_group=GROUP)


def test_decoy_namespace_refuses_without_the_label() -> None:
    with pytest.raises(GuardError, match="attack-range"):
        check_decoy_namespace("range", {}, api_group=GROUP)


def test_decoy_namespace_refuses_a_wrong_label_value() -> None:
    labels = {f"{GROUP}/attack-range": "production"}
    with pytest.raises(GuardError, match="attack-range"):
        check_decoy_namespace("range", labels, api_group=GROUP)


def test_network_log_records_each_probe_attempt(tmp_path: Path) -> None:
    from tremor.attack_setup import NetworkLog

    log = NetworkLog(tmp_path / "network.jsonl")
    log.record(source="probe:decoy", destination="1.1.1.1", port=443, result="unreachable")
    log.record(source="probe:control", destination="1.1.1.1", port=443, result="reachable")
    lines = (tmp_path / "network.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["source"] for x in lines] == ["probe:decoy", "probe:control"]
