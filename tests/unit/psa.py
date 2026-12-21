"""A static check of the Pod Security Standards "restricted" profile.

Covers the rules in https://kubernetes.io/docs/concepts/security/pod-security-standards/
for the restricted level (baseline included). The kind tests apply the real
admission check; this one runs everywhere.
"""

from __future__ import annotations

from typing import Any

ALLOWED_VOLUMES = {
    "configMap",
    "csi",
    "downwardAPI",
    "emptyDir",
    "ephemeral",
    "persistentVolumeClaim",
    "projected",
    "secret",
}


def _seccomp_ok(*contexts: dict[str, Any]) -> bool:
    for ctx in contexts:
        profile = (ctx.get("seccompProfile") or {}).get("type")
        if profile is not None:
            return profile in {"RuntimeDefault", "Localhost"}
    return False


def restricted_violations(pod: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    pod_ctx: dict[str, Any] = pod.get("securityContext") or {}
    for key in ("hostNetwork", "hostPID", "hostIPC"):
        if pod.get(key):
            problems.append(f"{key} is set")
    for volume in pod.get("volumes") or []:
        kinds = set(volume) - {"name"}
        if not kinds <= ALLOWED_VOLUMES:
            problems.append(f"volume {volume.get('name')} uses {sorted(kinds - ALLOWED_VOLUMES)}")
    if pod_ctx.get("runAsUser") == 0:
        problems.append("pod runAsUser is 0")
    containers = [*(pod.get("initContainers") or []), *(pod.get("containers") or [])]
    if not containers:
        problems.append("no containers")
    for c in containers:
        name = c.get("name")
        ctx: dict[str, Any] = c.get("securityContext") or {}
        if ctx.get("privileged"):
            problems.append(f"{name}: privileged")
        if ctx.get("allowPrivilegeEscalation") is not False:
            problems.append(f"{name}: allowPrivilegeEscalation must be false")
        caps = ctx.get("capabilities") or {}
        if "ALL" not in (caps.get("drop") or []):
            problems.append(f"{name}: capabilities must drop ALL")
        if set(caps.get("add") or []) - {"NET_BIND_SERVICE"}:
            problems.append(f"{name}: adds capabilities")
        non_root = ctx.get("runAsNonRoot", pod_ctx.get("runAsNonRoot"))
        if non_root is not True:
            problems.append(f"{name}: runAsNonRoot must be true")
        if ctx.get("runAsUser") == 0:
            problems.append(f"{name}: runAsUser is 0")
        if not _seccomp_ok(ctx, pod_ctx):
            problems.append(f"{name}: seccompProfile must be RuntimeDefault or Localhost")
        for port in c.get("ports") or []:
            if port.get("hostPort"):
                problems.append(f"{name}: hostPort")
    return problems
