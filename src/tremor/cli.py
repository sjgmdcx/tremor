"""Command line: ``tremor validate FILE`` and ``tremor run FILE``."""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Sequence

from pydantic import ValidationError

from tremor import __version__
from tremor.engines.base import Engine, EngineError
from tremor.probes import ProbeEvaluator, Prober
from tremor.report import write_report
from tremor.runner import RunResult, RunStatus, Verdict, handle_sigterm, run_experiment
from tremor.schema import Experiment, ExperimentLoadError, load_experiment

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_USAGE = 2

_sleep = time.sleep
_clock = time.monotonic


ENGINES = ("kubernetes", "chaos-mesh")


def build_engine(context: str | None, name: str = "kubernetes") -> Engine:
    if name == "kubernetes":
        from tremor.engines.kubernetes import KubernetesEngine

        return KubernetesEngine.from_kubeconfig(context=context)
    if name == "chaos-mesh":
        from tremor.engines.chaos_mesh import ChaosMeshEngine

        return ChaosMeshEngine.from_kubeconfig(context=context)
    raise ValueError(f"unknown engine {name!r}")


def build_prober() -> ProbeEvaluator:
    return Prober()


def _succeeded(result: RunResult, expect: str) -> bool:
    if result.dry_run:
        # A dry run changes nothing, so it can only be inconclusive. Success means
        # steady state held and targets were selected.
        return result.status is RunStatus.COMPLETED
    if expect == "aborted":
        # A gate for "this fault must trip the abort and the cluster must recover".
        return (
            result.status is RunStatus.ABORTED and result.restore is not None and result.restore.ok
        )
    return result.verdict is Verdict.HELD


def _load(path: str) -> Experiment | None:
    try:
        return load_experiment(path)
    except (ExperimentLoadError, ValidationError) as exc:
        print(f"{path}: invalid experiment\n{exc}", file=sys.stderr)
        return None


def _cmd_validate(args: argparse.Namespace) -> int:
    exp = _load(args.file)
    if exp is None:
        return EXIT_USAGE
    print(f"{args.file}: ok ({exp.metadata.name}, fault {exp.fault.type})")
    return EXIT_OK


def _confirm(exp: Experiment, context: str | None, engine_name: str) -> bool:
    br = exp.blast_radius
    print(
        f"About to run {exp.metadata.name!r}: {exp.fault.type} on up to {br.max_pods} pod(s) "
        f"matching {br.label_selector!r} in namespace {br.namespace!r}, "
        f"context {context or '(current)'}, engine {engine_name}.\n"
        "Only run this against a cluster you own."
    )
    return input("Proceed? [y/N] ").strip().lower() in {"y", "yes"}


def _cmd_run(args: argparse.Namespace) -> int:
    exp = _load(args.file)
    if exp is None:
        return EXIT_USAGE
    if not args.yes and not args.dry_run:
        if not sys.stdin.isatty():
            print("refusing to run without a terminal; pass --yes to confirm", file=sys.stderr)
            return EXIT_USAGE
        if not _confirm(exp, args.context, args.engine):
            print("cancelled", file=sys.stderr)
            return EXIT_USAGE
    try:
        engine = build_engine(args.context, args.engine)
    except EngineError as exc:
        print(f"engine error: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED

    with handle_sigterm():
        result = run_experiment(
            exp,
            engine,
            prober=build_prober(),
            dry_run=args.dry_run,
            context=args.context,
            expect=args.expect,
            started_by=args.started_by or os.environ.get("TREMOR_STARTED_BY") or None,
            sleep=_sleep,
            clock=_clock,
        )
    json_path, md_path = write_report(result, args.report_dir)
    print(f"{exp.metadata.name}: {result.status.value}, verdict {result.verdict.value}")
    if result.abort_reason:
        print(f"  abort:   {result.abort_reason}")
    if result.error:
        print(f"  error:   {result.error}")
    if result.restore is not None:
        print(f"  restore: {'ok' if result.restore.ok else 'FAILED'} ({result.restore.detail})")
    print(f"  report: {md_path}\n  json:   {json_path}")
    return EXIT_OK if _succeeded(result, args.expect) else EXIT_RUN_FAILED


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tremor", description=__doc__)
    parser.add_argument("--version", action="version", version=f"tremor {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="check an experiment file")
    validate.add_argument("file")
    validate.set_defaults(func=_cmd_validate)

    run = sub.add_parser("run", help="run an experiment and write a report")
    run.add_argument("file")
    run.add_argument("--context", help="kubeconfig context (default: current context)")
    run.add_argument(
        "--engine",
        choices=ENGINES,
        default="kubernetes",
        help="what injects the fault (default: %(default)s). chaos-mesh needs Chaos Mesh "
        "already installed in the cluster",
    )
    run.add_argument("--report-dir", default="tremor-reports", help="default: %(default)s")
    run.add_argument("--dry-run", action="store_true", help="select targets, change nothing")
    run.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    run.add_argument(
        "--expect",
        choices=["held", "aborted"],
        default="held",
        help="exit 0 when the hypothesis held (default), or when the run aborted "
        "and the blast radius was restored",
    )
    run.add_argument(
        "--started-by",
        help="who or what started the run, recorded in the report "
        "(default: $TREMOR_STARTED_BY, else not recorded)",
    )
    run.set_defaults(func=_cmd_run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
