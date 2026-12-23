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

export const FINDINGS: Record<string, { title: string; meaning: string }> = {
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

const SYMPTOMS: Record<string, string> = {
  not_steady: "Steady state failed",
  probe_http_status: "Error responses",
  probe_timeout: "Probe timed out",
  probe_connection_error: "Connection failed",
  probe_invalid_result: "Unreadable result",
  prometheus_threshold: "Threshold breached",
  kubernetes_threshold: "Kubernetes threshold breached",
  abort_tripped: "Abort tripped",
  restore_slow: "Slow restore",
  restore_failed: "Restore failed",
  single_replica: "Single replica",
};

export const symptom = (name: string) => SYMPTOMS[name] ?? name.replaceAll("_", " ");

export const plural = (count: number, noun: string) => `${count} ${noun}${count === 1 ? "" : "s"}`;

/** The first part of a UID is enough to tell a few clusters apart. */
export const shortUid = (uid: string) => uid.split("-")[0] as string;

/** An approval names one exact version of the file, by its hash. */
export const shortHash = (hash: string) => hash.replace(/^sha256:/, "").slice(0, 7);

const DAY = 86_400_000;

export function ago(stamp: string, now = Date.now()): string {
  const minutes = Math.max(0, now - Date.parse(stamp)) / 60_000;
  if (Number.isNaN(minutes)) return "";
  if (minutes < 2) return "just now";
  if (minutes < 90) return `${Math.round(minutes)} minutes ago`;
  if (minutes < 36 * 60) return `${Math.round(minutes / 60)} hours ago`;
  return `${Math.round(minutes / 60 / 24)} days ago`;
}

export const daysSince = (stamp: string, now: number) => (now - Date.parse(stamp)) / DAY;

export function when(stamp: string): string {
  const at = new Date(stamp);
  if (Number.isNaN(at.getTime())) return stamp;
  return at.toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    // Most runs are recent, and a table has little room.
    ...(at.getFullYear() !== new Date().getFullYear() && { year: "numeric" }),
    hour: "2-digit",
    minute: "2-digit",
  });
}

export const seconds = (value: number | null) =>
  value === null ? "-" : `${Math.round(value * 10) / 10}s`;

export function matches(run: Run, text: string): boolean {
  const seen = [
    run.experiment,
    run.namespace,
    run.faultType,
    run.effect,
    run.context,
    run.cluster,
    run.approvedBy,
    run.status,
  ];
  return text
    .toLowerCase()
    .split(/\s+/)
    .every((word) => seen.some((value) => value?.toLowerCase().includes(word)));
}

export interface ExperimentRow {
  key: string;
  name: string;
  cluster: string | null;
  latest: Run;
  /** Newest first, dry runs too. */
  runs: Run[];
  /** The last ten that were not dry runs, oldest first. */
  recent: Run[];
}

const newestFirst = (a: Run, b: Run) => Date.parse(b.startedAt) - Date.parse(a.startedAt);

/** One row for each experiment on each cluster. */
export function byExperiment(runs: Run[]): ExperimentRow[] {
  const groups = new Map<string, Run[]>();
  for (const run of runs) {
    const key = `${run.experiment} ${run.cluster ?? ""}`;
    const group = groups.get(key);
    if (group) group.push(run);
    else groups.set(key, [run]);
  }
  return [...groups].map(([key, group]) => {
    const newest = [...group].sort(newestFirst);
    const latest = newest[0] as Run;
    return {
      key,
      name: latest.experiment,
      cluster: latest.cluster,
      latest,
      runs: newest,
      // A dry run says nothing about the workload.
      recent: newest
        .filter((run) => !run.dryRun)
        .slice(0, 10)
        .reverse(),
    };
  });
}

/** The run tested the hypothesis, whichever way it went. */
export const decided = (run: Run) => ["held", "refuted", "expected"].includes(run.outcome);

/** Experiments whose last completed run was refuted, the newest first. */
export function needAttention(rows: ExperimentRow[]): Run[] {
  return rows
    .map((row) => row.runs.find(decided))
    .filter((run) => run !== undefined)
    .filter((run) => run.outcome === "refuted" && run.expect !== "aborted")
    .sort(newestFirst);
}

/** True if a run list has more than one cluster, so a page has to say which. */
export const manyClusters = (runs: Run[]) =>
  new Set(runs.map((run) => run.cluster ?? run.context)).size > 1;
