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
  /** What the run found, in a sentence. */
  headline: string | null;
  hypothesis: string;
  selector: string;
  maxPods: number;
  /** The most the experiment may touch, in words. */
  limit: string;
  /** What the fault does beyond its type, such as the latency it adds. */
  effect: string | null;
  schedule: string | null;
  expect: string | null;
  abortCause: string | null;
  /** The UID of the cluster the run is grouped under. */
  cluster: string | null;
  fileHash: string | null;
  /** False if another tool injected the fault and Tremor watched. */
  enforced: boolean;
  readyBefore: number | null;
  restoreLimit: number | null;
  failedProbes: string[];
  deliveries: Delivery[];
}

/** One tool a run's result was sent to. */
export interface Delivery {
  to: string;
  what: string;
  delivered: boolean;
  text: string;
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
  cluster: string | null;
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
  label: string;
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
  cordonedNodes?: string[];
}

export interface Lane {
  name: string;
  expects: string;
  /** The most a measured value may be. Null if the probe only passes or fails. */
  limit: number | null;
  /** One for each of the probe's checks. */
  values: (number | null)[];
}

export interface Story {
  headline: string;
  events: StoryEvent[];
  phases: Phase[];
  totalSeconds: number;
  /** When a run that was cut short stopped. */
  stopped: { seconds: number; text: string } | null;
  lanes: Lane[];
  plan: { head: string; lines: string[] };
  limit: string;
  schedule: string | null;
  touched: string | null;
  /** What to run if the fault ledger still has this run's fault open. */
  recover: string | null;
  deliveries: Delivery[];
  /** The experiment as it ran, as YAML. */
  experiment: string;
}

/** The parts of report.json the page reads. The download has the rest. */
export interface Report {
  tremorVersion: string;
  runId?: string | null;
  /** Records from before Tremor kept it have none. */
  clusterUid?: string | null;
  fileHash?: string | null;
  lifecycleState?: string | null;
  experiment: { hypothesis: string; duration: number };
  injection?: { targets: string[]; dryRun?: boolean } | null;
  probeResults?: Check[];
  before?: Snapshot | null;
  after?: Snapshot | null;
  restore?: {
    ok: boolean;
    detail?: string;
    waitedSeconds?: number;
    manualActions?: string[];
  } | null;
}

export interface RunDetail {
  summary: Run;
  story: Story;
  sha256: string;
  report: Report;
}

const API = "./api/v1";

export async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  return (await (await ask(path, signal)).json()) as T;
}

/** A stored file as it is. */
export async function getText(path: string, signal?: AbortSignal): Promise<string> {
  return (await ask(path, signal)).text();
}

async function ask(path: string, signal?: AbortSignal): Promise<Response> {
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
  return answer;
}

/** Each part is encoded, so a name cannot reach another path. */
export const runPath = (id: string) => id.split("/").map(encodeURIComponent).join("/");

export const downloadUrl = (id: string, file: "report.json" | "report.md" | "report.pdf") =>
  `${API}/runs/${runPath(id)}/${file}`;
