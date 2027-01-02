"""Experiment schema.

Experiment files are YAML, camelCase on disk, validated with Pydantic. A file is
either an Experiment resource (``<api group>/v1alpha1``, see
:mod:`tremor.resources`) or the older flat ``tremor/v1alpha1`` document. Both are
turned into the flat :class:`Experiment` model used everywhere inside Tremor. The
schema is engine-neutral: nothing here names Kubernetes client calls or
any vendor's attack types, so the same file can run on any engine that supports
the fault.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Annotated, Any, Literal, get_args
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from tremor.resources import ResourceError, document_format, other_group_message, to_flat
from tremor.schedule import Schedule
from tremor.sensitivity import INTERNAL, level

API_VERSION = "tremor/v1alpha1"

#: Hard ceiling on a single experiment's fault window.
MAX_DURATION_SECONDS = 3600
#: Hard ceiling on pods touched in one experiment. Deliberately small.
MAX_PODS_CEILING = 10
#: Hard ceiling on nodes touched in one experiment. The tool config can only lower it.
MAX_NODES_CEILING = 3
#: Hard ceiling on a control-plane fault's window. The tool config can only lower it.
MAX_CONTROL_PLANE_DURATION_SECONDS = 600
#: Hard ceiling on a runtime outage. Below the 300 seconds after which Kubernetes by
#: default evicts the pods of a node that is not ready.
MAX_RUNTIME_OUTAGE_SECONDS = 240
#: Namespaces Tremor refuses to target.
PROTECTED_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
DnsLabel = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$"),
]

NodeName = Annotated[
    str,
    StringConstraints(max_length=253, pattern=r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$"),
]

ObjectName = Annotated[
    str,
    StringConstraints(max_length=253, pattern=r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$"),
]

_HOST_RE = re.compile(r"[a-z0-9_.:\-]+")
_DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


class ExperimentLoadError(Exception):
    """The file could not be read or is not a YAML mapping."""


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
        frozen=True,
    )


class Metadata(_Model):
    name: DnsLabel
    description: str | None = None


Comparator = Literal["<", "<=", ">", ">=", "=="]


class HttpProbe(_Model):
    type: Literal["http"]
    name: DnsLabel
    url: NonBlank = level(INTERNAL)
    method: Literal["GET", "HEAD"] = "GET"
    expect_status: int = Field(default=200, ge=100, le=599)
    timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    #: Failures allowed while the fault is active before the run is refuted.
    tolerated_failures: int = Field(default=0, ge=0, le=1000)


#: Most samples one range query may ask for.
MAX_RANGE_SAMPLES = 1000


class PrometheusRange(_Model):
    """Judge a query over the last ``window`` instead of at one moment."""

    window_seconds: int = Field(alias="window")
    #: Time between samples.
    step_seconds: int = Field(alias="step", default=15)
    #: ``worst`` passes only if every sample does. ``average`` compares their mean.
    reduce: Literal["worst", "average"] = "worst"

    @field_validator("window_seconds", "step_seconds", mode="before")
    @classmethod
    def _parse(cls, value: object) -> int:
        return parse_duration(value)

    @model_validator(mode="after")
    def _sane_step(self) -> PrometheusRange:
        if self.step_seconds > self.window_seconds:
            raise ValueError("range step must not be longer than window")
        if self.samples > MAX_RANGE_SAMPLES:
            raise ValueError(f"range may ask for at most {MAX_RANGE_SAMPLES} samples; raise step")
        return self

    @property
    def samples(self) -> int:
        """How many samples a window without gaps holds. Both ends count."""
        return self.window_seconds // self.step_seconds + 1


class PrometheusProbe(_Model):
    type: Literal["prometheus"]
    name: DnsLabel
    url: NonBlank = level(INTERNAL)
    query: NonBlank = level(INTERNAL)
    comparator: Comparator
    threshold: float
    #: Unset means an instant query.
    range: PrometheusRange | None = None
    timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    #: Failures allowed while the fault is active before the run is refuted.
    tolerated_failures: int = Field(default=0, ge=0, le=1000)


class Workload(_Model):
    """One Deployment or StatefulSet, by name."""

    kind: Literal["Deployment", "StatefulSet"]
    name: ObjectName

    @property
    def ref(self) -> str:
        """As kubectl writes it, such as ``deployment/demo``."""
        return f"{self.kind.lower()}/{self.name}"


#: Which field each check of a kubernetes probe reads its object from.
_CHECK_FIELDS = {
    "available-replicas": "workload",
    "disruptions-allowed": "podDisruptionBudget",
    "restart-count": "labelSelector",
}


class KubernetesProbe(_Model):
    """Compare one number the Kubernetes API reports with a threshold. Only reads."""

    type: Literal["kubernetes"]
    name: DnsLabel
    check: Literal["available-replicas", "disruptions-allowed", "restart-count"]
    #: Where the object is. Unset means the blast radius's namespace.
    namespace: DnsLabel | None = None
    #: available-replicas only.
    workload: Workload | None = None
    #: disruptions-allowed only: the budget's name.
    pod_disruption_budget: ObjectName | None = None
    #: restart-count only: the pods to watch. Unset means the blast radius's pods.
    label_selector: NonBlank | None = None
    comparator: Comparator
    threshold: int = Field(ge=0)
    timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    #: Failures allowed while the fault is active before the run is refuted.
    tolerated_failures: int = Field(default=0, ge=0, le=1000)

    @model_validator(mode="after")
    def _fields_match_check(self) -> KubernetesProbe:
        given = {
            "workload": self.workload,
            "podDisruptionBudget": self.pod_disruption_budget,
            "labelSelector": self.label_selector,
        }
        for check, field in _CHECK_FIELDS.items():
            if check != self.check and given[field] is not None:
                raise ValueError(f"{field} applies only to check {check}")
        field = _CHECK_FIELDS[self.check]
        # The blast radius's selector says nothing about pods in another namespace.
        optional = self.check == "restart-count" and self.namespace is None
        if given[field] is None and not optional:
            raise ValueError(f"check {self.check} needs {field}")
        return self

    def summary(self) -> str:
        if self.workload is not None:
            what = f"available replicas of {self.workload.ref}"
        elif self.pod_disruption_budget is not None:
            what = f"disruptions allowed by poddisruptionbudget/{self.pod_disruption_budget}"
        else:
            pods = f" in pods matching {self.label_selector!r}" if self.label_selector else ""
            what = f"container restarts since the run began{pods}"
        where = f" in namespace {self.namespace}" if self.namespace else ""
        return f"{what}{where} {self.comparator} {self.threshold}"


Probe = Annotated[HttpProbe | PrometheusProbe | KubernetesProbe, Field(discriminator="type")]


def _host_shape_ok(host: str) -> bool:
    if ":" not in host:
        return True
    try:  # a colon is only valid in an IPv6 literal, never as a port separator
        ipaddress.IPv6Address(host)
    except ValueError:
        return False
    return True


def probe_host(url: str) -> str:
    """Return the lower-cased host of a probe URL, or raise ValueError."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 (raises ValueError on a bad port)
    except ValueError as exc:
        raise ValueError(f"invalid probe URL {url!r}: {exc}") from exc
    if parts.scheme not in {"http", "https"}:
        raise ValueError(f"probe URL {url!r} must use http or https")
    if not host:
        raise ValueError(f"probe URL {url!r} has no host")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"probe URL {url!r} must not contain credentials")
    return host.lower()


class SteadyState(_Model):
    #: Hosts the probes may call. Every probe URL host must be listed, so loopback,
    #: link-local and cloud metadata addresses are only reachable when named here.
    allowed_hosts: list[str] = level(INTERNAL, default_factory=list)
    probes: list[Probe] = Field(default_factory=list)
    #: How often probes run while the fault is active.
    interval_seconds: int = Field(default=5, ge=1, le=300)

    @field_validator("allowed_hosts")
    @classmethod
    def _bare_hostnames(cls, hosts: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in hosts:
            host = raw.strip().lower()
            if not host or not _HOST_RE.fullmatch(host) or not _host_shape_ok(host):
                raise ValueError(
                    f"allowedHosts entry {raw!r} must be a bare hostname or IP address "
                    "(no scheme, port, path or wildcard)"
                )
            cleaned.append(host)
        return cleaned

    @model_validator(mode="after")
    def _probe_hosts_allowed(self) -> SteadyState:
        allowed = set(self.allowed_hosts)
        for probe in self.probes:
            if isinstance(probe, KubernetesProbe):
                continue  # it calls the API server the run already uses, and no URL
            host = probe_host(probe.url)
            if host not in allowed:
                raise ValueError(
                    f"probe {probe.name!r} calls host {host!r}, which is not in "
                    "steadyState.allowedHosts"
                )
        return self

    @field_validator("probes")
    @classmethod
    def _unique_names(cls, probes: list[Probe]) -> list[Any]:
        names = [p.name for p in probes]
        if len(names) != len(set(names)):
            raise ValueError("probe names must be unique")
        return probes


#: An engine's name; see :mod:`tremor.engines.registry`.
EngineName = DnsLabel


class _Fault(_Model):
    """A fault that Tremor injects."""

    #: Run it with this engine and no other. Unset: chosen by flag, config or default.
    engine: EngineName | None = None


#: The built-in attack steps. Each is a fixed sequence the engine knows, never free text.
AttackStepName = Literal[
    "check-own-permissions",
    "list-secrets",
    "request-other-token",
    "shell-in-pod",
    "privileged-pod-dry-run",
    "privileged-pod-refused",
    "cluster-admin-binding-dry-run",
    "anonymous-read",
    "stolen-token-replay",
    "web-path-guessing",
    "web-slow-path-guessing",
    "web-quote-checks",
    "web-json-body-probing",
    "web-sql-injection-confirm",
    "web-homoglyph-input",
    "web-csrf-cookie-swap",
    "web-record-id-guessing",
    "web-hidden-parameter-discovery",
    "identity-forged-token",
    "identity-tampered-token",
    "identity-stolen-credential-replay",
    "identity-password-spray",
    "ai-prompt-injection",
    "ai-hidden-text",
    "ai-reply-exfil",
    "ai-address-probing",
    "mcp-tool-arguments",
    "mcp-refused-tools",
    "net-port-scan",
    "net-service-scan",
    "net-outbound-call",
    "net-callback",
    "net-dns-lookups",
    "net-exfil-dns",
    "net-exfil-upload",
    "fake-server-shell",
    "fake-server-write",
    "web-firewall-bypass",
    "web-request-handling",
    "web-oauth-redirect-abuse",
]
ATTACK_STEPS: tuple[str, ...] = get_args(AttackStepName)


class AttackStepFault(_Fault):
    """Run one built-in attack step, as a decoy account, in a labelled decoy namespace.

    Only the step names above are accepted, so no command or script can be written
    into an experiment. The step runs only after the isolation and decoy checks in
    :mod:`tremor.attack_guard` pass.
    """

    type: Literal["attack-step"]
    step: AttackStepName


class PodDeleteFault(_Fault):
    """Delete pods and let their controller replace them."""

    type: Literal["pod-delete"]
    grace_period_seconds: int | None = Field(default=None, ge=0, le=300)


class NodeCordonFault(_Fault):
    """Mark nodes unschedulable. Running pods stay where they are."""

    type: Literal["node-cordon"]


class NodeDrainFault(_Fault):
    """Cordon nodes, then evict their pods through the Eviction API.

    Evictions respect PodDisruptionBudgets. DaemonSet pods, mirror pods and pods in
    protected namespaces are left alone. A pod with no controller, or with emptyDir
    data unless ``deleteEmptyDirData`` is set, stops the drain before anything changes.
    """

    type: Literal["node-drain"]
    grace_period_seconds: int | None = Field(default=None, ge=0, le=300)
    eviction_timeout_seconds: int = Field(default=120, ge=1, le=MAX_DURATION_SECONDS)
    max_evictions: int = Field(default=20, ge=1, le=100)
    delete_empty_dir_data: bool = False


class NodeStopFault(_Fault):
    """Stop the cloud VMs behind nodes through a provider adapter, and start them again."""

    type: Literal["node-stop"]
    provider: Literal["aws"]


_SIZE_RE = re.compile(r"^[0-9]+(B|KB|MB|GB|KiB|MiB|GiB)?$")


class HostStressFault(_Fault):
    """CPU or memory stress on the node's host, through chaosd's HTTPS API."""

    type: Literal["host-stress"]
    stressor: Literal["cpu", "memory"]
    workers: int = Field(ge=1, le=64)
    #: CPU load per worker, percent. CPU only.
    load: int | None = Field(default=None, ge=1, le=100)
    #: Total memory across workers, such as 256MiB. Memory only.
    size: str | None = None

    @model_validator(mode="after")
    def _fields_match_stressor(self) -> HostStressFault:
        if self.stressor == "cpu":
            if self.load is None:
                raise ValueError("host-stress with stressor cpu needs load (1 to 100)")
            if self.size is not None:
                raise ValueError("size applies only to stressor memory")
        else:
            if self.size is None or not _SIZE_RE.fullmatch(self.size):
                raise ValueError("host-stress with stressor memory needs size, such as 256MiB")
            if self.load is not None:
                raise ValueError("load applies only to stressor cpu")
        return self


class RuntimeOutageFault(_Fault):
    """Stop or freeze the container runtime on the node's host, through chaosd.

    Containers that are already running keep running. The kubelet cannot start,
    stop or check any, so the node goes NotReady. The node brings the runtime back
    by itself even if Tremor cannot reach it.
    """

    type: Literal["runtime-outage"]
    runtime: Literal["containerd", "cri-o"]
    #: stop models a runtime that is down; freeze one that hangs.
    mode: Literal["stop", "freeze"] = "stop"


class ScaleDownFault(_Fault):
    """Lower a workload's replica count, and put it back afterwards.

    ``blastRadius.maxPods`` caps how many pods it may lose.
    """

    type: Literal["scale-down"]
    workload: Workload
    #: How many replicas to leave running. 0 takes the whole workload away.
    replicas: int = Field(ge=0)


class RolloutRestartFault(_Fault):
    """Replace every pod of a workload at the pace its update strategy sets.

    The same change as ``kubectl rollout restart``. ``blastRadius.maxPods`` must cover
    every replica.
    """

    type: Literal["rollout-restart"]
    workload: Workload


#: Control-plane components Tremor refuses to stop, and why.
REFUSED_COMPONENTS = {
    "kube-apiserver": (
        "the runner depends on the API server to watch the blast radius and confirm restore"
    ),
    "etcd": "the runner depends on etcd through the API server, and stopping it risks data loss",
}


class ControlPlaneStopFault(_Fault):
    """Stop one control-plane component on a kind cluster, then start it again.

    Only the scheduler and controller manager can be stopped. The API server and etcd
    are refused because the runner needs them to watch the run and confirm restore.
    """

    type: Literal["control-plane-stop"]
    component: Literal["kube-scheduler", "kube-controller-manager"]
    #: The control-plane node to act on. Needed only when the cluster has more than one.
    node: NodeName | None = None

    @field_validator("component", mode="before")
    @classmethod
    def _explain_refusals(cls, value: object) -> object:
        if isinstance(value, str) and value in REFUSED_COMPONENTS:
            raise ValueError(f"{value} cannot be stopped: {REFUSED_COMPONENTS[value]}")
        return value


#: Hard ceiling on added latency. Longer than this is a partition in practice.
MAX_LATENCY_MS = 30_000
#: The slowest and fastest links a bandwidth fault can model, in bits per second.
MIN_RATE_BITS = 8_000
MAX_RATE_BITS = 10_000_000_000

_LATENCY_RE = re.compile(r"^([0-9]{1,9})(ms|s)$")
_RATE_RE = re.compile(r"^([0-9]{1,12})(kbit|mbit|gbit)$")
_RATE_UNITS = {"kbit": 1_000, "mbit": 1_000_000, "gbit": 1_000_000_000}


def _milliseconds(text: str) -> int:
    match = _LATENCY_RE.fullmatch(text)
    if match is None:
        raise ValueError(f"{text!r} must be whole milliseconds or seconds, such as 200ms or 1s")
    return int(match.group(1)) * (1000 if match.group(2) == "s" else 1)


class _Latency(_Model):
    latency: str
    #: Random variation either side of ``latency``.
    jitter: str | None = None

    @model_validator(mode="after")
    def _latency_in_range(self) -> _Latency:
        if not 1 <= _milliseconds(self.latency) <= MAX_LATENCY_MS:
            raise ValueError(f"latency must be between 1ms and {MAX_LATENCY_MS}ms")
        if self.jitter is not None and _milliseconds(self.jitter) > self.latency_ms:
            raise ValueError("jitter must not exceed latency")
        return self

    @property
    def latency_ms(self) -> int:
        return _milliseconds(self.latency)

    @property
    def jitter_ms(self) -> int:
        return _milliseconds(self.jitter) if self.jitter is not None else 0

    def _latency_text(self) -> str:
        jitter = f" (jitter {self.jitter})" if self.jitter_ms else ""
        return f"{self.latency} latency{jitter}"


class _Rate(_Model):
    #: Bits per second, as kbit, mbit or gbit. Units such as mbps are refused because
    #: tools disagree on whether they mean bits or bytes.
    rate: str

    @model_validator(mode="after")
    def _rate_in_range(self) -> _Rate:
        if _RATE_RE.fullmatch(self.rate) is None:
            raise ValueError(
                f"rate {self.rate!r} must be whole kbit, mbit or gbit per second, such as 1mbit"
            )
        if not MIN_RATE_BITS <= self.rate_bits <= MAX_RATE_BITS:
            raise ValueError("rate must be between 8kbit and 10gbit")
        return self

    @property
    def rate_bits(self) -> int:
        match = _RATE_RE.fullmatch(self.rate)
        if match is None:  # refused by validation
            raise ValueError(f"bad rate {self.rate!r}")
        return int(match.group(1)) * _RATE_UNITS[match.group(2)]


class NetworkPeer(_Model):
    """The other end of the traffic a network fault touches.

    Pods in the blast radius's own namespace, address ranges, or the Kubernetes API
    server. Leave the peer out to touch all of the target pods' traffic.
    """

    label_selector: NonBlank | None = None
    #: Refuse to inject if more pods than this match ``labelSelector``. Pods only.
    max_pods: int | None = Field(default=None, ge=1, le=MAX_PODS_CEILING)
    cidrs: list[str] | None = level(INTERNAL, default=None, min_length=1, max_length=20)
    #: The cluster's own API server. Tremor looks its addresses up when the run starts.
    api_server: bool | None = None

    @field_validator("cidrs")
    @classmethod
    def _networks(cls, cidrs: list[str] | None) -> list[str] | None:
        if cidrs is None:
            return None
        cleaned: list[str] = []
        for raw in cidrs:
            try:
                network = ipaddress.ip_network(raw)
            except ValueError as exc:
                raise ValueError(
                    f"peer cidrs entry {raw!r} must be an IP address or range: {exc}"
                ) from exc
            if network.prefixlen == 0:
                raise ValueError(f"{raw!r} is every address; leave peer out for all traffic")
            cleaned.append(str(network))
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("peer cidrs must be unique")
        return cleaned

    @model_validator(mode="after")
    def _one_kind(self) -> NetworkPeer:
        if self.api_server is False:
            raise ValueError("peer apiServer can only be true; leave it out otherwise")
        if [self.label_selector, self.cidrs, self.api_server].count(None) != 2:
            raise ValueError("peer needs exactly one of labelSelector, cidrs or apiServer")
        if self.label_selector is None and self.max_pods is not None:
            raise ValueError("peer maxPods applies only to labelSelector")
        return self

    @property
    def pod_limit(self) -> int:
        return self.max_pods if self.max_pods is not None else MAX_PODS_CEILING

    def __str__(self) -> str:
        if self.cidrs is not None:
            return ", ".join(self.cidrs)
        if self.api_server:
            return "the Kubernetes API server"
        return f"pods matching {self.label_selector!r}"


class _NetworkFault(_Fault):
    peer: NetworkPeer | None = None

    def _shaped_traffic(self) -> str:
        """The traffic a latency, loss or bandwidth fault touches.

        Linux shapes packets as they leave, so traffic with anything but peer pods is
        only shaped in one direction.
        """
        if self.peer is None:
            return "on all traffic leaving the pods"
        if self.peer.label_selector is None:
            return f"on traffic to {self.peer}"
        return f"on traffic to and from {self.peer}"


class NetworkLatencyFault(_NetworkFault, _Latency):
    """Delay packets."""

    type: Literal["network-latency"]

    def summary(self) -> str:
        return f"{self._latency_text()} {self._shaped_traffic()}"


class NetworkLossFault(_NetworkFault):
    """Drop a share of packets at random."""

    type: Literal["network-loss"]
    percent: float = Field(ge=0.1, le=100)

    def summary(self) -> str:
        return f"{self.percent:g}% packet loss {self._shaped_traffic()}"


class NetworkPartitionFault(_NetworkFault):
    """Drop every packet, in both directions."""

    type: Literal["network-partition"]

    def summary(self) -> str:
        if self.peer is None:
            return "no network traffic at all"
        return f"no traffic to and from {self.peer}"


class NetworkBandwidthFault(_NetworkFault, _Rate):
    """Cap throughput."""

    type: Literal["network-bandwidth"]

    def summary(self) -> str:
        return f"{self.rate} limit {self._shaped_traffic()}"


NetworkFault = (
    NetworkLatencyFault | NetworkLossFault | NetworkPartitionFault | NetworkBandwidthFault
)


_BYTE_UNITS = {
    "": 1,
    "B": 1,
    "KB": 10**3,
    "MB": 10**6,
    "GB": 10**9,
    "KiB": 2**10,
    "MiB": 2**20,
    "GiB": 2**30,
}


class PodStressFault(_Fault):
    """CPU or memory stress inside one container of each target pod.

    The stress runs in the container's own cgroup, so it counts against the container's
    limits and competes with the application for them.
    """

    type: Literal["pod-stress"]
    stressor: Literal["cpu", "memory"]
    #: CPU: how many cores' worth of load. Memory: how many processes share ``size``.
    workers: int = Field(ge=1, le=64)
    #: CPU load per worker, percent of one core. CPU only.
    load: int | None = Field(default=None, ge=1, le=100)
    #: Total memory across workers, such as 256MiB. Memory only.
    size: str | None = None
    #: Needed only when the pods have more than one container.
    container: DnsLabel | None = None

    @model_validator(mode="after")
    def _fields_match_stressor(self) -> PodStressFault:
        if self.stressor == "cpu":
            if self.load is None:
                raise ValueError("pod-stress with stressor cpu needs load (1 to 100)")
            if self.size is not None:
                raise ValueError("size applies only to stressor memory")
            return self
        if self.load is not None:
            raise ValueError("load applies only to stressor cpu")
        if self.size is not None and self.size.endswith("%"):
            raise ValueError(
                "size cannot be a percentage: it would be of the node's memory, not the "
                "container's limit; use a size such as 256MiB"
            )
        if self.size is None or not _SIZE_RE.fullmatch(self.size) or self.size_bytes == 0:
            raise ValueError("pod-stress with stressor memory needs a size, such as 256MiB")
        return self

    @property
    def size_bytes(self) -> int:
        digits = (self.size or "0").rstrip("BKMGi")
        return int(digits) * _BYTE_UNITS[(self.size or "0")[len(digits) :]]

    def summary(self) -> str:
        where = f"container {self.container!r}" if self.container else "the pod's only container"
        if self.stressor == "memory":
            return f"{self.size} of memory held in {where}"
        workers = "worker" if self.workers == 1 else "workers"
        return f"{self.load}% load on {self.workers} CPU {workers} in {where}"


class ContainerKillFault(_Fault):
    """Kill one container in each target pod. The pod stays, and the kubelet restarts it."""

    type: Literal["container-kill"]
    container: DnsLabel

    def summary(self) -> str:
        return f"SIGKILL to container {self.container!r}"


class HttpRoute(_Model):
    """A Gateway API route, by name, in the blast radius's namespace."""

    kind: Literal["HTTPRoute", "GRPCRoute"]
    name: ObjectName


class _HttpFault(_Fault):
    """A share of the requests to one thing goes wrong in the proxy that carries them.

    The proxy belongs to a service mesh or a gateway. Requests that reach the pods some
    other way are not touched, and neither is any packet, so this is no substitute for a
    network fault or the other way round.
    """

    #: Share of requests to hit, percent.
    percent: float = Field(ge=0.1, le=100)
    #: A Service in the blast radius's namespace. Exactly one of this and ``route``.
    service: DnsLabel | None = None
    route: HttpRoute | None = None
    #: With ``service``: if the mesh already has routing for it, add the fault to that instead
    #: of refusing. The object is somebody else's, so this has to be asked for.
    patch_existing: bool | None = None

    @model_validator(mode="after")
    def _one_target(self) -> _HttpFault:
        if (self.service is None) == (self.route is None):
            raise ValueError(
                f"{getattr(self, 'type', 'fault')} needs exactly one of service or route"
            )
        if self.patch_existing is not None and self.service is None:
            raise ValueError("patchExisting applies only to service")
        return self

    @property
    def ref(self) -> str:
        """What the requests go to, as kubectl writes it, such as ``service/web``."""
        if self.route is not None:
            return f"{self.route.kind.lower()}/{self.route.name}"
        return f"service/{self.service}"

    def _requests(self) -> str:
        text = f"{self.percent:g}% of requests to {self.ref}"
        return f"{text} (may change routing Tremor did not create)" if self.patch_existing else text


class HttpDelayFault(_HttpFault):
    """Hold requests back before they are passed on."""

    type: Literal["http-delay"]
    delay: str

    @field_validator("delay")
    @classmethod
    def _in_range(cls, value: str) -> str:
        if not 1 <= _milliseconds(value) <= MAX_LATENCY_MS:
            raise ValueError(f"delay must be between 1ms and {MAX_LATENCY_MS}ms")
        return value

    @property
    def delay_ms(self) -> int:
        return _milliseconds(self.delay)

    def summary(self) -> str:
        return f"{self.delay} delay on {self._requests()}"


class HttpAbortFault(_HttpFault):
    """Answer requests with an error instead of passing them on."""

    type: Literal["http-abort"]
    status: int = Field(ge=400, le=599)

    def summary(self) -> str:
        return f"HTTP {self.status} instead of an answer to {self._requests()}"


HttpFault = HttpDelayFault | HttpAbortFault


#: Hard ceiling on how long a tcp-timeout holds a connection before it closes it.
MAX_TIMEOUT_MS = 300_000
#: Hard ceiling on the wait before a tcp-reset. A proxy may finish the wait before it lets
#: the fault be taken away, so this is also how long an abort can take.
MAX_RESET_MS = 5_000


class TcpProxy(_Model):
    """One proxy of a TCP proxy server that the application already connects through."""

    #: The Service in front of the server's pods, in the blast radius's namespace.
    service: DnsLabel
    #: The proxy's name in that server. It goes into the path of the calls to its API.
    name: Annotated[str, StringConstraints(max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
    #: The port of the server's API in its pods. Toxiproxy's own default.
    api_port: int = Field(default=8474, ge=1, le=65535)

    @property
    def ref(self) -> str:
        return f"{self.service}/{self.name}"


class _TcpFault(_Fault):
    """Connections through one proxy go wrong in that proxy.

    Only connections made through the proxy are touched, and no packet is. So this stands
    in for neither a network fault nor an HTTP fault.
    """

    #: Share of connections to hit, percent.
    percent: float = Field(ge=0.1, le=100)
    proxy: TcpProxy
    #: ``downstream`` is what the client receives, ``upstream`` what it sends.
    direction: Literal["downstream", "upstream"] = "downstream"

    def _connections(self) -> str:
        return f"{self.percent:g}% of connections through {self.proxy.ref}, {self.direction}"


class _After(_Model):
    after: str | None = None

    def _check_after(self, most: int) -> None:
        if self.after is not None and not 1 <= self.after_ms <= most:
            raise ValueError(f"after must be between 1ms and {most}ms")

    @property
    def after_ms(self) -> int:
        return _milliseconds(self.after) if self.after is not None else 0


class TcpLatencyFault(_TcpFault, _Latency):
    """Delay the data on a connection."""

    type: Literal["tcp-latency"]

    def summary(self) -> str:
        return f"{self._latency_text()} on {self._connections()}"


class TcpBandwidthFault(_TcpFault, _Rate):
    """Cap the throughput of each connection."""

    type: Literal["tcp-bandwidth"]

    def summary(self) -> str:
        return f"{self.rate} limit on {self._connections()}"


class TcpTimeoutFault(_TcpFault, _After):
    """Stop all data on a connection, and leave it open.

    Every connection hit is closed when the fault ends, because its data is lost.
    """

    type: Literal["tcp-timeout"]
    #: Close the connection once nothing has arrived for this long. Unset: leave it hanging.
    after: str | None = None

    @model_validator(mode="after")
    def _in_range(self) -> TcpTimeoutFault:
        self._check_after(MAX_TIMEOUT_MS)
        return self

    def summary(self) -> str:
        closed = f", then closed after {self.after}," if self.after else ""
        return f"no data{closed} on {self._connections()}"


class TcpResetFault(_TcpFault, _After):
    """Reset a connection as soon as data arrives on it."""

    type: Literal["tcp-reset"]
    #: Wait this long after the first data. Unset: at once.
    after: str | None = None

    @model_validator(mode="after")
    def _in_range(self) -> TcpResetFault:
        self._check_after(MAX_RESET_MS)
        return self

    def summary(self) -> str:
        wait = f" after {self.after}" if self.after else ""
        return f"reset{wait} of {self._connections()}"


TcpFault = TcpLatencyFault | TcpBandwidthFault | TcpTimeoutFault | TcpResetFault
#: Faults that a proxy in the path of the traffic makes. They pick no pods.
TrafficFault = HttpFault | TcpFault


class ExternalFault(_Model):
    """A fault that another tool injects. Tremor only watches and judges.

    Tremor cannot limit, stop or undo it, and cannot tell whether it happened. The two
    fields say what is planned, for whoever approves the watch and for the report.
    """

    type: Literal["external"]
    #: The tool that injects it, such as Gremlin.
    tool: Annotated[NonBlank, StringConstraints(max_length=100)]
    #: What that tool will do.
    description: Annotated[NonBlank, StringConstraints(max_length=500)]

    def summary(self) -> str:
        return f"{self.tool}: {self.description}"


#: Faults that act inside running pods. The Kubernetes API has no way to make them.
InPodFault = NetworkFault | PodStressFault | ContainerKillFault

Fault = Annotated[
    PodDeleteFault
    | NodeCordonFault
    | NodeDrainFault
    | NodeStopFault
    | HostStressFault
    | RuntimeOutageFault
    | ScaleDownFault
    | RolloutRestartFault
    | ControlPlaneStopFault
    | NetworkLatencyFault
    | NetworkLossFault
    | NetworkPartitionFault
    | NetworkBandwidthFault
    | PodStressFault
    | ContainerKillFault
    | HttpDelayFault
    | HttpAbortFault
    | TcpLatencyFault
    | TcpBandwidthFault
    | TcpTimeoutFault
    | TcpResetFault
    | ExternalFault
    | AttackStepFault,
    Field(discriminator="type"),
]

#: The model of every fault type, by the name in ``fault.type``.
FAULT_MODELS: dict[str, type[_Model]] = {
    get_args(model.model_fields["type"].annotation)[0]: model
    for model in get_args(get_args(Fault)[0])
}
NODE_FAULT_TYPES = frozenset(
    {"node-cordon", "node-drain", "node-stop", "host-stress", "runtime-outage"}
)
CONTROL_PLANE_FAULT_TYPES = frozenset({"control-plane-stop"})
#: Faults on one named Deployment or StatefulSet, through the Kubernetes API alone.
WORKLOAD_FAULT_TYPES = frozenset({"scale-down", "rollout-restart"})
NETWORK_FAULT_TYPES = frozenset(
    {"network-latency", "network-loss", "network-partition", "network-bandwidth"}
)
#: Faults on requests, in a mesh's or gateway's proxy. They pick no pods.
HTTP_FAULT_TYPES = frozenset({"http-delay", "http-abort"})
#: Faults on connections, in a TCP proxy. They pick no pods either.
TCP_FAULT_TYPES = frozenset({"tcp-latency", "tcp-bandwidth", "tcp-timeout", "tcp-reset"})
TRAFFIC_FAULT_TYPES = HTTP_FAULT_TYPES | TCP_FAULT_TYPES
IN_POD_FAULT_TYPES = NETWORK_FAULT_TYPES | {"pod-stress", "container-kill"}
#: Faults that choose some of the blast radius's pods and act on each.
POD_FAULT_TYPES = IN_POD_FAULT_TYPES | {"pod-delete"}


class NodeTarget(_Model):
    """The nodes a node fault touches, named one by one. No selectors, no wildcards."""

    names: list[NodeName] = Field(min_length=1, max_length=MAX_NODES_CEILING)

    @field_validator("names")
    @classmethod
    def _unique(cls, names: list[str]) -> list[str]:
        if len(names) != len(set(names)):
            raise ValueError("node names must be unique")
        return names


_LABEL_NAME = r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?"
_LABEL_PREFIX = r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?/"
#: A label ``key``, or ``key=value``.
_LABEL_RE = re.compile(rf"({_LABEL_PREFIX})?{_LABEL_NAME}(=({_LABEL_NAME})?)?")


class BlastRadius(_Model):
    """Which pods the experiment is about, and how many of them it may hit."""

    namespace: DnsLabel
    #: The pods, by label. Exactly one of this and ``workloadRef``.
    label_selector: NonBlank | None = None
    #: The pods of one Deployment or StatefulSet, whatever its selector is.
    workload_ref: Workload | None = None
    #: Touch only pods with this label, ``key`` or ``key=value``, which their owners set.
    opt_in_label: str | None = None
    #: Pods with any of these labels, each ``key`` or ``key=value``, are never touched.
    exclude_labels: list[str] = Field(default_factory=list, max_length=20)
    #: Hit this share of the running pods, rounded down.
    percent: int | None = Field(default=None, ge=1, le=100, strict=True)
    #: The most pods to hit. Defaults to 1, or to the ceiling if ``percent`` is set.
    max_pods: int = Field(default=1, ge=1, le=MAX_PODS_CEILING)
    #: ``respect`` refuses a run that could take down more pods than a PodDisruptionBudget
    #: allows. ``ignore`` is for testing exactly that.
    pod_disruption_budgets: Literal["respect", "ignore"] = "respect"

    @model_validator(mode="before")
    @classmethod
    def _percent_needs_no_max_pods(cls, data: Any) -> Any:
        if (
            isinstance(data, dict)
            and data.get("percent") is not None
            and not data.keys() & {"maxPods", "max_pods"}
        ):
            return {**data, "maxPods": MAX_PODS_CEILING}
        return data

    @field_validator("namespace")
    @classmethod
    def _not_protected(cls, value: str) -> str:
        if value in PROTECTED_NAMESPACES:
            raise ValueError(f"namespace {value!r} is protected and cannot be targeted")
        return value

    @field_validator("opt_in_label")
    @classmethod
    def _opt_in(cls, label: str | None) -> str | None:
        if label is not None and _LABEL_RE.fullmatch(label) is None:
            raise ValueError(f"optInLabel {label!r} must be key or key=value")
        return label

    @field_validator("exclude_labels")
    @classmethod
    def _labels(cls, labels: list[str]) -> list[str]:
        for label in labels:
            if _LABEL_RE.fullmatch(label) is None:
                raise ValueError(f"excludeLabels entry {label!r} must be key or key=value")
        if len(labels) != len(set(labels)):
            raise ValueError("excludeLabels must be unique")
        return labels

    @model_validator(mode="after")
    def _not_both_ways_to_find_pods(self) -> BlastRadius:
        # Which faults need one of the two is decided by the experiment, which knows the fault.
        if self.label_selector is not None and self.workload_ref is not None:
            raise ValueError("blastRadius needs exactly one of labelSelector or workloadRef")
        return self

    def pods_text(self) -> str:
        """Which pods, to follow the word "pods"."""
        text = (
            f"of {self.workload_ref.ref}"
            if self.workload_ref is not None
            else f"matching {self.label_selector!r}"
        )
        if self.opt_in_label is not None:
            text += f" and labelled {self.opt_in_label}"
        if self.exclude_labels:
            text += f" and not labelled {' or '.join(self.exclude_labels)}"
        return text

    def text(self) -> str:
        """How many of which pods, for someone about to approve or start a run."""
        if self.percent is not None:
            text = f"{self.percent}% of the pods {self.pods_text()} (at most {self.max_pods})"
        else:
            text = f"up to {self.max_pods} pod(s) {self.pods_text()}"
        if self.pod_disruption_budgets == "ignore":
            text += ", ignoring PodDisruptionBudgets"
        return text


class Restore(_Model):
    #: How long to wait for the blast radius to return to its baseline.
    timeout_seconds: int = Field(default=120, ge=1, le=MAX_DURATION_SECONDS)


class AbortCondition(_Model):
    probe: DnsLabel
    consecutive_failures: int = Field(default=1, ge=1, le=100)


def parse_duration(value: object) -> int:
    """Turn ``90``, ``"90s"``, ``"2m"`` or ``"1m30s"`` into whole seconds."""
    if isinstance(value, bool):
        raise ValueError("duration must be a number of seconds or a string like '2m'")
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str):
        match = _DURATION_RE.fullmatch(value.strip())
        if not value.strip() or match is None:
            raise ValueError(f"cannot parse duration {value!r}; use forms like 45s, 2m, 1m30s")
        h, m, s = (int(g) if g else 0 for g in match.groups())
        seconds = h * 3600 + m * 60 + s
    else:
        raise ValueError("duration must be a number of seconds or a string like '2m'")
    if seconds <= 0:
        raise ValueError("duration must be positive")
    if seconds > MAX_DURATION_SECONDS:
        raise ValueError(f"duration must not exceed {MAX_DURATION_SECONDS} seconds")
    return seconds


class Experiment(_Model):
    api_version: Literal["tremor/v1alpha1"]
    kind: Literal["Experiment"]
    metadata: Metadata
    hypothesis: NonBlank
    steady_state: SteadyState = Field(default_factory=SteadyState)
    fault: Fault
    blast_radius: BlastRadius
    #: Node faults only: the nodes to target, by name.
    nodes: NodeTarget | None = None
    abort_conditions: list[AbortCondition] = Field(default_factory=list)
    restore: Restore = Field(default_factory=Restore)
    duration_seconds: int = Field(alias="duration")
    #: Start it again on a schedule. Only the in-cluster runner acts on this.
    schedule: Schedule | None = None

    @field_validator("duration_seconds", mode="before")
    @classmethod
    def _parse_duration(cls, value: object) -> int:
        return parse_duration(value)

    @model_validator(mode="after")
    def _nodes_match_fault(self) -> Experiment:
        if self.fault.type in NODE_FAULT_TYPES and self.nodes is None:
            raise ValueError(f"fault {self.fault.type!r} needs nodes.names, listing each node")
        if self.fault.type not in NODE_FAULT_TYPES and self.nodes is not None:
            raise ValueError("nodes is only for node faults")
        return self

    @model_validator(mode="after")
    def _targeting_matches_fault(self) -> Experiment:
        br, kind = self.blast_radius, self.fault.type
        if br.percent is not None and kind not in POD_FAULT_TYPES:
            raise ValueError(f"percent applies only to faults that pick pods, not {kind!r}")
        if br.opt_in_label is not None and kind not in POD_FAULT_TYPES:
            raise ValueError(f"optInLabel applies only to faults that pick pods, not {kind!r}")
        if kind == "attack-step":
            # The blast radius is the decoy namespace. An attack step picks no pods.
            if br.label_selector is not None or br.workload_ref is not None:
                raise ValueError(
                    "an attack-step blastRadius is its namespace only: no labelSelector or "
                    "workloadRef, because the step acts on the decoy, not on pods"
                )
        elif (br.label_selector is None) == (br.workload_ref is None):
            raise ValueError("blastRadius needs exactly one of labelSelector or workloadRef")
        if kind == "external" or kind in (
            NODE_FAULT_TYPES | CONTROL_PLANE_FAULT_TYPES | TRAFFIC_FAULT_TYPES
        ):
            # Another tool, whatever runs on the node, or the callers decide which are hit.
            for field, given in (
                ("excludeLabels", bool(br.exclude_labels)),
                ("podDisruptionBudgets: ignore", br.pod_disruption_budgets == "ignore"),
            ):
                if given:
                    raise ValueError(
                        f"{field} does not apply to {kind!r}: Tremor does not pick its pods"
                    )
        if (
            isinstance(self.fault, ScaleDownFault | RolloutRestartFault)
            and br.workload_ref is not None
            and br.workload_ref != self.fault.workload
        ):
            raise ValueError("blastRadius.workloadRef must be the workload the fault acts on")
        return self

    @model_validator(mode="after")
    def _random_runs_are_opted_in_to_and_fit(self) -> Experiment:
        times = self.schedule.random if self.schedule is not None else None
        if times is None:
            return self
        if self.blast_radius.opt_in_label is None:
            raise ValueError(
                "schedule.random needs blastRadius.optInLabel: only pods whose owners have "
                "labelled them may be hit at a time nobody chose"
            )
        needed = self.duration_seconds + self.restore.timeout_seconds
        if times.minutes_per_run * 60 < needed:
            raise ValueError(
                f"a run can take {needed}s, but runsPerDay leaves each one "
                f"{times.minutes_per_run} minute(s) of the window"
            )
        return self

    @model_validator(mode="after")
    def _control_plane_duration(self) -> Experiment:
        if (
            self.fault.type in CONTROL_PLANE_FAULT_TYPES
            and self.duration_seconds > MAX_CONTROL_PLANE_DURATION_SECONDS
        ):
            raise ValueError(
                "control-plane faults must not run longer than "
                f"{MAX_CONTROL_PLANE_DURATION_SECONDS} seconds"
            )
        return self

    @model_validator(mode="after")
    def _runtime_outage_duration(self) -> Experiment:
        if (
            self.fault.type == "runtime-outage"
            and self.duration_seconds > MAX_RUNTIME_OUTAGE_SECONDS
        ):
            raise ValueError(
                f"runtime-outage must not run longer than {MAX_RUNTIME_OUTAGE_SECONDS} seconds"
            )
        return self

    @model_validator(mode="after")
    def _external_fault_is_only_watched(self) -> Experiment:
        if not is_external_fault(self):
            return self
        if not self.steady_state.probes:
            raise ValueError(
                "an external fault needs at least one probe: watching is all Tremor does"
            )
        if self.restore != Restore():
            raise ValueError(
                "restore does not apply: Tremor cannot undo a fault another tool injects"
            )
        return self

    @model_validator(mode="after")
    def _abort_conditions_reference_probes(self) -> Experiment:
        known = {p.name for p in self.steady_state.probes}
        for cond in self.abort_conditions:
            if cond.probe not in known:
                raise ValueError(f"abort condition references unknown probe {cond.probe!r}")
        return self


def uses_kubernetes_probes(experiment: Experiment) -> bool:
    return any(isinstance(p, KubernetesProbe) for p in experiment.steady_state.probes)


def is_node_fault(experiment: Experiment) -> bool:
    return experiment.fault.type in NODE_FAULT_TYPES


def is_control_plane_fault(experiment: Experiment) -> bool:
    return experiment.fault.type in CONTROL_PLANE_FAULT_TYPES


def is_workload_fault(experiment: Experiment) -> bool:
    return experiment.fault.type in WORKLOAD_FAULT_TYPES


def is_network_fault(experiment: Experiment) -> bool:
    return experiment.fault.type in NETWORK_FAULT_TYPES


def is_http_fault(experiment: Experiment) -> bool:
    return experiment.fault.type in HTTP_FAULT_TYPES


def is_traffic_fault(experiment: Experiment) -> bool:
    return experiment.fault.type in TRAFFIC_FAULT_TYPES


def takes_pods_down(fault: Fault) -> bool:
    """Whether the fault makes every pod it hits unavailable, as Kubernetes sees it.

    A pod with no network at all fails its readiness probe. One that is only slow, or cut
    off from one peer, need not. Workload faults are judged by the engine instead.
    """
    if isinstance(fault, NetworkPartitionFault):
        return fault.peer is None
    if isinstance(fault, NetworkLossFault):
        return fault.peer is None and fault.percent == 100
    return isinstance(fault, PodDeleteFault | ContainerKillFault)


def is_in_pod_fault(experiment: Experiment) -> bool:
    return experiment.fault.type in IN_POD_FAULT_TYPES


def is_external_fault(experiment: Experiment) -> bool:
    """Whether another tool injects the fault, so that Tremor must only watch."""
    return isinstance(experiment.fault, ExternalFault)


def parse_experiment(text: str) -> Experiment:
    """Parse and validate experiment YAML.

    Raises :class:`ExperimentLoadError` for unreadable YAML and
    :class:`pydantic.ValidationError` for a well-formed file that breaks the schema.
    """
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ExperimentLoadError(f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ExperimentLoadError("experiment file must be a YAML mapping")
    return experiment_from_document(data)


def experiment_from_document(data: dict[str, Any]) -> Experiment:
    """Validate a parsed document in either format.

    Raises :class:`ExperimentLoadError` for a resource with the wrong shape and
    :class:`pydantic.ValidationError` for a body that breaks the schema.
    """
    fmt = document_format(data)
    if fmt == "other-group":
        raise ExperimentLoadError(other_group_message(data))
    if fmt == "resource":
        try:
            data = to_flat(data)
        except ResourceError as exc:
            raise ExperimentLoadError(str(exc)) from exc
    return Experiment.model_validate(data)


def load_experiment(path: Path | str) -> Experiment:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ExperimentLoadError(f"cannot read {path}: {exc}") from exc
    return parse_experiment(text)
