"""Command line: ``tremor validate FILE`` and ``tremor run FILE``."""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence

from pydantic import ValidationError

from tremor import __version__
from tremor.engines.base import Engine, EngineError
from tremor.probes import ProbeEvaluator, Prober
from tremor.report import write_report
from tremor.runner import RunResult, RunStatus, Verdict, run_experiment
from tremor.schema import Experiment, ExperimentLoadError, load_experiment

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_USAGE = 2

_sleep = time.sleep
_clock = time.monotonic


def build_engine(context: str | None) -> Engine:
    from tremor.engines.kubernetes import KubernetesEngine

    return KubernetesEngine.from_kubeconfig(context=context)


def build_prober() -> ProbeEvaluator:
    return Prober()


def _succeeded(result: RunResult, expect: str) -> bool:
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


def _confirm(exp: Experiment, context: str | None) -> bool:
    br = exp.blast_radius
    print(
        f"About to run {exp.metadata.name!r}: {exp.fault.type} on up to {br.max_pods} pod(s) "
        f"matching {br.label_selector!r} in namespace {br.namespace!r}, "
        f"context {context or '(current)'}.\n"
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
        if not _confirm(exp, args.context):
            print("cancelled", file=sys.stderr)
            return EXIT_USAGE
    try:
        engine = build_engine(args.context)
    except EngineError as exc:
        print(f"engine error: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED

    result = run_experiment(
        exp, engine, prober=build_prober(), dry_run=args.dry_run, sleep=_sleep, clock=_clock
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
    run.set_defaults(func=_cmd_run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    code: int = args.func(args)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
