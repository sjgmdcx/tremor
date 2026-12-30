"""Tetragon is the process sensor the break-in steps need. Tremor only writes what a
person applies themselves, with their own credentials, on a disposable test cluster;
it never installs or manages the sensor itself.
"""

from __future__ import annotations

import yaml

from tremor.attack_sensor import (
    TETRAGON_VERSION,
    WARNING,
    helm_install_command,
    sensor_bundle,
    tracing_policies,
)


def test_the_warning_names_the_real_risk() -> None:
    assert "privileged" in WARNING
    assert "node" in WARNING or "every node" in WARNING
    assert "test cluster" in WARNING


def test_the_helm_command_is_pinned_to_the_version_artex_tested() -> None:
    command = helm_install_command()
    assert f"--version {TETRAGON_VERSION}" in command
    assert "helm install" in command


def test_the_policies_are_namespaced_to_the_decoy_range_only() -> None:
    policies = tracing_policies("range")
    assert len(policies) == 2
    for policy in policies:
        assert policy["kind"] == "TracingPolicyNamespaced"
        assert policy["metadata"]["namespace"] == "range"
    names = {p["metadata"]["name"] for p in policies}
    assert len(names) == 2


def test_the_file_policy_watches_the_same_web_root_prefixes_artex_does() -> None:
    _connect, files = tracing_policies("range")
    (kprobe,) = files["spec"]["kprobes"]
    (selector,) = kprobe["selectors"]
    (path_match,) = [m for m in selector["matchArgs"] if m["index"] == 0]
    assert set(path_match["values"]) == {
        "/var/www/",
        "/srv/www/",
        "/usr/share/nginx/html/",
    }


def test_the_bundle_is_valid_yaml_once_the_comments_are_stripped() -> None:
    bundle = sensor_bundle("range")
    assert WARNING in bundle
    assert helm_install_command() in bundle
    body = "\n".join(line for line in bundle.splitlines() if not line.startswith("#"))
    docs = [d for d in yaml.safe_load_all(body) if d]
    assert len(docs) == 2
    assert {d["metadata"]["name"] for d in docs} == {
        "tremor-break-in-connect",
        "tremor-break-in-files",
    }


def test_the_bundle_never_calls_the_kubernetes_api() -> None:
    # A plain string a person reviews and applies themselves: nothing here is sent anywhere.
    import inspect

    import tremor.attack_sensor as module

    source = inspect.getsource(module)
    assert "kubernetes" not in source
    assert "ApiClient" not in source
