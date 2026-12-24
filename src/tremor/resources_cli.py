"""``tremor convert``, ``tremor crds`` and ``tremor approve --as-resource``."""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from tremor import crds
from tremor.manifests import crd_text
from tremor.resources import (
    LEGACY_API_VERSION,
    ExperimentApproval,
    ResourceError,
    api_version,
    approval_manifest,
    default_approval_name,
    document_format,
    retarget_text,
    spec_hash,
    to_manifest,
)
from tremor.schema import ExperimentLoadError, experiment_from_document
from tremor.signed_approval import (
    NAMESPACE,
    ApprovalIncompleteError,
    ApprovalRefusedError,
    add_signature,
    authenticate,
    timestamp,
)
from tremor.sshsig import sign_with_ssh_keygen
from tremor.toolconfig import ApprovalSettings

EXIT_OK = 0
EXIT_USAGE = 2


def _dump(doc: dict[str, Any]) -> str:
    return str(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))


def _read_document(path: str) -> dict[str, Any] | None:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"{path}: cannot read: {exc}", file=sys.stderr)
        return None
    return _read_text_document(path, text)


def legacy_hint(path: str) -> str:
    return (
        f"{path}: uses the old apiVersion {LEGACY_API_VERSION}, which the in-cluster runner "
        f"does not accept. Convert it with: tremor convert {path} --in-place"
    )


def _move_group(args: argparse.Namespace) -> int:
    """Rewrite the apiVersion of a resource from another group, keeping comments."""
    path = Path(args.file)
    text = retarget_text(path.read_text(encoding="utf-8"))
    if _read_text_document(args.file, text) is None:
        return EXIT_USAGE
    if args.in_place:
        path.write_text(text, encoding="utf-8")
        print(f"{args.file}: moved to {api_version()}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return EXIT_OK


def _read_text_document(path: str, text: str) -> dict[str, Any] | None:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        print(f"{path}: cannot read: {exc}", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        print(f"{path}: invalid experiment: not a YAML mapping", file=sys.stderr)
        return None
    try:
        experiment_from_document(data)
    except (ExperimentLoadError, ValidationError) as exc:
        print(f"{path}: invalid experiment\n{exc}", file=sys.stderr)
        return None
    return data


def cmd_convert(args: argparse.Namespace) -> int:
    try:
        raw = yaml.safe_load(Path(args.file).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        raw = None
    if isinstance(raw, dict) and document_format(raw) == "other-group":
        return _move_group(args)
    data = _read_document(args.file)
    if data is None:
        return EXIT_USAGE
    if document_format(data) == "resource":
        print(f"{args.file}: already an Experiment resource; nothing to do", file=sys.stderr)
        return EXIT_OK
    manifest = to_manifest(data, namespace=args.namespace)
    text = _dump(manifest)
    if args.in_place:
        Path(args.file).write_text(text, encoding="utf-8")
        print(
            f"{args.file}: converted; YAML comments are not kept, so add back any you need",
            file=sys.stderr,
        )
    else:
        sys.stdout.write(text)
    return EXIT_OK


def cmd_crds(args: argparse.Namespace) -> int:
    docs = crds.all_crds()
    if args.write:
        out = Path(args.write)
        out.mkdir(parents=True, exist_ok=True)
        for name, doc in docs.items():
            (out / name).write_text(crd_text(doc), encoding="utf-8")
            print(out / name)
        return EXIT_OK
    sys.stdout.write("---\n".join(_dump(doc) for doc in docs.values()))
    return EXIT_OK


def cmd_manifests(args: argparse.Namespace) -> int:
    from tremor import manifests, project
    from tremor.apigroup import resolved_api_group

    root = Path(args.root)
    experiments = [Path(d) for d in args.experiments]
    resolved = resolved_api_group()
    where = {
        "env": "$TREMOR_API_GROUP",
        "config": "apiGroup",
        "owner": "owner",
        "default": "the default",
    }
    print(f"API group: {resolved.group} (from {where[resolved.source]})")
    print(f"owner: {project.owner()}")
    if args.check:
        stale = manifests.stale_files(root, experiments=experiments)
        for rel in stale:
            print(f"stale    {rel}")
        if stale:
            print("run: tremor manifests")
            return 1
        print("all generated files match the API group")
        return EXIT_OK
    for rel in manifests.write(root, experiments=experiments):
        print(f"wrote    {rel}")
    return EXIT_OK


def _warn(settings: ApprovalSettings, doc: dict[str, Any], *, standing: bool) -> None:
    """Refuse a signature the runner would refuse, and say what is still missing.

    A config that lists no way to check a signature says nothing about the cluster's, so
    it only gets a note.
    """
    approval = ExperimentApproval.from_resource(doc)
    signers = [settings.find(s.approver) for s in approval.spec.signatures]
    if any(entry is None or not entry.ssh_keys for entry in signers):
        print(
            "note: the tool config here lists no sshKeys for every signer, so the signatures "
            "were not checked. The runner will check them against its own",
            file=sys.stderr,
        )
        return
    try:
        authenticate(approval, settings, now=datetime.now(timezone.utc), standing=standing)
    except ApprovalIncompleteError as exc:
        print(
            f"note: {exc}. They run: tremor approve FILE --as-resource --by NAME "
            "--countersign APPROVAL --sign-with KEY",
            file=sys.stderr,
        )


def _countersign(
    path: Path, args: argparse.Namespace, experiment: dict[str, Any]
) -> dict[str, Any]:
    """The approval in ``path``, checked to be of the experiment this person has read."""
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ResourceError(f"{path}: cannot read: {exc}") from exc
    if not isinstance(doc, dict):
        raise ResourceError(f"{path}: not an ExperimentApproval")
    spec = ExperimentApproval.from_resource(doc).spec
    name = str(experiment["metadata"]["name"])
    if spec.experiment != name:
        raise ResourceError(f"{path} approves {spec.experiment!r}, not {name!r}")
    if spec.spec_hash != spec_hash(name, experiment["spec"]):
        raise ResourceError(f"{path} approves another version of {args.file}")
    if args.by.strip().lower() in {s.approver.lower() for s in spec.signatures}:
        raise ResourceError(f"{args.by} has already signed {path}")
    return doc


def _on_demand(args: argparse.Namespace, now: datetime) -> dict[str, Any] | None:
    """``spec.onDemand`` from the options, or None. Raises ValueError if they cannot work."""
    if args.on_demand_runs is None and args.until is None:
        return None
    if args.countersign:
        raise ValueError(
            "--countersign signs the limits the approval already has; leave out "
            "--on-demand-runs and --until"
        )
    if args.on_demand_runs is None:
        raise ValueError("--until needs --on-demand-runs")
    if args.until is None:
        raise ValueError("--on-demand-runs needs --until, the last day a run may start")
    text = args.until.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            until = datetime.fromisoformat(f"{text}T23:59:59+00:00")
        else:
            until = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"--until {text!r} is not a date such as 2027-01-31") from exc
    if until.tzinfo is None:
        raise ValueError(f"--until {text!r} needs an offset, such as {text}Z")
    if until <= now:
        raise ValueError(f"--until {text!r} is in the past")
    return {"maxRuns": args.on_demand_runs, "until": timestamp(until)}


def approve_as_resource(args: argparse.Namespace, settings: ApprovalSettings) -> int:
    """Print an ExperimentApproval for the file, to commit where reviewers merge it.

    With ``--countersign`` the file holding one gets another signature instead.
    """
    data = _read_document(args.file)
    if data is None:
        return EXIT_USAGE
    if document_format(data) != "resource":
        print(f"not approved: {legacy_hint(args.file)}", file=sys.stderr)
        return EXIT_USAGE
    now = datetime.now(timezone.utc).replace(microsecond=0)
    name = str(data["metadata"]["name"])
    schedule = experiment_from_document(data).schedule
    target = Path(args.countersign) if args.countersign else None
    try:
        if target is not None:
            _on_demand(args, now)
            doc = _countersign(target, args, data)
        else:
            approval_name = args.approval_name or default_approval_name(
                name, spec_hash(name, data["spec"]), now
            )
            doc = approval_manifest(
                data,
                approval_name=approval_name,
                approved_by=args.by,
                note=args.note,
                namespace=args.namespace or data["metadata"].get("namespace"),
                approved_at=now,
                on_demand=_on_demand(args, now),
            )
        limits = ExperimentApproval.from_resource(doc).spec.on_demand
        if limits is not None and schedule is not None:
            raise ValueError(
                f"{name} has a schedule, so it cannot be approved for on-demand runs as well"
            )
        if args.sign_with:
            doc = add_signature(
                doc,
                approver=args.by,
                method="ssh",
                signed_at=now,
                signer=lambda text: sign_with_ssh_keygen(args.sign_with, text, NAMESPACE),
            )
            _warn(settings, doc, standing=schedule is not None)
        else:
            print(
                "note: this approval is not signed, so the in-cluster runner will refuse it. "
                "Add --sign-with KEY, the SSH key your tool config lists for you",
                file=sys.stderr,
            )
    except (ValueError, ApprovalRefusedError) as exc:
        print(f"not approved: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if schedule is not None:
        print(
            f"note: this approves every run on the schedule {schedule.describe()}. Delete the "
            "approval to stop it",
            file=sys.stderr,
        )
    if limits is not None:
        print(
            f"note: this allows {limits.describe()}, whenever a tool that may create "
            "ExperimentRunRequests asks. It starts nothing itself. Delete the approval to "
            "stop them",
            file=sys.stderr,
        )
    if target is not None:
        target.write_text(_dump(doc), encoding="utf-8")
        print(f"{target}: signed by {args.by}", file=sys.stderr)
    else:
        sys.stdout.write(_dump(doc))
    return EXIT_OK


def add_parsers(sub: Any) -> None:
    convert = sub.add_parser(
        "convert",
        help=f"rewrite an old {LEGACY_API_VERSION} file as an Experiment resource, or move a "
        "resource from another API group to the configured one",
    )
    convert.add_argument("file")
    convert.add_argument("--in-place", action="store_true", help="overwrite the file")
    convert.add_argument("--namespace", help="set metadata.namespace on the resource")
    convert.set_defaults(func=cmd_convert)

    crd = sub.add_parser("crds", help="print the CustomResourceDefinitions Tremor uses")
    crd.add_argument("--write", metavar="DIR", help="write one file per CRD into DIR")
    crd.set_defaults(func=cmd_crds)

    gen = sub.add_parser(
        "manifests",
        help="regenerate every file that names the API group: both CRD copies and the examples",
    )
    gen.add_argument("--root", default=".", help="repository root (default: %(default)s)")
    gen.add_argument(
        "--experiments",
        metavar="DIR",
        action="append",
        default=[],
        help="move the Tremor resources in DIR to the group as well (repeatable)",
    )
    gen.add_argument(
        "--check", action="store_true", help="change nothing; exit 1 if any file is stale"
    )
    gen.set_defaults(func=cmd_manifests)
