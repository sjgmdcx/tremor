"""Tremor's own tool config, kept apart from experiment files.

Experiment files say what to break. The tool config says where Tremor may break
things at all, and it belongs to whoever operates Tremor, not to whoever writes
the experiment. It lives at ``$TREMOR_CONFIG`` or ``~/.config/tremor/config.yaml``:

.. code-block:: yaml

    owner: acme                        # GitHub owner; the defaults below derive from it
    apiGroup: tremor.acme.example      # CRD group; default tremor.<owner>.github.io
    allowedContexts: [kind-tremor]     # context names or cluster UIDs, default none
    protectedNamespaces: [monitoring]  # added to kube-system, kube-public, kube-node-lease
    nodeFaults:
      maxNodes: 1                      # operator cap on nodes per run, 1 to 3
    controlPlaneFaults:                # off unless enabled here
      enabled: false
      maxDurationSeconds: 120          # 10 to 600
    chaosd:                            # for host-stress and runtime-outage faults
      port: 31768
      caFile: /etc/tremor/chaosd-ca.pem
      certFile: /etc/tremor/client.pem # for chaosd's mTLS mode; runtime-outage needs it
      keyFile: /etc/tremor/client-key.pem
      serverName: chaosd.chaos-mesh.org  # the default
    litmus:                            # where LitmusChaos is, for the litmus engine
      namespace: litmus                # the default
      serviceAccount: tremor-litmus    # what its pods run as; the default
    githubRuns:                        # only for GitHub-hosted runs from the MCP server
      repo: acme/chaos                 # private repository holding the run workflow
      workflow: tremor-run.yml
      ref: main
      project: {owner: acme, ownerType: org, number: 7}   # optional
      gate: label                      # or environment (required reviewers)
    sinks:                             # where runs send results; each off unless set
      webhook: {url: https://hooks.example/tremor, format: json}
      incidentIo: {url: https://api.incident.io/v2/alert_events/http/ID, page: false}
      pagerduty: {trigger: false}
      komodor: {url: https://api.komodor.com/mgmt/v1/events}
    trackers:                          # where tremor track files findings; one of
      github: {repo: acme/reliability}
      # jira: {site: https://acme.atlassian.net, project: OPS, issueType: Task}
    approvals:
      approvers:                       # who may approve; the runner needs sshKeys or signIn
        - {name: alice, sshKeys: [ssh-ed25519 AAAA...]}
        - {name: bob, signIn: bob@acme.example}   # approves in the console
      fourEyes: true                   # two of them must sign; default false
      validHours: 168                  # how long a signed approval may wait; the default
      consoleKey: ssh-ed25519 AAAA...  # public half of the console's signing key
    changeWindows:                     # when runs may start; see tremor.changewindow
      timeZone: Europe/Dublin
      allowed:
        - {name: office-hours, days: [mon, tue, wed, thu], start: "10:00", end: "16:00"}
      freezes:
        - {name: year-end, from: 2026-12-18, to: 2027-01-04}
    ledger:
      namespace: tremor-system         # fault ledger; default: the runner pod's, else default
    runner:                            # the in-cluster runner; see deploy/helm/tremor
      jobImage: ghcr.io/acme/tremor-runner@sha256:...  # default: $TREMOR_RUNNER_IMAGE
      jobServiceAccount: tremor-job
      configMap: tremor-config
      credentialsSecret: tremor-credentials
    engines:                           # what injects each fault; see tremor.engines.registry
      load: {acme-proxy: "acme_chaos.proxy:ENGINE"}   # engines from outside Tremor
      prefer: {network-latency: chaos-mesh}           # by fault type
      default: kubernetes              # for the rest; the default
      allowed: [kubernetes, chaos-mesh, acme-proxy]   # default: every engine
    reports:                           # where run Jobs hand the full report; one or both
      volume: {claim: tremor-reports, retentionDays: 90}   # unset retention keeps all
      bucket: {name: acme-chaos, region: eu-west-1, prefix: tremor-reports}
    telemetry:
      metrics: {port: 9464}            # the runner's /metrics; off unless set
      events: true                     # Kubernetes Events on targets; the default
      otlp: {endpoint: http://otel-collector.monitoring:4318}   # off unless set
    console:
      signIn:                          # sign-in for a published console; see docs/console.md
        issuer: https://login.acme.example
        clientId: tremor-console
        url: https://tremor.acme.example
        viewers: ["@acme.example"]     # may read reports; approvers always may
    verdictEndpoint: {port: 9465}      # the runner's /verdict/<experiment>; off unless set

Credentials never go in this file. Each sink, tracker and bucket reads its credential from
an environment variable, which a pod fills from a Secret. Unknown keys are refused,
so a ``token`` key is an error rather than a silently stored secret.

The allowlist is shared. Node faults and the MCP run tool both refuse a context
that is not on it. A missing file means an empty allowlist, so nothing is allowed.
A file that other users can write to is refused, because anyone who can edit it
can widen the allowlist, unless it sits on a read-only mount such as a ConfigMap
volume.
"""

from __future__ import annotations

import os
import re
import stat
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from tremor import sshsig
from tremor.apigroup import validate_api_group
from tremor.changewindow import ChangeWindowSettings
from tremor.cluster import ClusterIdentityError, read_cluster_uid
from tremor.engines.base import BUILTIN_ENGINES
from tremor.github_runs import GitHubRunConfig, ProjectConfig
from tremor.otlp import OtlpError, validate_endpoint
from tremor.platforms import validate_platform_url
from tremor.project import validate_owner
from tremor.schema import (
    FAULT_MODELS,
    MAX_CONTROL_PLANE_DURATION_SECONDS,
    MAX_NODES_CEILING,
    PROTECTED_NAMESPACES,
    DnsLabel,
    EngineName,
    Experiment,
    ObjectName,
)
from tremor.sink import SinkError, validate_sink_url

CONFIG_ENV = "TREMOR_CONFIG"
__all__ = ["CONFIG_ENV", "MAX_NODES_CEILING"]


class ToolConfigError(Exception):
    """The tool config could not be read or is invalid."""


class ContextNotAllowedError(Exception):
    """The kube context is not on the tool config's allowlist."""


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )


class ControlPlaneNotAllowedError(Exception):
    """The tool config does not allow this control-plane fault."""


class ControlPlaneFaultConfig(_Model):
    """Control-plane faults are refused unless an operator turns them on here."""

    enabled: bool = False
    max_duration_seconds: int = Field(default=120, ge=10, le=MAX_CONTROL_PLANE_DURATION_SECONDS)


class NodeFaultConfig(_Model):
    max_nodes: int = Field(default=1, ge=1, le=MAX_NODES_CEILING)


class ChaosdConfig(_Model):
    """How to reach chaosd on each node. HTTPS only: chaosd's plain HTTP mode has no auth."""

    port: int = Field(default=31768, ge=1, le=65535)
    ca_file: str = Field(min_length=1)
    cert_file: str | None = None
    key_file: str | None = None
    #: Name the server certificate is checked against. Chaos Mesh's chaosd setup issues
    #: certificates for this name and connects by IP address.
    server_name: str | None = "chaosd.chaos-mesh.org"
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)


class LitmusConfig(_Model):
    """The LitmusChaos install that the ``litmus`` engine drives."""

    #: Holds its operator, its ChaosExperiments and the ChaosEngines Tremor makes.
    namespace: DnsLabel = "litmus"
    #: Runs Litmus's experiment pods. See deploy/helm/tremor for the rights it needs.
    service_account: ObjectName = "tremor-litmus"


class GitHubProjectSettings(_Model):
    owner: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*$")
    number: int = Field(ge=1)
    owner_type: Literal["org", "user"] = "org"
    status_field: str = Field(default="Status", min_length=1, max_length=100)


class GitHubRunSettings(_Model):
    """Where GitHub-hosted runs are requested. Off unless this section is present."""

    repo: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
    workflow: str = Field(default="tremor-run.yml", pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    ref: str = Field(default="main", pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    project: GitHubProjectSettings | None = None
    #: label works on every plan. environment needs required reviewers, which GitHub
    #: offers in private repositories only on Enterprise.
    gate: Literal["label", "environment"] = "label"

    def to_run_config(self) -> GitHubRunConfig:
        project = (
            ProjectConfig(
                owner=self.project.owner,
                number=self.project.number,
                owner_type=self.project.owner_type,
                status_field=self.project.status_field,
            )
            if self.project is not None
            else None
        )
        return GitHubRunConfig(
            repo=self.repo, workflow=self.workflow, ref=self.ref, project=project, gate=self.gate
        )


def _https_url(url: str) -> str:
    """An https URL with no credentials in it, neither user info nor a token parameter."""
    try:
        validate_platform_url(url)
    except SinkError as exc:
        raise ValueError(str(exc)) from exc
    return url


#: An https URL with no credentials in it. Config files live in git, so a token in a
#: query string would be committed; the CLI flags accept the same rule for platforms.
HttpsUrl = Annotated[str, AfterValidator(_https_url)]


class WebhookSinkSettings(_Model):
    url: HttpsUrl
    format: Literal["json", "cloudevents"] = "json"


class IncidentIoSinkSettings(_Model):
    url: HttpsUrl
    #: Marks firing alerts as paging so an incident.io route can match them. Off by default.
    page: bool = False


class PagerDutySinkSettings(_Model):
    #: Also trigger an alert on a refuted, aborted or unrestored run. Off by default.
    trigger: bool = False


class KomodorSinkSettings(_Model):
    url: HttpsUrl


class SinkSettings(_Model):
    """Where ``tremor run`` sends results. Each sink is off unless its section is present."""

    webhook: WebhookSinkSettings | None = None
    incident_io: IncidentIoSinkSettings | None = None
    pagerduty: PagerDutySinkSettings | None = None
    komodor: KomodorSinkSettings | None = None


class GitHubTrackerSettings(_Model):
    repo: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")


class JiraTrackerSettings(_Model):
    site: str
    project: str = Field(max_length=255, pattern=r"^[A-Z][A-Z0-9_]+$")
    issue_type: str = Field(default="Task", min_length=1, max_length=255)
    #: JSON object of extra create fields, relative to the working directory.
    fields_file: str | None = Field(default=None, min_length=1)

    @field_validator("site")
    @classmethod
    def _site(cls, site: str) -> str:
        try:
            validate_sink_url(site)
        except SinkError as exc:
            raise ValueError(str(exc).replace("sink URL", "Jira site")) from exc
        return site


class TrackerSettings(_Model):
    """Where ``tremor track``, ``status`` and ``verify`` look for items. At most one."""

    github: GitHubTrackerSettings | None = None
    jira: JiraTrackerSettings | None = None

    @model_validator(mode="after")
    def _one(self) -> TrackerSettings:
        if self.github is not None and self.jira is not None:
            raise ValueError("set one tracker, github or jira, not both")
        return self


_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


class LedgerSettings(_Model):
    """Where the fault ledger lives in each target cluster."""

    #: Namespace of the ledger ConfigMaps. Unset: the runner pod's namespace, else default.
    namespace: str | None = None

    @field_validator("namespace")
    @classmethod
    def _namespace(cls, value: str | None) -> str | None:
        if value is not None and not _DNS_LABEL.fullmatch(value):
            raise ValueError(f"ledger namespace {value!r} is not a valid namespace name")
        return value


def _ssh_public_key(line: str) -> str:
    try:
        sshsig.parse_public_key(line)
    except sshsig.SignatureError as exc:
        raise ValueError(str(exc)) from exc
    return line


SshPublicKey = Annotated[str, AfterValidator(_ssh_public_key)]


class Approver(_Model):
    """A person who may approve, and how they prove who they are."""

    name: str = Field(max_length=253)
    #: Lines from their ``.pub`` files. A signature by any of them counts.
    ssh_keys: list[SshPublicKey] = Field(default_factory=list)
    #: Who they are to the identity provider the console signs people in with: the value of
    #: ``console.signIn.claim``, an email address unless changed.
    sign_in: str | None = Field(default=None, min_length=1, max_length=253)

    @property
    def can_sign(self) -> bool:
        return bool(self.ssh_keys) or self.sign_in is not None


def _approver_kind(value: Any) -> str | None:
    if isinstance(value, str):
        return "name"
    return "approver" if isinstance(value, (dict, Approver)) else None


#: A bare name, or a person and how they sign.
ApproverEntry = Annotated[
    Annotated[str, Tag("name")] | Annotated[Approver, Tag("approver")],
    Discriminator(
        _approver_kind,
        custom_error_type="approver",
        custom_error_message="must be a name, or a mapping with name and sshKeys or signIn",
    ),
]


class ApprovalSettings(_Model):
    """Who may approve experiments.

    An entry can be a bare name, which is enough for ``tremor approve --by`` on a person's
    own machine, where the name is a claim and an empty list means anyone. The in-cluster
    runner accepts only approvals signed by a listed approver, so there an approver needs
    ``sshKeys`` or ``signIn``. Names are matched without regard to case.
    """

    approvers: list[ApproverEntry] = Field(default_factory=list)
    #: Two different approvers must sign each approval. Applies in the cluster.
    four_eyes: bool = False
    #: How long after signing an approval may still start a run. A schedule's does not age.
    valid_hours: int = Field(default=168, ge=1, le=8760)
    #: Public half of the key the console signs with, for people who approve there.
    console_key: SshPublicKey | None = None

    @model_validator(mode="after")
    def _distinct(self) -> ApprovalSettings:
        names: set[str] = set()
        owners: dict[str, str] = {}
        for entry in self.entries():
            key = entry.name.strip().lower()
            if not key:
                raise ValueError("approver names must not be empty")
            if key in names:
                raise ValueError(f"approver {entry.name!r} is listed twice")
            names.add(key)
            proofs = {sshsig.parse_public_key(k).fingerprint for k in entry.ssh_keys}
            if entry.sign_in is not None:
                proofs.add(entry.sign_in.strip().lower())
            for proof in proofs:
                if proof in owners:
                    raise ValueError(
                        f"{proof} is listed for {owners[proof]!r} and {entry.name!r}; it can "
                        "stand for one approver only"
                    )
                owners[proof] = entry.name
        if self.console_key is not None:
            owner = owners.get(sshsig.parse_public_key(self.console_key).fingerprint)
            if owner is not None:
                raise ValueError(
                    f"consoleKey is also {owner!r}'s own key; give the console its own"
                )
        if self.four_eyes and sum(e.can_sign for e in self.entries()) < 2:
            raise ValueError("fourEyes needs at least two approvers with sshKeys or signIn")
        return self

    def entries(self) -> list[Approver]:
        return [Approver(name=a) if isinstance(a, str) else a for a in self.approvers]

    def names(self) -> list[str]:
        return [e.name for e in self.entries()]

    def find(self, name: str) -> Approver | None:
        wanted = name.strip().lower()
        return next((e for e in self.entries() if e.name.strip().lower() == wanted), None)

    def allows(self, name: str) -> bool:
        """May ``name`` be the approver of a local, unsigned approval?"""
        return not self.approvers or self.find(name) is not None


_DNS_SUBDOMAIN = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")


class RunnerSettings(_Model):
    """The in-cluster runner and the Job it starts for each approved run."""

    #: Image for run Jobs, pinned by digest. Unset: $TREMOR_RUNNER_IMAGE, the runner's own.
    job_image: str | None = None
    #: Service account the run Jobs use. It needs the fault permissions; the runner does not.
    job_service_account: str = "tremor-job"
    #: ConfigMap holding this file, mounted read-only into each Job at /etc/tremor.
    config_map: str = "tremor-config"
    #: Secret whose keys become the Job's environment (sink and tracker credentials).
    credentials_secret: str | None = None
    #: What ``engines.default`` is for run Jobs, if it is not the same.
    engine: EngineName | None = None
    #: How often the runner looks for new approvals and finished Jobs.
    poll_seconds: int = Field(default=10, ge=2, le=300)
    #: How often the runner runs tremor recover on stale ledger entries; 0 is start-up only.
    recover_every_seconds: int = Field(default=300, ge=0, le=86400)
    #: How long finished Jobs and their pods are kept.
    job_ttl_seconds: int = Field(default=86400, ge=60, le=2592000)

    @field_validator("job_service_account", "config_map", "credentials_secret")
    @classmethod
    def _names(cls, value: str | None) -> str | None:
        if value is not None and not _DNS_SUBDOMAIN.fullmatch(value):
            raise ValueError(f"{value!r} is not a valid Kubernetes object name")
        return value

    @field_validator("job_image")
    @classmethod
    def _image(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or any(c.isspace() for c in value)):
            raise ValueError("jobImage must be an image reference without spaces")
        return value


def _import_path(target: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*", target):
        raise ValueError(f"{target!r} must be module:attribute, such as acme_chaos.engine:ENGINE")
    return target


class EngineSettings(_Model):
    """Which engine injects which fault; see :mod:`tremor.engines.registry` for the order."""

    #: Engines from outside Tremor that are not installed as a package with an entry point.
    load: dict[EngineName, Annotated[str, AfterValidator(_import_path)]] = Field(
        default_factory=dict
    )
    #: Engine by fault type, such as ``network-latency: chaos-mesh``.
    prefer: dict[str, EngineName] = Field(default_factory=dict)
    #: For faults ``prefer`` does not name. Faults it lacks go to Tremor's own engine.
    default: EngineName | None = None
    #: The only engines that may inject. Unset: all of them.
    allowed: list[EngineName] | None = Field(default=None, min_length=1)

    @field_validator("load")
    @classmethod
    def _new_names(cls, load: dict[str, str]) -> dict[str, str]:
        for name in load:
            if name in BUILTIN_ENGINES:
                raise ValueError(f"{name!r} is built in; give the engine another name")
        return load

    @field_validator("prefer")
    @classmethod
    def _fault_types(cls, prefer: dict[str, str]) -> dict[str, str]:
        for fault_type in prefer:
            if fault_type not in FAULT_MODELS or fault_type == "external":
                raise ValueError(f"{fault_type!r} is not a fault type Tremor injects")
        return prefer

    @model_validator(mode="after")
    def _named_are_allowed(self) -> EngineSettings:
        for key, name in self.named().items():
            self.check_allowed(f"engines.{key}", name)
        return self

    def named(self) -> dict[str, str]:
        """Each engine these settings choose, by key."""
        chosen = {f"prefer.{fault_type}": name for fault_type, name in self.prefer.items()}
        if self.default is not None:
            chosen["default"] = self.default
        return chosen

    def check_allowed(self, key: str, name: str) -> None:
        if self.allowed is not None and name not in self.allowed:
            raise ValueError(f"{key} is {name!r}, which is not in engines.allowed")


class VolumeReportSettings(_Model):
    """A PersistentVolumeClaim in the runner's namespace, mounted into each run Job."""

    claim: str = Field(max_length=253, pattern=_DNS_SUBDOMAIN.pattern)
    #: Remove runs older than this before each new run. Unset keeps every report.
    retention_days: int | None = Field(default=None, ge=1, le=36500)


_PREFIX = re.compile(r"[A-Za-z0-9_.=-]+(/[A-Za-z0-9_.=-]+)*")


class BucketReportSettings(_Model):
    """An S3-compatible bucket. Retention is a lifecycle rule on the bucket itself."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
    #: Required for Amazon S3. Other stores sign with it only, and most ignore it.
    region: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    #: Base URL of a store other than Amazon S3, such as https://minio.example.
    endpoint: HttpsUrl | None = None
    #: Give each cluster its own when several share a bucket. Empty is the bucket's root.
    prefix: str = Field(default="tremor-reports", max_length=512)

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, value: str | None) -> str | None:
        if value is not None:
            parts = urlsplit(value)
            if parts.path not in {"", "/"} or parts.query or parts.fragment:
                raise ValueError("endpoint must be a base URL, without a path or query")
        return value

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        if value and (
            not _PREFIX.fullmatch(value) or any(p in {".", ".."} for p in value.split("/"))
        ):
            raise ValueError(
                "prefix must be path segments of letters, digits, '_', '.', '=' and '-', "
                "with no leading or trailing slash"
            )
        return value

    @model_validator(mode="after")
    def _located(self) -> BucketReportSettings:
        if self.endpoint is None and self.region is None:
            raise ValueError("set region for Amazon S3, or endpoint for another store")
        return self


class ReportSettings(_Model):
    """Where run Jobs hand the full report. With neither, it is lost with the Job's pod."""

    volume: VolumeReportSettings | None = None
    bucket: BucketReportSettings | None = None


class MetricsSettings(_Model):
    """The runner's Prometheus endpoint, ``/metrics``. Off unless this section is present."""

    port: int = Field(default=9464, ge=1024, le=65535)


def _otlp_endpoint(url: str) -> str:
    try:
        validate_endpoint(url)
    except OtlpError as exc:
        raise ValueError(str(exc)) from exc
    return url


class OtlpSettings(_Model):
    """Where runs send OpenTelemetry spans and logs. Off unless this section is present."""

    #: Base URL of an OTLP/HTTP receiver. Plain http is allowed, as collectors inside a
    #: cluster rarely have TLS, but never together with a credential.
    endpoint: Annotated[str, AfterValidator(_otlp_endpoint)]
    #: Added to every span and log record, such as ``k8s.cluster.name``.
    resource_attributes: dict[str, str] = Field(default_factory=dict)


class TelemetrySettings(_Model):
    """What Tremor tells the systems that watch the cluster. None of it can change a run."""

    metrics: MetricsSettings | None = None
    #: Kubernetes Events on the pods, workloads and nodes a run targets.
    events: bool = True
    otlp: OtlpSettings | None = None


def _exact_name(name: str) -> str:
    if not name.strip() or any(c in name for c in "*?[]"):
        raise ValueError(f"allowedContexts entry {name!r} must be an exact context name")
    return name


def _cluster_uid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise ValueError(
            f"{value!r} is not a UID; read it with: kubectl get namespace kube-system "
            "-o jsonpath='{.metadata.uid}'"
        ) from exc


class AllowedCluster(_Model):
    """An ``allowedContexts`` entry that names a cluster by its ``kube-system`` UID.

    With ``name`` the entry pins that context name to the cluster. Without it, the
    cluster is allowed whatever the context is called.
    """

    cluster_uid: Annotated[str, AfterValidator(_cluster_uid)]
    name: Annotated[str, AfterValidator(_exact_name)] | None = None


def _entry_kind(value: Any) -> str | None:
    if isinstance(value, str):
        return "name"
    return "cluster" if isinstance(value, (dict, AllowedCluster)) else None


#: A context name, or a cluster by UID.
AllowedContext = Annotated[
    Annotated[str, AfterValidator(_exact_name), Tag("name")]
    | Annotated[AllowedCluster, Tag("cluster")],
    Discriminator(
        _entry_kind,
        custom_error_type="allowed_context",
        custom_error_message="must be a context name, or a mapping with clusterUid",
    ),
]


def _https_or_loopback(url: str) -> str:
    """An https URL, or plain http to this machine, for trying the console out."""
    parts = urlsplit(url)
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if not parts.hostname or parts.scheme not in {"https", "http"}:
        raise ValueError("must be an https URL")
    if parts.scheme == "http" and not local:
        raise ValueError("must be an https URL; http is accepted for localhost only")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("must not have credentials, a query or a fragment")
    return url


class ConsoleSignInSettings(_Model):
    """An OpenID Connect client for the console: who may open it, and as whom.

    The client secret comes from ``$TREMOR_CONSOLE_CLIENT_SECRET``, never from here.
    """

    #: Exactly as the provider writes it in its tokens.
    issuer: Annotated[str, AfterValidator(_https_or_loopback)]
    client_id: str = Field(min_length=1, max_length=512)
    #: Where people open the console. Register ``<url>/auth/callback`` with the provider.
    url: Annotated[str, AfterValidator(_https_or_loopback)]
    #: The claim that says who somebody is, compared with approvers' ``signIn``.
    claim: str = Field(default="email", pattern=r"^[A-Za-z0-9_.:/-]{1,200}$")
    scopes: list[str] = Field(default_factory=lambda: ["openid", "email", "profile"])
    #: Who may read reports besides the approvers: a claim's value, or ``@example.com`` for
    #: every address there.
    viewers: list[str] = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def _origin(cls, url: str) -> str:
        if urlsplit(url).path not in {"", "/"}:
            raise ValueError("must not have a path; give the console a host name of its own")
        return url.rstrip("/").lower()

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, scopes: list[str]) -> list[str]:
        if "openid" not in scopes:
            raise ValueError("scopes must include openid")
        return scopes

    @field_validator("viewers")
    @classmethod
    def _viewers(cls, viewers: list[str]) -> list[str]:
        for viewer in viewers:
            if len(viewer.strip()) < 2 or "*" in viewer:
                raise ValueError(
                    f"viewers entry {viewer!r} must be a person, or @example.com for a domain"
                )
        return viewers


class ConsoleSettings(_Model):
    sign_in: ConsoleSignInSettings | None = None


class VerdictEndpointSettings(_Model):
    """The runner's ``GET /verdict/<experiment>``. Off unless this section is present.

    Its bearer token comes from ``$TREMOR_VERDICT_TOKEN``, never from here.
    """

    port: int = Field(default=9465, ge=1024, le=65535)


class ToolConfig(_Model):
    #: API group of Tremor's custom resources. Unset: $TREMOR_API_GROUP, else the default.
    #: Set it once, before installing the CRDs; see tremor.apigroup.
    api_group: str | None = None
    #: GitHub owner of this copy of Tremor. Unset: $TREMOR_OWNER, else upstream's.
    #: The API group and runner image default from it; see tremor.project.
    owner: str | None = None
    allowed_contexts: list[AllowedContext] = Field(default_factory=list)
    protected_namespaces: list[str] = Field(default_factory=list)
    node_faults: NodeFaultConfig = Field(default_factory=NodeFaultConfig)
    control_plane_faults: ControlPlaneFaultConfig = Field(default_factory=ControlPlaneFaultConfig)
    chaosd: ChaosdConfig | None = None
    litmus: LitmusConfig = Field(default_factory=LitmusConfig)
    github_runs: GitHubRunSettings | None = None
    sinks: SinkSettings = Field(default_factory=SinkSettings)
    trackers: TrackerSettings = Field(default_factory=TrackerSettings)
    approvals: ApprovalSettings = Field(default_factory=ApprovalSettings)
    change_windows: ChangeWindowSettings = Field(default_factory=ChangeWindowSettings)
    ledger: LedgerSettings = Field(default_factory=LedgerSettings)
    runner: RunnerSettings = Field(default_factory=RunnerSettings)
    engines: EngineSettings = Field(default_factory=EngineSettings)
    reports: ReportSettings = Field(default_factory=ReportSettings)
    telemetry: TelemetrySettings = Field(default_factory=TelemetrySettings)
    console: ConsoleSettings = Field(default_factory=ConsoleSettings)
    verdict_endpoint: VerdictEndpointSettings | None = None

    @field_validator("owner")
    @classmethod
    def _owner(cls, value: str | None) -> str | None:
        return None if value is None else validate_owner(value)

    @field_validator("api_group")
    @classmethod
    def _api_group(cls, value: str | None) -> str | None:
        return None if value is None else validate_api_group(value)

    @model_validator(mode="after")
    def _ports(self) -> ToolConfig:
        metrics, verdicts = self.telemetry.metrics, self.verdict_endpoint
        if metrics is not None and verdicts is not None and metrics.port == verdicts.port:
            raise ValueError("verdictEndpoint.port and telemetry.metrics.port must differ")
        return self

    @model_validator(mode="after")
    def _runner_engine(self) -> ToolConfig:
        if self.runner.engine is not None:
            self.engines.check_allowed("runner.engine", self.runner.engine)
        return self

    def all_protected_namespaces(self) -> frozenset[str]:
        return PROTECTED_NAMESPACES | frozenset(self.protected_namespaces)


IMAGE_ENV = "TREMOR_RUNNER_IMAGE"


def default_image_from_env() -> str | None:
    value = os.environ.get(IMAGE_ENV, "").strip()
    return value or None


def runner_image(config: ToolConfig) -> str | None:
    """The image of the Jobs that Tremor starts, if there is one."""
    return config.runner.job_image or default_image_from_env()


def default_config_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    named = env.get(CONFIG_ENV)
    if named:
        return Path(named)
    base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "tremor" / "config.yaml"


def _on_read_only_mount(path: Path) -> bool:
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except (OSError, AttributeError):
        return False


def writable_by_others(path: Path) -> bool:
    """True if users other than the owner could change the file.

    A file on a read-only mount (a ConfigMap or Secret volume) cannot be changed
    in place whatever its mode says, so it is not counted.
    """
    if os.name != "posix":
        return False
    if not path.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return False
    return not _on_read_only_mount(path)


def load_tool_config(path: Path | str | None = None) -> ToolConfig:
    """Load the tool config. A missing file gives the defaults: nothing allowed."""
    p = Path(path) if path is not None else default_config_path()
    if not p.exists():
        return ToolConfig()
    if writable_by_others(p):
        raise ToolConfigError(
            f"{p} is writable by other users; run chmod go-w {p} before Tremor will use it"
        )
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ToolConfigError(f"cannot read tool config {p}: {exc}") from exc
    if data is None:
        return ToolConfig()
    if not isinstance(data, dict):
        raise ToolConfigError(f"tool config {p} must be a YAML mapping")
    try:
        return ToolConfig.model_validate(data)
    except ValidationError as exc:
        raise ToolConfigError(f"invalid tool config {p}: {exc}") from exc


def _uid_or_refuse(read_uid: Callable[[], str]) -> str:
    try:
        return read_uid()
    except ClusterIdentityError as exc:
        raise ContextNotAllowedError(
            f"allowedContexts names a cluster UID to compare with, and it is not known: {exc}"
        ) from exc


def check_cluster_pin(
    context: str | None, entries: Iterable[str | AllowedCluster], read_uid: Callable[[], str]
) -> bool:
    """Hold a pinned context name to its cluster. True if ``context`` is pinned.

    Raises :class:`ContextNotAllowedError` if the name now reaches another cluster, or
    if that cannot be told. The cluster is contacted only for a pinned name.
    """
    pins = {e.cluster_uid for e in entries if isinstance(e, AllowedCluster) and e.name == context}
    if context is None or not pins:
        return False
    uid = _uid_or_refuse(read_uid)
    if uid not in pins:
        raise ContextNotAllowedError(
            f"context {context!r} is pinned to cluster {', '.join(sorted(pins))} in "
            f"allowedContexts, but it reaches cluster {uid}"
        )
    return True


def check_allowlist(
    context: str, entries: Iterable[str | AllowedCluster], read_uid: Callable[[], str]
) -> None:
    """Raise :class:`ContextNotAllowedError` unless an entry allows ``context``.

    A pin wins over a plain entry with the same name. The cluster is contacted only
    when no plain name settles it.
    """
    entries = list(entries)
    if check_cluster_pin(context, entries, read_uid) or context in entries:
        return
    refusal = f"context {context!r} is not on the allowlist"
    uids = {e.cluster_uid for e in entries if isinstance(e, AllowedCluster) and e.name is None}
    if uids:
        uid = _uid_or_refuse(read_uid)
        if uid in uids:
            return
        refusal += f", nor is its cluster {uid}"
    raise ContextNotAllowedError(refusal)


def allowed_names(entries: Iterable[str | AllowedCluster]) -> list[str]:
    """The context names the entries mention, for a check made without the cluster.

    Entries that give only a UID are left out: their cluster cannot be told by name.
    """
    names = (e.name if isinstance(e, AllowedCluster) else e for e in entries)
    return sorted({name for name in names if name is not None})


def describe_allowed(entry: str | AllowedCluster) -> str:
    if isinstance(entry, str):
        return entry
    return f"{entry.name or 'any name'} (cluster {entry.cluster_uid})"


def check_context_allowed(
    context: str | None, config: ToolConfig, read_uid: Callable[[], str] | None = None
) -> None:
    """Raise :class:`ContextNotAllowedError` unless ``context`` is on the allowlist.

    ``read_uid`` gives the UID of the cluster the context reaches. By default Tremor
    asks the cluster, and only when an entry needs it.
    """
    if context is None:
        raise ContextNotAllowedError(
            "cannot tell which kube context this run would use, so it is refused"
        )
    try:
        check_allowlist(
            context, config.allowed_contexts, read_uid or (lambda: read_cluster_uid(context))
        )
    except ContextNotAllowedError as exc:
        raise ContextNotAllowedError(
            f"{exc}; the allowlist is allowedContexts in Tremor's tool config "
            f"({default_config_path()})"
        ) from exc


def check_control_plane_allowed(experiment: Experiment, config: ToolConfig) -> None:
    """Raise :class:`ControlPlaneNotAllowedError` unless the tool config opts in."""
    cp = config.control_plane_faults
    if not cp.enabled:
        raise ControlPlaneNotAllowedError(
            "control-plane faults are off; set controlPlaneFaults.enabled: true in Tremor's "
            f"tool config ({default_config_path()}) to allow them"
        )
    if experiment.duration_seconds > cp.max_duration_seconds:
        raise ControlPlaneNotAllowedError(
            f"duration {experiment.duration_seconds}s is over the tool config's "
            f"controlPlaneFaults.maxDurationSeconds={cp.max_duration_seconds}"
        )


def effective_allowlist(config: ToolConfig, extra: Iterable[str]) -> list[str | AllowedCluster]:
    """The tool config's entries plus any names given on the command line, names first."""
    plain = {e for e in config.allowed_contexts if isinstance(e, str)}
    pins = [e for e in config.allowed_contexts if isinstance(e, AllowedCluster)]
    return [*sorted(plain | set(extra)), *pins]
