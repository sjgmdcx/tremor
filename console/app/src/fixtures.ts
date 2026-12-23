/** Answers from the server for the tests. */
import type { ApprovalItem, ApprovalList, FindingList, Me, Run, RunDetail, RunList } from "./api";

export function run(changes: Partial<Run> = {}): Run {
  return {
    id: "checkout/20261221T100000.000000Z",
    experiment: "checkout",
    startedAt: "2026-12-21T10:00:00Z",
    finishedAt: "2026-12-21T10:00:30Z",
    outcome: "held",
    verdict: "held",
    status: "completed",
    dryRun: false,
    context: "in-cluster",
    engine: "kubernetes",
    faultType: "pod-delete",
    namespace: "shop",
    targets: 1,
    restoreOk: true,
    restoreSeconds: 8.5,
    symptoms: [],
    startedBy: null,
    approvedBy: "alice",
    headline: "The hypothesis held. The blast radius was back in 8.5s",
    hypothesis: "One pod can go",
    selector: "app=web",
    maxPods: 1,
    percent: null,
    limit: "at most 1 pod",
    effect: null,
    schedule: null,
    expect: null,
    abortCause: null,
    cluster: null,
    fileHash: "6f3016b0c0ffee",
    enforced: true,
    readyBefore: 4,
    restoreLimit: 120,
    failedProbes: [],
    deliveries: [],
    ...changes,
  };
}

export function runList(runs: Run[], changes: Partial<RunList> = {}): RunList {
  return {
    version: "0.0.1",
    source: { kind: "directory", location: "/reports" },
    runs,
    skipped: [],
    notShown: 0,
    error: null,
    ...changes,
  };
}

export const findings: FindingList = {
  findings: [
    {
      id: "f-1",
      kind: "refuted",
      experiment: "cart",
      context: "in-cluster",
      occurrences: 3,
      firstSeen: "2026-12-20T10:00:00Z",
      lastSeen: "2026-12-21T10:00:00Z",
      latestReport: "cart/20261221T100000.000000Z",
      cluster: null,
    },
  ],
  error: null,
};

export function detail(changes: Partial<RunDetail> = {}): RunDetail {
  return {
    summary: run({ outcome: "refuted", restoreOk: false }),
    story: {
      headline: "web failed 2 checks in a row, so Tremor stopped the run",
      events: [
        { seconds: 1, kind: "fault", text: "Deleted web-1" },
        { seconds: 2, kind: "failure", text: "web failed 2 checks in a row: HTTP 503" },
      ],
      phases: [
        { name: "Before", label: "Before", start: 0, end: 1 },
        { name: "Fault", label: "Fault: pod-delete on 1 target", start: 1, end: 10 },
      ],
      totalSeconds: 10,
      stopped: { seconds: 4, text: "Abort" },
      lanes: [{ name: "web", expects: "HTTP, expect 200", limit: null, values: [null, null, null] }],
      plan: {
        head: "Deletes up to 1 pod matching app=web in namespace shop.",
        lines: ["Holds the fault for 20s, checking probes every 2s."],
      },
      limit: "at most 1 pod",
      schedule: null,
      touched: null,
      recover: null,
      deliveries: [],
      experiment: "metadata:\n  name: checkout\nblastRadius:\n  namespace: shop\nduration: 20\n",
    },
    sha256: "ab".repeat(32),
    report: {
      tremorVersion: "0.0.1",
      clusterUid: "1b2c3d4e-uid",
      experiment: {
        hypothesis: "<b>One pod</b> can go",
        duration: 20,
      },
      probeResults: [
        { name: "web", phase: "before", ok: true, detail: "HTTP 200", elapsedSeconds: 0.1 },
        { name: "web", phase: "during", ok: false, detail: "HTTP 503", elapsedSeconds: 2 },
        { name: "web", phase: "during", ok: false, detail: "HTTP 503", elapsedSeconds: 4 },
      ],
      before: { pods: ["web-1"], ready: ["web-1"] },
      after: null,
      restore: { ok: false, manualActions: ["kubectl -n shop rollout undo deploy/web"] },
    },
    ...changes,
  };
}

export const alice: Me = { signIn: true, user: "alice@example.com", approver: "alice", approvals: true };

export function approvals(changes: Partial<ApprovalItem> = {}): ApprovalList {
  return {
    namespace: "tremor-system",
    fourEyes: true,
    experiments: [
      {
        name: "checkout",
        yaml: "hypothesis: <b>One pod</b> can go\nduration: 30s\n",
        specHash: "sha256:abc",
        state: "unapproved",
        canApprove: true,
        signedBy: [],
        phase: null,
        message: null,
        schedule: null,
        problem: null,
        hypothesis: "One pod can go",
        faultType: "pod-delete",
        target: "shop",
        ...changes,
      },
    ],
  };
}
