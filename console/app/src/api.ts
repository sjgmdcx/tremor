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
  /** Empty when approvedBy is only a name somebody typed. */
  approvalSignatures?: { approver: string; method: "ssh" | "console"; keyFingerprint: string }[];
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

async function ask<T>(url: string, options: RequestInit): Promise<T> {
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
  return (await answer.json()) as T;
}

export const get = <T,>(path: string, signal?: AbortSignal) =>
  ask<T>(`${API}/${path}`, { signal: signal ?? null });

const post = <T,>(url: string, body: unknown) =>
  ask<T>(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

export const approve = (experiment: string, specHash: string, note: string) =>
  post<{ approval: string }>(`${API}/approvals`, { experiment, specHash, note: note || null });

export async function signOut(): Promise<void> {
  await post("./auth/logout", {});
  window.dispatchEvent(new Event(SIGNED_OUT));
}

/** Each part is encoded, so a name cannot reach another path. */
export const runPath = (id: string) => id.split("/").map(encodeURIComponent).join("/");

export const downloadUrl = (id: string, file: "report.json" | "report.md" | "report.pdf") =>
  `${API}/runs/${runPath(id)}/${file}`;
