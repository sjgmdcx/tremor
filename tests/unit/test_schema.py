from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import (
    Experiment,
    ExperimentLoadError,
    HttpProbe,
    PodDeleteFault,
    PrometheusProbe,
    load_experiment,
    parse_experiment,
)


def _mutate(valid_yaml: str, **changes: object) -> str:
    data = yaml.safe_load(valid_yaml)
    for dotted, value in changes.items():
        keys = dotted.split("__")
        target = data
        for key in keys[:-1]:
            target = target[key]
        if value is None:
            target.pop(keys[-1], None)
        else:
            target[keys[-1]] = value
    return str(yaml.safe_dump(data))


def test_valid_experiment_loads_from_file(experiment_file: Path) -> None:
    exp = load_experiment(experiment_file)

    assert isinstance(exp, Experiment)
    assert exp.metadata.name == "demo-survives-pod-loss"
    assert exp.hypothesis.startswith("Deleting one demo pod")
    assert isinstance(exp.fault, PodDeleteFault)
    assert exp.fault.grace_period_seconds == 0
    assert exp.blast_radius.namespace == "tremor-demo"
    assert exp.blast_radius.label_selector == "app=demo"
    assert exp.blast_radius.max_pods == 1
    assert exp.duration_seconds == 30
    http, prom = exp.steady_state.probes
    assert isinstance(http, HttpProbe)
    assert http.expect_status == 200
    assert isinstance(prom, PrometheusProbe)
    assert prom.threshold == 0.05
    assert exp.abort_conditions[0].probe == "demo-responds"
    assert exp.abort_conditions[0].consecutive_failures == 2


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [("45s", 45), ("2m", 120), ("1m30s", 90), (90, 90), ("1h", 3600)],
)
def test_duration_formats(valid_yaml: str, raw: object, seconds: int) -> None:
    exp = parse_experiment(_mutate(valid_yaml, duration=raw))
    assert exp.duration_seconds == seconds


@pytest.mark.parametrize("raw", ["0s", "-5s", "ten minutes", "2h", 0])
def test_bad_or_excessive_duration_rejected(valid_yaml: str, raw: object) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_mutate(valid_yaml, duration=raw))


def test_missing_hypothesis_rejected(valid_yaml: str) -> None:
    with pytest.raises(ValidationError, match="hypothesis"):
        parse_experiment(_mutate(valid_yaml, hypothesis=None))


def test_blank_hypothesis_rejected(valid_yaml: str) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_mutate(valid_yaml, hypothesis="   "))


def test_unknown_fault_type_rejected(valid_yaml: str) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_mutate(valid_yaml, fault={"type": "node-drain"}))


def test_unknown_field_rejected(valid_yaml: str) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_mutate(valid_yaml, blastRadius__maxPodz=3))


@pytest.mark.parametrize("namespace", ["kube-system", "kube-public", "kube-node-lease"])
def test_system_namespaces_refused(valid_yaml: str, namespace: str) -> None:
    with pytest.raises(ValidationError, match="namespace"):
        parse_experiment(_mutate(valid_yaml, blastRadius__namespace=namespace))


@pytest.mark.parametrize("selector", ["", "   "])
def test_empty_label_selector_refused(valid_yaml: str, selector: str) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_mutate(valid_yaml, blastRadius__labelSelector=selector))


@pytest.mark.parametrize("max_pods", [0, -1, 11])
def test_max_pods_bounded(valid_yaml: str, max_pods: int) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_mutate(valid_yaml, blastRadius__maxPods=max_pods))


def test_abort_condition_must_reference_known_probe(valid_yaml: str) -> None:
    with pytest.raises(ValidationError, match="no-such-probe"):
        parse_experiment(_mutate(valid_yaml, abortConditions=[{"probe": "no-such-probe"}]))


def test_probe_names_unique(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["probes"][1]["name"] = "demo-responds"
    with pytest.raises(ValidationError, match="unique"):
        parse_experiment(yaml.safe_dump(data))


def test_wrong_api_version_rejected(valid_yaml: str) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_mutate(valid_yaml, apiVersion="tremor/v9"))


def test_invalid_yaml_raises_load_error() -> None:
    with pytest.raises(ExperimentLoadError):
        parse_experiment("hypothesis: [unclosed")


def test_non_mapping_yaml_raises_load_error() -> None:
    with pytest.raises(ExperimentLoadError):
        parse_experiment("- just\n- a list\n")


def test_missing_file_raises_load_error(tmp_path: Path) -> None:
    with pytest.raises(ExperimentLoadError):
        load_experiment(tmp_path / "absent.yaml")


def test_shipped_examples_are_valid() -> None:
    examples = sorted(Path(__file__).parents[2].joinpath("examples").rglob("*.tremor.yaml"))
    assert examples, "expected at least one example experiment"
    for path in examples:
        load_experiment(path)


def test_probe_interval_and_restore_defaults(valid_yaml: str) -> None:
    exp = parse_experiment(valid_yaml)
    assert exp.steady_state.interval_seconds == 5
    assert exp.restore.timeout_seconds == 120


def test_probe_interval_and_restore_configurable(valid_yaml: str) -> None:
    exp = parse_experiment(
        _mutate(valid_yaml, steadyState__intervalSeconds=1, restore={"timeoutSeconds": 30})
    )
    assert exp.steady_state.interval_seconds == 1
    assert exp.restore.timeout_seconds == 30


@pytest.mark.parametrize("interval", [0, 301])
def test_probe_interval_bounded(valid_yaml: str, interval: int) -> None:
    with pytest.raises(ValidationError):
        parse_experiment(_mutate(valid_yaml, steadyState__intervalSeconds=interval))


# --- probe host allow-list ----------------------------------------------------


def test_probe_host_must_be_listed(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    del data["steadyState"]["allowedHosts"]
    with pytest.raises(ValidationError, match=r"127\.0\.0\.1"):
        parse_experiment(yaml.safe_dump(data))


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/",
        "http://[fd00:ec2::254]/",
        "http://localhost:8080/",
        "http://10.0.0.5/",
    ],
)
def test_unlisted_sensitive_hosts_refused(valid_yaml: str, url: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["probes"][0]["url"] = url
    with pytest.raises(ValidationError, match="allowedHosts"):
        parse_experiment(yaml.safe_dump(data))


def test_sensitive_host_allowed_only_when_listed_explicitly(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["probes"][0]["url"] = "http://169.254.169.254/"
    data["steadyState"]["allowedHosts"].append("169.254.169.254")
    exp = parse_experiment(yaml.safe_dump(data))
    assert "169.254.169.254" in exp.steady_state.allowed_hosts


def test_host_match_is_case_insensitive_and_ignores_port(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["probes"][0]["url"] = "http://Demo.Example:9000/x"
    data["steadyState"]["allowedHosts"].append("demo.example")
    parse_experiment(yaml.safe_dump(data))


@pytest.mark.parametrize(
    "url",
    ["ftp://127.0.0.1/", "file:///etc/passwd", "http:///nohost", "http://user:pw@127.0.0.1/"],
)
def test_probe_url_must_be_plain_http_with_a_host(valid_yaml: str, url: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["probes"][0]["url"] = url
    with pytest.raises(ValidationError):
        parse_experiment(yaml.safe_dump(data))


@pytest.mark.parametrize("host", ["*", "*.example.com", "127.0.0.1:8080", "http://127.0.0.1", ""])
def test_allowed_hosts_entries_are_bare_hostnames(valid_yaml: str, host: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["allowedHosts"].append(host)
    with pytest.raises(ValidationError):
        parse_experiment(yaml.safe_dump(data))


# --- toleratedFailures ----------------------------------------------------------


def test_tolerated_failures_defaults_to_zero(valid_yaml: str) -> None:
    exp = parse_experiment(valid_yaml)
    assert [p.tolerated_failures for p in exp.steady_state.probes] == [0, 0]


def test_tolerated_failures_configurable(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["probes"][0]["toleratedFailures"] = 3
    exp = parse_experiment(yaml.safe_dump(data))
    assert exp.steady_state.probes[0].tolerated_failures == 3


@pytest.mark.parametrize("value", [-1, 1.5, 1001, "two"])
def test_tolerated_failures_bounded(valid_yaml: str, value: object) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["probes"][0]["toleratedFailures"] = value
    with pytest.raises(ValidationError):
        parse_experiment(yaml.safe_dump(data))
