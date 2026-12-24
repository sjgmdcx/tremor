"""``tremor config check``: validate a tool config offline and say what is wrong.

It reads the same file every other command reads (the path given, else
``$TREMOR_CONFIG``, else ``~/.config/tremor/config.yaml``) and reports every
problem at once with its dotted key, rather than stopping at the first. It never
contacts a cluster or a network service, so a fork can run it in CI and a runner
can run it at start-up.

Errors make the file unusable. Warnings are things that are fine offline but
will matter where Tremor runs: an empty allowlist, a certificate path that does
not exist on this machine, a credential variable that is not set. ``--strict``
treats warnings as failures, for a runner checking its own pod.

Credential values are never printed, only whether each variable is set.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import ValidationError

from tremor import github_runs, s3
from tremor.apigroup import API_GROUP_ENV, ApiGroupError, ResolvedGroup, resolve_api_group
from tremor.console.approvals import SIGNING_KEY_ENV
from tremor.console.signin import CLIENT_SECRET_ENV
from tremor.engines.base import NATIVE_ENGINE
from tremor.engines.registry import EngineLoadError, EngineRegistry
from tremor.jira import JIRA_EMAIL_ENV, JIRA_TOKEN_ENV
from tremor.otlp import OtlpError, exporter_headers
from tremor.platforms import (
    INCIDENT_IO_TOKEN_ENV,
    KOMODOR_API_KEY_ENV,
    PAGERDUTY_ROUTING_KEY_ENV,
)
from tremor.project import OWNER_ENV, OwnerError, ResolvedOwner, resolve_owner
from tremor.sink import SINK_SECRET_ENV
from tremor.toolconfig import (
    CONFIG_ENV,
    ToolConfig,
    default_config_path,
    describe_allowed,
    writable_by_others,
)
from tremor.tracker import TRACKER_TOKEN_ENV
from tremor.verdict import TOKEN_ENV as VERDICT_TOKEN_ENV
from tremor.verdict import VerdictConfigError, read_tokens

#: Credential variables per config section. A section that is present needs them.
CREDENTIALS: dict[str, tuple[str, ...]] = {
    "sinks.webhook": (SINK_SECRET_ENV,),
    "sinks.incidentIo": (INCIDENT_IO_TOKEN_ENV,),
    "sinks.pagerduty": (PAGERDUTY_ROUTING_KEY_ENV,),
    "sinks.komodor": (KOMODOR_API_KEY_ENV,),
    "trackers.github": (TRACKER_TOKEN_ENV,),
    "trackers.jira": (JIRA_EMAIL_ENV, JIRA_TOKEN_ENV),
    "githubRuns": (github_runs.TOKEN_ENV,),
    # Not required: a Job can use workload identity instead. See _check_bucket.
    "reports.bucket": (s3.ACCESS_KEY_ENV, s3.SECRET_KEY_ENV),
    "console.signIn": (CLIENT_SECRET_ENV,),
    "approvals.consoleKey": (SIGNING_KEY_ENV,),
    "verdictEndpoint": (VERDICT_TOKEN_ENV,),
}

#: Key names that look like a credential. Matched after removing - and _ and lowering.
_CREDENTIAL_WORDS = ("token", "secret", "password", "apikey", "routingkey", "credential")
_CREDENTIAL_KEYS = frozenset({"key", "email", "auth", "authorization"})

Source = Literal["argument", "$TREMOR_CONFIG", "default"]


@dataclass(frozen=True)
class Problem:
    key: str
    message: str


@dataclass(frozen=True)
class EnvNeed:
    name: str
    section: str
    present: bool


@dataclass
class CheckReport:
    path: Path
    source: str
    errors: list[Problem] = field(default_factory=list)
    warnings: list[Problem] = field(default_factory=list)
    env: list[EnvNeed] = field(default_factory=list)
    config: ToolConfig | None = None
    #: The group Tremor would use with this file and environment.
    api_group: ResolvedGroup | None = None
    owner: ResolvedOwner | None = None

    @property
    def valid(self) -> bool:
        return not self.errors

    def passes(self, *, strict: bool = False) -> bool:
        return self.valid and not (strict and self.warnings)

    def to_json(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "source": self.source,
            "valid": self.valid,
            "errors": [{"key": p.key, "message": p.message} for p in self.errors],
            "warnings": [{"key": p.key, "message": p.message} for p in self.warnings],
            "env": [{"name": e.name, "section": e.section, "present": e.present} for e in self.env],
            "apiGroup": (
                {"group": self.api_group.group, "source": self.api_group.source}
                if self.api_group is not None
                else None
            ),
        }


def _looks_like_credential(key: str) -> bool:
    flat = key.replace("-", "").replace("_", "").lower()
    return flat in _CREDENTIAL_KEYS or any(word in flat for word in _CREDENTIAL_WORDS)


def _section_of(key: str) -> str | None:
    for section in CREDENTIALS:
        if key == section or key.startswith(section + "."):
            return section
    return None


def _validation_problems(exc: ValidationError) -> list[Problem]:
    problems: list[Problem] = []
    for err in exc.errors():
        loc = err["loc"]
        if loc[:1] == ("allowedContexts",):
            loc = loc[:2] + loc[3:]  # drop the kind of entry, which is not in the file
        elif loc[:2] == ("approvals", "approvers"):
            loc = loc[:3] + loc[4:]
        key = ".".join(str(part) for part in loc)
        last = str(err["loc"][-1]) if err["loc"] else ""
        if err["type"] == "extra_forbidden":
            if _looks_like_credential(last):
                section = _section_of(key)
                names = CREDENTIALS.get(section, ()) if section else ()
                where = " and ".join(names) if names else "an environment variable"
                message = (
                    f"credentials never go in the config file; remove this key and set {where}, "
                    "from a Secret when Tremor runs in a cluster"
                )
            else:
                message = "unknown key; check its spelling and the upgrade notes"
        else:
            message = str(err["msg"]).removeprefix("Value error, ")
        problems.append(Problem(key, message))
    return problems


def _resolve(path: Path | str | None, env: Mapping[str, str]) -> tuple[Path, Source]:
    if path is not None:
        return Path(path), "argument"
    if env.get(CONFIG_ENV):
        return default_config_path(env), "$TREMOR_CONFIG"
    return default_config_path(env), "default"


def _check_files(config: ToolConfig, report: CheckReport) -> None:
    chaosd = config.chaosd
    if chaosd is not None:
        if chaosd.key_file and not chaosd.cert_file:
            report.errors.append(
                Problem("chaosd.certFile", "keyFile is set without certFile; set both or neither")
            )
        for key, value in (
            ("chaosd.caFile", chaosd.ca_file),
            ("chaosd.certFile", chaosd.cert_file),
            ("chaosd.keyFile", chaosd.key_file),
        ):
            if value and not Path(value).is_file():
                report.warnings.append(
                    Problem(key, f"{value} does not exist here; it must exist where Tremor runs")
                )
    jira = config.trackers.jira
    if jira is not None and jira.fields_file:
        key = "trackers.jira.fieldsFile"
        fields = Path(jira.fields_file)
        if not fields.is_file():
            report.warnings.append(
                Problem(key, f"{fields} does not exist here; it must exist where Tremor runs")
            )
        else:
            try:
                data = json.loads(fields.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                report.errors.append(Problem(key, f"cannot read {fields}: {exc}"))
            else:
                if not isinstance(data, dict):
                    report.errors.append(
                        Problem(key, f"{fields} must be a JSON object of field id to value")
                    )


def _check_bucket(config: ToolConfig, env: Mapping[str, str], report: CheckReport) -> None:
    if config.reports.bucket is None or s3.has_workload_identity(env):
        return
    names = CREDENTIALS["reports.bucket"]
    if not all(env.get(name) for name in names):
        report.warnings.append(
            Problem(
                "reports.bucket",
                f"needs {' and '.join(names)}, or workload identity on the run Jobs' service "
                "account; neither is set here",
            )
        )


def _check_approvals(config: ToolConfig, report: CheckReport) -> None:
    signs_in = [e.name for e in config.approvals.entries() if e.sign_in is not None]
    if not signs_in:
        return
    who = ", ".join(signs_in)
    if config.console.sign_in is None:
        report.warnings.append(
            Problem("console.signIn", f"not set, so nobody can sign in to the console as {who}")
        )
    if config.approvals.console_key is None:
        report.warnings.append(
            Problem("approvals.consoleKey", f"not set, so {who} cannot approve in the console")
        )


def _check_otlp(config: ToolConfig, env: Mapping[str, str], report: CheckReport) -> None:
    if config.telemetry.otlp is None:
        return
    try:
        exporter_headers(config.telemetry.otlp.endpoint, env)
    except OtlpError as exc:
        report.warnings.append(Problem("telemetry.otlp.endpoint", str(exc)))


def _check_engines(config: ToolConfig, report: CheckReport) -> None:
    """Whether each engine the config names is here, and can run what is asked of it."""
    registry = EngineRegistry(config)
    settings = config.engines
    chosen = {f"engines.{key}": name for key, name in settings.named().items()}
    if config.runner.engine is not None:
        chosen["runner.engine"] = config.runner.engine
    for key, name in {**{f"engines.load.{n}": n for n in settings.load}, **chosen}.items():
        try:
            spec = registry.load(name)
        except EngineLoadError as exc:
            report.warnings.append(Problem(key, f"{exc}. It must be there where Tremor runs"))
            continue
        fault_type = key.removeprefix("engines.prefer.")
        if fault_type != key and fault_type not in spec.faults:
            report.errors.append(Problem(key, f"the {name} engine cannot run {fault_type}"))


def _engines_line(config: ToolConfig) -> str:
    settings = config.engines
    parts = [f"{name} for {fault}" for fault, name in settings.prefer.items()]
    parts.append(f"{settings.default or NATIVE_ENGINE} by default")
    if config.runner.engine is not None:
        parts.append(f"{config.runner.engine} by default in the cluster")
    line = ", ".join(parts)
    return f"{line}; only {', '.join(settings.allowed)} allowed" if settings.allowed else line


def _check_verdict_token(config: ToolConfig, env: Mapping[str, str], report: CheckReport) -> None:
    # A missing one is reported with the other credentials.
    if config.verdict_endpoint is None or not env.get(VERDICT_TOKEN_ENV):
        return
    try:
        read_tokens(env)
    except VerdictConfigError as exc:
        report.warnings.append(Problem("verdictEndpoint", str(exc)))


def _check_api_group(path: Path, env: Mapping[str, str], report: CheckReport) -> None:
    try:
        report.owner = resolve_owner(environ=env, config_path=path)
    except OwnerError as exc:
        message = str(exc)
        key = f"${OWNER_ENV}" if message.startswith(f"${OWNER_ENV}") else "owner"
        if not any(p.key == key for p in report.errors):
            report.errors.append(Problem(key, message))
        return
    try:
        report.api_group = resolve_api_group(environ=env, config_path=path)
    except ApiGroupError as exc:
        message = str(exc)
        key = f"${API_GROUP_ENV}" if message.startswith(f"${API_GROUP_ENV}") else "apiGroup"
        if not any(p.key == key for p in report.errors):
            report.errors.append(Problem(key, message))
        return
    resolved = report.api_group
    if resolved.source == "env" and resolved.config_group not in (None, resolved.group):
        report.warnings.append(
            Problem(
                "apiGroup",
                f"{resolved.config_group} is overridden by ${API_GROUP_ENV}={resolved.group}; "
                "the runner, its Jobs and the CRDs must all use the same group",
            )
        )


def _configured_sections(config: ToolConfig) -> list[str]:
    present = {
        "sinks.webhook": config.sinks.webhook,
        "sinks.incidentIo": config.sinks.incident_io,
        "sinks.pagerduty": config.sinks.pagerduty,
        "sinks.komodor": config.sinks.komodor,
        "trackers.github": config.trackers.github,
        "trackers.jira": config.trackers.jira,
        "githubRuns": config.github_runs,
        "console.signIn": config.console.sign_in,
        "approvals.consoleKey": config.approvals.console_key,
        "verdictEndpoint": config.verdict_endpoint,
    }
    return [section for section, value in present.items() if value is not None]


def check_config(
    path: Path | str | None = None, environ: Mapping[str, str] | None = None
) -> CheckReport:
    """Check a tool config file. ``environ`` defaults to the process environment."""
    env = os.environ if environ is None else environ
    resolved, source = _resolve(path, env)
    report = CheckReport(path=resolved, source=source)

    if not resolved.exists():
        if source == "default":
            report.warnings.append(
                Problem(
                    "",
                    "no config file; built-in defaults apply, so nothing is allowed. "
                    f"Set ${CONFIG_ENV} or create {resolved}",
                )
            )
            report.config = ToolConfig()
            _check_api_group(resolved, env, report)
        else:
            report.errors.append(Problem("", f"{resolved} not found"))
        return report
    if not resolved.is_file():
        report.errors.append(Problem("", f"{resolved} is not a file"))
        return report
    if writable_by_others(resolved):
        report.errors.append(
            Problem(
                "",
                f"{resolved} is writable by other users, so Tremor will refuse it; "
                f"run chmod go-w {resolved}",
            )
        )
    try:
        data = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        report.errors.append(Problem("", f"cannot read YAML: {exc}"))
        return report
    if data is None:
        data = {}
    if not isinstance(data, dict):
        report.errors.append(Problem("", "the config must be a YAML mapping of keys to values"))
        return report
    try:
        config = ToolConfig.model_validate(data)
    except ValidationError as exc:
        report.errors.extend(_validation_problems(exc))
        return report

    report.config = config
    _check_api_group(resolved, env, report)
    if not config.allowed_contexts:
        report.warnings.append(
            Problem(
                "allowedContexts",
                "empty, so node faults, control-plane faults and the MCP run tool "
                "refuse every context",
            )
        )
    _check_files(config, report)
    _check_bucket(config, env, report)
    _check_otlp(config, env, report)
    _check_approvals(config, report)
    _check_verdict_token(config, env, report)
    _check_engines(config, report)
    for section in _configured_sections(config):
        for name in CREDENTIALS[section]:
            present = bool(env.get(name))
            report.env.append(EnvNeed(name, section, present))
            if not present:
                report.warnings.append(Problem(section, f"needs {name}, which is not set here"))
    return report


_GROUP_SOURCES = {
    "env": f"from ${API_GROUP_ENV}",
    "config": "from apiGroup",
    "owner": "from owner",
    "default": "default",
}


def _reports_line(config: ToolConfig) -> str:
    volume, bucket = config.reports.volume, config.reports.bucket
    stores: list[str] = []
    if volume is not None:
        days = volume.retention_days
        kept = f"{days} days" if days is not None else "until removed"
        stores.append(f"volume {volume.claim} (kept {kept})")
    if bucket is not None:
        stores.append(f"bucket {bucket.name}")
    return ", ".join(stores) or "none, so each run Job's report is lost with its pod"


def _approvers_line(config: ToolConfig) -> str:
    approvals = config.approvals
    if not approvals.approvers:
        return "anyone by name locally; nobody can approve in the cluster"
    people: list[str] = []
    for entry in approvals.entries():
        ways = [
            way
            for way, has in (
                ("SSH key", bool(entry.ssh_keys)),
                ("console sign-in", entry.sign_in is not None),
            )
            if has
        ]
        people.append(f"{entry.name} ({' or '.join(ways) or 'name only'})")
    line = ", ".join(people)
    if approvals.four_eyes:
        return f"{line}; two must sign"
    if not any(entry.can_sign for entry in approvals.entries()):
        return f"{line}; nobody can approve in the cluster"
    return line


def _telemetry_line(config: ToolConfig) -> str:
    telemetry = config.telemetry
    parts: list[str] = []
    if telemetry.metrics is not None:
        parts.append(f"metrics on port {telemetry.metrics.port}")
    if telemetry.events:
        parts.append("Kubernetes Events")
    if telemetry.otlp is not None:
        parts.append(f"OTLP to {telemetry.otlp.endpoint}")
    return ", ".join(parts) or "none"


def summary(
    config: ToolConfig,
    api_group: ResolvedGroup | None = None,
    owner: ResolvedOwner | None = None,
) -> list[str]:
    """One line per area that the config switches on, for the text output."""
    lines: list[str] = []
    if owner is not None:
        where = {"env": f"from ${OWNER_ENV}", "config": "from owner", "default": "default"}
        lines.append(f"owner: {owner.owner} ({where[owner.source]})")
    if api_group is not None:
        lines.append(f"API group: {api_group.group} ({_GROUP_SOURCES[api_group.source]})")
    allowed = [describe_allowed(entry) for entry in config.allowed_contexts]
    lines.append(f"allowed contexts: {', '.join(allowed) or 'none'}")
    sinks = [
        s.removeprefix("sinks.") for s in _configured_sections(config) if s.startswith("sinks")
    ]
    lines.append(f"sinks: {', '.join(sinks) or 'none'}")
    if config.trackers.github is not None:
        lines.append(f"tracker: github {config.trackers.github.repo}")
    elif config.trackers.jira is not None:
        lines.append(f"tracker: jira {config.trackers.jira.project}")
    else:
        lines.append("tracker: none")
    lines.append(f"approvers: {_approvers_line(config)}")
    if config.console.sign_in is not None:
        sign_in = config.console.sign_in
        lines.append(f"console sign-in: {sign_in.issuer}, at {sign_in.url}")
    windows = config.change_windows
    if windows.allowed:
        names = ", ".join(w.name for w in windows.allowed)
        lines.append(f"change windows: {names} ({windows.time_zone})")
    else:
        lines.append("change windows: any time")
    if windows.freezes:
        spans = ", ".join(f"{f.name} {f.first} to {f.last}" for f in windows.freezes)
        lines.append(f"freezes: {spans}")
    if config.control_plane_faults.enabled:
        lines.append("control-plane faults: enabled")
    lines.append(f"engines: {_engines_line(config)}")
    lines.append(f"fault ledger namespace: {config.ledger.namespace or 'default rules'}")
    lines.append(f"reports: {_reports_line(config)}")
    lines.append(f"telemetry: {_telemetry_line(config)}")
    if config.verdict_endpoint is not None:
        lines.append(f"verdict endpoint: port {config.verdict_endpoint.port}")
    return lines


def render_text(report: CheckReport) -> str:
    lines = [f"config: {report.path} (from {report.source})"]
    for p in report.errors:
        lines.append(f"error    {p.key or '(file)'}: {p.message}")
    for p in report.warnings:
        lines.append(f"warning  {p.key or '(file)'}: {p.message}")
    for e in report.env:
        lines.append(f"env      {e.name}: {'set' if e.present else 'not set'} ({e.section})")
    if report.config is not None and report.valid:
        lines.extend(
            f"         {line}" for line in summary(report.config, report.api_group, report.owner)
        )
    verdict = "valid" if report.valid else "invalid"
    lines.append(f"{verdict}: {len(report.errors)} error(s), {len(report.warnings)} warning(s)")
    return "\n".join(lines)
