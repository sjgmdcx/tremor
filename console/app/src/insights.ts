/**
 * What to do next, worked out from the run history by fixed rules.
 *
 * Every number below is a judgement, not a measurement. There is no real run history to
 * tune them against yet.
 */
import type { Run } from "./api";
import { byExperiment, daysSince, decided, type ExperimentRow, plural } from "./format";

const BLOCKED_RUNS = 3;
const HELD_RUNS = 5;
const DRIFT_RUNS = 8;
const DRIFT_RATIO = 1.25;
const STALE_DAYS = 30;
/** Below this many completed runs a pattern is an early signal and no more. */
const ENOUGH_RUNS = 5;
/** Tremor's own ceiling on blastRadius.maxPods. */
const MAX_PODS = 10;

export type Rule = "repeated-refutation" | "blocked" | "raise-the-bar" | "stale" | "restore-drift";

export const WHY: Record<Rule, string> = {
  "repeated-refutation": "The last 2 completed runs of an experiment were refuted.",
  blocked: "The last 3 runs of an experiment failed a probe before the fault.",
  "raise-the-bar":
    "An experiment held 5 or more times in a row at one size, and enough replicas are left to try one more.",
  stale: "The last completed run of an experiment is over 30 days old.",
  "restore-drift":
    "Restore took longer in most of the last runs, and the latest is well above the median.",
};

export type Kind = "Fix first" | "Blocked" | "Raise the bar" | "Stale" | "Early signal";
const ORDER: Kind[] = ["Fix first", "Blocked", "Raise the bar", "Stale", "Early signal"];

export interface Suggestion {
  id: string;
  rule: Rule;
  kind: Kind;
  title: string;
  why: string;
  basis: string;
  row: ExperimentRow;
}

/** Faults whose size is a number of pods. */
const byPods = (run: Run) =>
  /^(pod-|container-|network-)/.test(run.faultType) &&
  run.limit.includes("pod") &&
  run.percent === null;

function refuted(row: ExperimentRow, done: Run[]): Omit<Suggestion, "row"> | null {
  const [last, before] = done;
  if (!last || last.outcome !== "refuted" || before?.outcome !== "refuted") return null;
  const smaller = done.filter(
    (run) =>
      run.outcome === "held" &&
      run.faultType === last.faultType &&
      run.percent === null &&
      run.maxPods < last.maxPods,
  );
  const held = byPods(last) ? Math.max(0, ...smaller.map((run) => run.maxPods)) : 0;
  const times = smaller.filter((run) => run.maxPods === held).length;
  const probes = last.failedProbes.join(", ");
  const on = probes ? `, the last time on ${probes}` : "";
  return {
    id: `repeated-refutation:${row.key}`,
    rule: "repeated-refutation",
    kind: done.length < ENOUGH_RUNS ? "Early signal" : "Fix first",
    basis: `Based on ${plural(done.length, "run")}`,
    title: held
      ? `${row.name} holds at ${plural(held, "pod")} and breaks at ${last.maxPods}`
      : `${row.name} was refuted in its last 2 runs`,
    why: held
      ? `It held ${plural(times, "time")} at ${plural(held, "pod")} and was refuted at ${last.maxPods}${on}. The limit is found. Fix the capacity, then run it again at ${last.maxPods}.`
      : `Both runs were refuted${on}. Fix the workload before spending more runs.`,
  };
}

function blocked(row: ExperimentRow, all: Run[]): Omit<Suggestion, "row"> | null {
  const last = all.slice(0, BLOCKED_RUNS);
  if (last.length < BLOCKED_RUNS || !last.every((run) => run.status === "not-steady")) return null;
  return {
    id: `blocked:${row.key}`,
    rule: "blocked",
    kind: "Blocked",
    basis: `${BLOCKED_RUNS} of the last ${BLOCKED_RUNS} attempts`,
    title: `${row.name} never got past its first check`,
    why: `The last ${BLOCKED_RUNS} runs stopped as not steady, so the fault was never injected. Fix the probe or the service before spending more runs.`,
  };
}

function raise(row: ExperimentRow, done: Run[]): Omit<Suggestion, "row"> | null {
  const last = done[0];
  if (!last || !byPods(last)) return null;
  const other = done.findIndex(
    (run) =>
      run.outcome !== "held" ||
      run.maxPods !== last.maxPods ||
      run.percent !== last.percent ||
      run.faultType !== last.faultType ||
      run.effect !== last.effect,
  );
  const streak = done.slice(0, other === -1 ? done.length : other);
  const next = last.maxPods + 1;
  if (streak.length < HELD_RUNS || next >= (last.readyBefore ?? 0) || next > MAX_PODS) return null;
  const times = streak.map((run) => run.restoreSeconds).filter((time) => time !== null);
  const range = times.length
    ? `Restore took ${Math.min(...times)}s to ${Math.max(...times)}s. `
    : "";
  return {
    id: `raise-the-bar:${row.key}:${last.maxPods}`,
    rule: "raise-the-bar",
    kind: "Raise the bar",
    basis: `Based on ${streak.length} held runs in a row`,
    title: `${row.name} has held ${streak.length} times at ${plural(last.maxPods, "pod")}. Try ${next}`,
    why: `${range}With ${last.readyBefore} ready pods, ${next} may well be refuted, which is the point of raising the bar.`,
  };
}

function drift(row: ExperimentRow, done: Run[]): Omit<Suggestion, "row"> | null {
  const times = done
    .filter((run) => run.restoreOk && run.restoreSeconds !== null)
    .map((run) => run.restoreSeconds as number)
    .slice(0, DRIFT_RUNS + 1)
    .reverse();
  if (times.length < DRIFT_RUNS) return null;
  const rises = times.slice(1).filter((time, i) => time > (times[i] as number)).length;
  const sorted = times.slice(-DRIFT_RUNS).sort((a, b) => a - b);
  const middle = DRIFT_RUNS / 2;
  const median = ((sorted[middle - 1] as number) + (sorted[middle] as number)) / 2;
  const latest = times[times.length - 1] as number;
  if (rises < times.length - 3 || latest < median * DRIFT_RATIO) return null;
  const limit = done[0]?.restoreLimit;
  return {
    id: `restore-drift:${row.key}`,
    rule: "restore-drift",
    kind: "Early signal",
    basis: `Low confidence, ${times.length} runs`,
    title: `Restore time for ${row.name} rose from ${times[0]}s to ${latest}s`,
    why: `Up in ${rises} of the last ${times.length - 1} runs, and the latest is ${Math.round((latest / median - 1) * 100)}% above the median of ${median}s.${limit ? ` The limit is ${limit}s.` : ""} Worth watching, not acting on yet.`,
  };
}

function stale(row: ExperimentRow, done: Run[], now: number): Omit<Suggestion, "row"> | null {
  const days = done[0] ? Math.round(daysSince(done[0].startedAt, now)) : 0;
  if (days <= STALE_DAYS) return null;
  return {
    id: `stale:${row.key}`,
    rule: "stale",
    kind: "Stale",
    basis: `Last completed run ${days} days ago`,
    title: `${row.name} has not completed a run in over ${STALE_DAYS} days`,
    why: "Results this old say little about the workload today.",
  };
}

export function suggest(runs: Run[], now = Date.now()): Suggestion[] {
  const found = byExperiment(runs).flatMap((row) => {
    // Tremor did not choose the size of a fault it only watched.
    const all = row.runs.filter((run) => !run.dryRun && run.enforced);
    const done = all.filter(decided);
    // An experiment that is meant to abort has no bar to raise and nothing to fix.
    const meant = row.latest.expect === "aborted";
    return [
      blocked(row, all),
      ...(meant ? [] : [refuted(row, done), raise(row, done), drift(row, done)]),
      stale(row, done, now),
    ]
      .filter((hit) => hit !== null)
      .map((hit) => ({ ...hit, row }));
  });
  return found.sort((a, b) => ORDER.indexOf(a.kind) - ORDER.indexOf(b.kind));
}
