"""Writes, but never applies, the manifests for a Tetragon sensor.

Tetragon is the process sensor ARTEXXETRA reads for the break-in steps
(fake-server-shell, fake-server-write): a privileged, node-wide eBPF agent, run as its
own DaemonSet. Giving the Tremor runner rights to install or manage it would hand it far
more power than any experiment needs, so Tremor never calls the Kubernetes API here. This
module only writes text, for a person to review and apply with their own cluster-admin
credentials, on a disposable test cluster that ARTEXXETRA also watches -- never where real
workloads run.

The two TracingPolicyNamespaced objects below are ordinary namespaced CRD text, so Tremor
can write them correctly without running with any extra rights of its own. Scoping them to
the decoy namespace, rather than a plain cluster-wide TracingPolicy, keeps what the sensor
watches to that one namespace; the agent's own privilege, needed to read the kernel at all,
is not something a namespace boundary can narrow.
"""

from __future__ import annotations

from typing import Any

#: The version ARTEXXETRA's own README says it was tested against.
TETRAGON_VERSION = "1.8.0"
TETRAGON_HELM_REPO = "https://helm.cilium.io"

#: The same web-root prefixes ARTEXXETRA's own files.yaml policy watches for a written,
#: runnable file. Kept in step with that policy; it is not Tremor's to change.
WEB_ROOT_PREFIXES = ("/var/www/", "/srv/www/", "/usr/share/nginx/html/")

WARNING = (
    "Tetragon runs as a privileged DaemonSet with host PID access on every node. Apply this "
    "only on a disposable test cluster that ARTEXXETRA also watches, never where real "
    "workloads run."
)


def helm_install_command(*, namespace: str = "tetragon") -> str:
    """The command a person runs themselves to install Tetragon. Tremor never runs it."""
    return (
        f"helm repo add cilium {TETRAGON_HELM_REPO} && helm repo update && "
        f"helm install tetragon cilium/tetragon --namespace {namespace} --create-namespace "
        f"--version {TETRAGON_VERSION}"
    )


def tracing_policies(namespace: str) -> list[dict[str, Any]]:
    """The two namespaced tracing policies the break-in steps need, scoped to ``namespace``.

    One watches outbound TCP connections, the other watches writes to the web-root paths a
    host rule already keys on. Each is a :data:`TracingPolicyNamespaced`, which Tetragon
    only applies to processes of pods in that one namespace.
    """
    connect = {
        "apiVersion": "cilium.io/v1alpha1",
        "kind": "TracingPolicyNamespaced",
        "metadata": {"name": "tremor-break-in-connect", "namespace": namespace},
        "spec": {
            "kprobes": [
                {"call": "tcp_connect", "syscall": False, "args": [{"index": 0, "type": "sock"}]}
            ]
        },
    }
    files = {
        "apiVersion": "cilium.io/v1alpha1",
        "kind": "TracingPolicyNamespaced",
        "metadata": {"name": "tremor-break-in-files", "namespace": namespace},
        "spec": {
            "kprobes": [
                {
                    "call": "security_file_permission",
                    "syscall": False,
                    "args": [
                        {"index": 0, "type": "file"},
                        {"index": 1, "type": "int"},
                    ],
                    "selectors": [
                        {
                            "matchArgs": [
                                {
                                    "index": 0,
                                    "operator": "Prefix",
                                    "values": list(WEB_ROOT_PREFIXES),
                                },
                                {"index": 1, "operator": "Equal", "values": ["2"]},
                            ]
                        }
                    ],
                }
            ]
        },
    }
    return [connect, files]


def sensor_bundle(namespace: str) -> str:
    """Everything a person reviews and applies themselves: the warning, the Helm command the
    two policies, as commented YAML. Nothing here is sent anywhere by Tremor."""
    import yaml

    docs = "\n---\n".join(
        yaml.safe_dump(policy, sort_keys=False) for policy in tracing_policies(namespace)
    )
    return (
        f"# {WARNING}\n"
        "#\n"
        "# 1. Install Tetragon's own chart yourself; Tremor never runs this:\n"
        f"#    {helm_install_command()}\n"
        "#\n"
        f"# 2. Apply the two policies below, scoped to {namespace} only, with your own\n"
        "#    cluster-admin credentials:\n"
        f"{docs}"
    )
