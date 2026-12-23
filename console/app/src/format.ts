import type { Outcome, Run } from "./api";

export const OUTCOMES: Record<Outcome, string> = {
  held: "Held",
  refuted: "Refuted",
  expected: "Aborted, as expected",
  inconclusive: "Inconclusive",
  refused: "Refused",
  "dry-run": "Dry run",
  "in-progress": "Not finished",
};

const FINDINGS: Record<string, { title: string; meaning: string }> = {
  refuted: { title: "Hypothesis refuted", meaning: "A probe failed more than the experiment allows." },
  repeated_refutation: {
    title: "Refuted again and again",
    meaning: "The same experiment keeps failing, so the weakness is still there.",
  },
  abort_tripped: {
    title: "Abort condition tripped",
    meaning: "Tremor had to stop the fault before its planned end.",
  },
  restore_slow: {
    title: "Slow to restore",
    meaning: "The blast radius took longer than expected to get back.",
  },
  restore_failed: {
    title: "Not restored",
    meaning: "The blast radius was not back when Tremor stopped waiting.",
  },
  single_replica: {
    title: "Single replica",
    meaning: "Only one replica ran, so losing it is an outage.",
  },
};

export function describeFinding(kind: string): { title: string; meaning: string } {
  return FINDINGS[kind] ?? { title: kind.replaceAll("_", " "), meaning: "" };
}

export function when(stamp: string): string {
  const at = new Date(stamp);
  if (Number.isNaN(at.getTime())) return stamp;
  return at.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export const seconds = (value: number | null) =>
  value === null ? "-" : `${Math.round(value * 10) / 10}s`;

export function matches(run: Run, text: string): boolean {
  const seen = [run.experiment, run.namespace, run.faultType, run.context, run.approvedBy];
  return text
    .toLowerCase()
    .split(/\s+/)
    .every((word) => seen.some((value) => value?.toLowerCase().includes(word)));
}

export interface ExperimentRow {
  name: string;
  latest: Run;
  count: number;
  /** Oldest first, at most ten. */
  recent: Run[];
}

/** Dry runs are left out: they say nothing about the workload. */
export function byExperiment(runs: Run[]): ExperimentRow[] {
  const groups = new Map<string, Run[]>();
  for (const run of runs) {
    if (run.dryRun) continue;
    const group = groups.get(run.experiment);
    if (group) group.push(run);
    else groups.set(run.experiment, [run]);
  }
  return [...groups].map(([name, group]) => {
    const newest = [...group].sort((a, b) => b.startedAt.localeCompare(a.startedAt));
    return {
      name,
      latest: newest[0] as Run,
      count: group.length,
      recent: newest.slice(0, 10).reverse(),
    };
  });
}
