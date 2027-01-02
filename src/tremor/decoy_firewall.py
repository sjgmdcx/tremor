"""Feature 70: a LeWAF reverse proxy in front of the decoy web target.

``web-firewall-bypass`` and ``web-request-handling`` are the two steps that need something
actually sitting in front of the decoy site, so the rewrites they send are judged against a
real web firewall's parsing rather than against the stand-in site directly. The firewall used
is LeWAF (https://github.com/abilian/lewaf), run as its own reverse-proxy container
(``python -m lewaf.proxy.cli``) with the decoy web target as its upstream.

The firewall pod is created for one run of a feature 70 step and deleted afterward, the same
way the attacker pod is. Nothing about it is hard coded to Tremor's fork: its image comes from
the ``TREMOR_DECOY_FIREWALL_IMAGE`` environment variable, checked in :mod:`tremor.cli` the same
way the decoy web image is.

The firewall's rules are a short, illustrative SecLang rule set, adapted from LeWAF's own
reverse-proxy example (``examples/reverse-proxy/waf.conf`` in the LeWAF repository, also
Apache-2.0): SQL injection, cross-site scripting, path traversal and command injection. It is
not the OWASP Core Rule Set; feature 70 is testing how the firewall parses a rewritten request,
not how complete its rule coverage is.
"""

from __future__ import annotations

from typing import Any

from tremor.decoy_web import WEB_PORT, WEB_TARGET_NAME, attacker_labels, target_labels

#: The firewall pod's name and label value.
FIREWALL_TARGET_NAME = "decoy-firewall"
#: The port the firewall proxy listens on.
FIREWALL_PORT = 8090
#: The ConfigMap holding the firewall's rule file.
FIREWALL_RULES_CONFIGMAP = "tremor-decoy-firewall-rules"
_RULES_FILE = "waf.conf"
_RULES_MOUNT = "/config"

#: Adapted from LeWAF's own ``examples/reverse-proxy/waf.conf``. A short, illustrative rule
#: set: feature 70 is testing how a firewall parses a rewritten request, not how complete its
#: coverage is, so this is not the OWASP Core Rule Set LeWAF can also run.
FIREWALL_RULES = """\
# LeWAF rules for the Tremor decoy range (feature 70). Adapted from LeWAF's own
# examples/reverse-proxy/waf.conf.
SecRule ARGS "@rx (\\bunion\\b.*\\bselect\\b|\\bselect\\b.*\\bunion\\b)" \
"id:1001,phase:2,deny,log,msg:'SQL Injection Attack Detected',severity:CRITICAL"
SecRule ARGS "@rx (\\bor\\b\\s+\\d+\\s*=\\s*\\d+|\\band\\b\\s+\\d+\\s*=\\s*\\d+)" \
"id:1002,phase:2,deny,log,msg:'SQL Injection - Boolean Based',severity:HIGH"
SecRule ARGS "@rx <script[^>]*>" \
"id:1003,phase:2,deny,log,msg:'XSS Attack - Script Tag',severity:HIGH"
SecRule REQUEST_URI "@rx (\\.\\./|\\.\\.%2f)" \
"id:1005,phase:2,deny,log,msg:'Path Traversal Attack',severity:HIGH"
SecRule ARGS "@rx (\\b(cat|ls|pwd|whoami|id|uname)\\b|[;&|`])" \
"id:1006,phase:2,deny,log,msg:'Command Injection Attempt',severity:CRITICAL"
"""


def firewall_configmap(namespace: str) -> dict[str, Any]:
    """The firewall's rule file, mounted read-only into the proxy pod."""
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": FIREWALL_RULES_CONFIGMAP, "namespace": namespace},
        "data": {_RULES_FILE: FIREWALL_RULES},
    }


def firewall_pod(
    namespace: str,
    *,
    image: str,
    upstream_ip: str,
    upstream_port: int = WEB_PORT,
    name: str = FIREWALL_TARGET_NAME,
    port: int = FIREWALL_PORT,
) -> dict[str, Any]:
    """The firewall pod. Proxies to ``upstream_ip`` (the decoy web target's address), applies
    the rules in :data:`FIREWALL_RULES`, and otherwise has no token and no privileges."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace, "labels": target_labels(name)},
        "spec": {
            "automountServiceAccountToken": False,
            "hostNetwork": False,
            "hostPID": False,
            "hostIPC": False,
            "restartPolicy": "Always",
            "volumes": [
                {"name": "rules", "configMap": {"name": FIREWALL_RULES_CONFIGMAP}},
                {"name": "scratch", "emptyDir": {}},
            ],
            "containers": [
                {
                    "name": "firewall",
                    "image": image,
                    "command": [
                        "python3",
                        "-m",
                        "lewaf.proxy.cli",
                        "--upstream",
                        f"http://{upstream_ip}:{upstream_port}",
                        "--host",
                        "0.0.0.0",  # noqa: S104 - the pod's own network namespace only
                        "--port",
                        str(port),
                        "--rules-file",
                        f"{_RULES_MOUNT}/{_RULES_FILE}",
                        "--log-level",
                        "WARNING",
                    ],
                    "ports": [{"containerPort": port, "protocol": "TCP"}],
                    "volumeMounts": [
                        {"name": "rules", "mountPath": _RULES_MOUNT, "readOnly": True},
                        {"name": "scratch", "mountPath": "/tmp"},  # noqa: S108
                    ],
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


def firewall_ingress_policy(
    namespace: str,
    *,
    api_group: str,
    name: str = FIREWALL_TARGET_NAME,
    port: int = FIREWALL_PORT,
) -> dict[str, Any]:
    """Only attacker pods may reach the firewall, and only on its port."""
    return {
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


def firewall_egress_policy(
    namespace: str,
    *,
    name: str = FIREWALL_TARGET_NAME,
    upstream_name: str = WEB_TARGET_NAME,
    upstream_port: int = WEB_PORT,
) -> dict[str, Any]:
    """The firewall pod may send to the decoy web target and nothing else."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": f"tremor-{name}-egress", "namespace": namespace},
        "spec": {
            "podSelector": {"matchLabels": target_labels(name)},
            "policyTypes": ["Egress"],
            "egress": [
                {
                    "to": [{"podSelector": {"matchLabels": target_labels(upstream_name)}}],
                    "ports": [{"protocol": "TCP", "port": upstream_port}],
                }
            ],
        },
    }


def attacker_egress_policy(
    namespace: str,
    *,
    api_group: str,
    name: str = FIREWALL_TARGET_NAME,
    port: int = FIREWALL_PORT,
) -> dict[str, Any]:
    """Attacker pods may send to the firewall, in addition to whatever else their own
    policies already allow (the decoy web target's egress policy does not cover this, since
    it only names the web target). Without this, the attacker's own traffic to the firewall
    is dropped by the namespace's deny-all default and the request hangs until it times out."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": f"tremor-{name}-attacker-egress", "namespace": namespace},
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


def firewall_objects(
    namespace: str,
    *,
    api_group: str,
    image: str,
    upstream_ip: str,
    upstream_port: int = WEB_PORT,
    name: str = FIREWALL_TARGET_NAME,
    port: int = FIREWALL_PORT,
) -> list[dict[str, Any]]:
    """Every object the firewall needs, in the order they must be applied: the rules, the
    pod, then the policies that admit only attacker pods in, only the decoy site out, and
    let the attacker pods reach the firewall in the first place."""
    return [
        firewall_configmap(namespace),
        firewall_pod(
            namespace,
            image=image,
            upstream_ip=upstream_ip,
            upstream_port=upstream_port,
            name=name,
            port=port,
        ),
        firewall_ingress_policy(namespace, api_group=api_group, name=name, port=port),
        firewall_egress_policy(
            namespace, name=name, upstream_name=WEB_TARGET_NAME, upstream_port=upstream_port
        ),
        attacker_egress_policy(namespace, api_group=api_group, name=name, port=port),
    ]
