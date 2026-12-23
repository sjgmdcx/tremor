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
  /** The share of the pods to hit. Null if the size is a number of pods. */
  percent: number | null;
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
  /** Empty when approvedBy is only a name somebody typed. */
  approvalSignatures?: { approver: string; method: "ssh" | "console"; keyFingerprint: string }[];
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

export interface Me {
  /** False when the console is reached by port-forward and asks nobody who they are. */
  signIn: boolean;
  user: string | null;
  /** Their name among the approvers, if they are one. */
  approver: string | null;
  approvals: boolean;
}

export interface ApprovalItem {
  name: string;
  yaml: string;
  specHash: string | null;
  state: "invalid" | "unapproved" | "needs-second" | "approved";
  canApprove: boolean;
  signedBy: string[];
  phase: string | null;
  message: string | null;
  schedule: string | null;
  problem: string | null;
  hypothesis: string;
  faultType: string;
  target: string;
}

export interface ApprovalList {
  namespace: string;
  fourEyes: boolean;
  experiments: ApprovalItem[];
}

const API = "./api/v1";
export const LOGIN = "./auth/login";
/** Sent to the window when the server no longer knows who this is. */
export const SIGNED_OUT = "tremor-signed-out";

async function ask(url: string, options: RequestInit): Promise<Response> {
  let answer: Response;
  try {
    answer = await fetch(url, options);
  } catch (problem) {
    if (options.signal?.aborted) throw problem;
    throw new Error("The console server did not answer. Is it, or the port-forward, still running?");
  }
  if (!answer.ok) {
    if (answer.status === 401) window.dispatchEvent(new Event(SIGNED_OUT));
    const body: { error?: string } = await answer.json().catch(() => ({}));
    throw new Error(body.error ?? `The console server answered ${answer.status}`);
  }
  return answer;
}

const read = (path: string, signal?: AbortSignal) =>
  ask(`${API}/${path}`, { signal: signal ?? null });

export async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  return (await (await read(path, signal)).json()) as T;
}

/** A stored file as it is. */
export async function getText(path: string, signal?: AbortSignal): Promise<string> {
  return (await read(path, signal)).text();
}

const post = (url: string, body: unknown) =>
  ask(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

export const approve = (experiment: string, specHash: string, note: string) =>
  post(`${API}/approvals`, { experiment, specHash, note: note || null });

export async function signOut(): Promise<void> {
  await post("./auth/logout", {});
  window.dispatchEvent(new Event(SIGNED_OUT));
}

/** Each part is encoded, so a name cannot reach another path. */
export const runPath = (id: string) => id.split("/").map(encodeURIComponent).join("/");

export const downloadUrl = (id: string, file: "report.json" | "report.md" | "report.pdf") =>
  `${API}/runs/${runPath(id)}/${file}`;
