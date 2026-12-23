/** What the console server answers. See src/tremor/console/server.py. */

export type Outcome =
  | "held"
  | "refuted"
  | "expected"
  | "inconclusive"
  | "refused"
  | "dry-run"
  | "in-progress";

export interface Run {
  id: string;
  experiment: string;
  startedAt: string;
  finishedAt: string;
  outcome: Outcome;
  verdict: string;
  status: string;
  dryRun: boolean;
  context: string | null;
  engine: string;
  faultType: string;
  namespace: string;
  targets: number;
  restoreOk: boolean | null;
  restoreSeconds: number | null;
  symptoms: string[];
  startedBy: string | null;
  approvedBy: string | null;
}

export interface RunList {
  version: string;
  source: { kind: "directory" | "bucket"; location: string };
  runs: Run[];
  skipped: { id: string; reason: string }[];
  notShown: number;
  error: string | null;
}

export interface Finding {
  id: string;
  kind: string;
  experiment: string;
  context: string | null;
  occurrences: number;
  firstSeen: string;
  lastSeen: string;
  latestReport: string;
}

export interface FindingList {
  findings: Finding[];
  error: string | null;
}

export interface Check {
  name: string;
  phase: "before" | "during" | "after";
  ok: boolean;
  detail: string;
  elapsedSeconds: number;
}

export interface Phase {
  name: "Before" | "Fault" | "Restore" | "After";
  start: number;
  end: number;
}

export interface StoryEvent {
  seconds: number;
  kind: "check" | "fault" | "failure" | "abort" | "restore";
  text: string;
}

export interface Snapshot {
  pods?: string[];
  ready?: string[];
  nodes?: string[];
  readyNodes?: string[];
}

/** The parts of report.json the page reads. The download has the rest. */
export interface Report {
  tremorVersion: string;
  runId?: string | null;
  /** Records from before Tremor kept it have none. */
  clusterUid?: string | null;
  fileHash?: string | null;
  blastRadiusEnforced?: boolean;
  experiment: {
    hypothesis: string;
    duration: number;
    steadyState?: { probes?: { name: string; type: string; toleratedFailures?: number }[] };
    blastRadius: { labelSelector: string; maxPods?: number };
    nodes?: { names?: string[] } | null;
  };
  probeResults?: Check[];
  before?: Snapshot | null;
  after?: Snapshot | null;
  restore?: { ok: boolean; manualActions?: string[] } | null;
}

export interface RunDetail {
  summary: Run;
  story: { headline: string; events: StoryEvent[]; phases: Phase[]; totalSeconds: number };
  sha256: string;
  report: Report;
}

const API = "./api/v1";

export async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  let answer: Response;
  try {
    answer = await fetch(`${API}/${path}`, { signal: signal ?? null });
  } catch (problem) {
    if (signal?.aborted) throw problem;
    throw new Error("The console server did not answer. Is the port-forward still running?");
  }
  if (!answer.ok) {
    const body: { error?: string } = await answer.json().catch(() => ({}));
    throw new Error(body.error ?? `The console server answered ${answer.status}`);
  }
  return (await answer.json()) as T;
}

/** Each part is encoded, so a name cannot reach another path. */
export const runPath = (id: string) => id.split("/").map(encodeURIComponent).join("/");

export const downloadUrl = (id: string, file: "report.json" | "report.md" | "report.pdf") =>
  `${API}/runs/${runPath(id)}/${file}`;
