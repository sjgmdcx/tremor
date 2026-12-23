import { afterEach, describe, expect, it, vi } from "vitest";
import { downloadUrl, get } from "./api";
import { run } from "./fixtures";
import { byExperiment, matches } from "./format";
import { suggest } from "./insights";
import { experimentHref, findingHref, parseRoute, runHref, runsHref } from "./routes";

afterEach(() => vi.unstubAllGlobals());

describe("routes", () => {
  it("round-trips a run and filters", () => {
    const id = "checkout/20261221T100000.000000Z";
    expect(parseRoute(runHref(id))).toEqual({ page: "run", id });
    const filters = { text: "shop & co", outcome: "refuted" };
    expect(parseRoute(runsHref(filters))).toEqual({ page: "runs", filters });
  });

  it("round-trips an experiment and a finding, on one cluster or on any", () => {
    const place = { name: "a b", cluster: "u-1" };
    expect(parseRoute(experimentHref(place))).toEqual({ page: "experiment", ...place });
    expect(parseRoute(experimentHref({ name: "x", cluster: null }))).toEqual({
      page: "experiment",
      name: "x",
      cluster: null,
    });
    expect(parseRoute(findingHref({ id: "f-1", cluster: "u-1" }))).toEqual({
      page: "finding",
      id: "f-1",
      cluster: "u-1",
    });
  });

  it("still opens the old link to the experiments view", () => {
    expect(parseRoute("#/runs?view=experiments").page).toBe("experiments");
  });

  it("shows the experiments for anything it does not know", () => {
    for (const hash of ["", "#", "#/", "#/nowhere"]) {
      expect(parseRoute(hash).page).toBe("experiments");
    }
  });

  it("cannot be led to another path by a name", () => {
    expect(downloadUrl("a?b/c#d", "report.pdf")).toBe("./api/v1/runs/a%3Fb/c%23d/report.pdf");
  });
});

describe("runs", () => {
  it("match every word, in any field", () => {
    const seen = run({ experiment: "Checkout", namespace: "shop" });
    expect(matches(seen, "")).toBe(true);
    expect(matches(seen, "check SHOP")).toBe(true);
    expect(matches(seen, "check billing")).toBe(false);
  });

  it("group by experiment, last ten oldest first, without dry runs", () => {
    const runs = Array.from({ length: 12 }, (_, day) =>
      run({ id: `checkout/${day}`, startedAt: `2026-12-${10 + day}T10:00:00Z` }),
    );
    const [row, ...others] = byExperiment([...runs, run({ dryRun: true, experiment: "dry" })]);
    expect(others.map((o) => [o.name, o.recent.length])).toEqual([["dry", 0]]);
    expect(row?.runs.length).toBe(12);
    expect(row?.latest.id).toBe("checkout/11");
    expect(row?.recent.map((r) => r.id)).toEqual(runs.slice(2).map((r) => r.id));
  });
});

describe("suggestions", () => {
  const NOW = Date.parse("2026-12-23T10:00:00Z");
  /** One run a day, the last of them yesterday. */
  const daily = (...changes: Parameters<typeof run>[0][]) =>
    changes.map((change, i) =>
      run({
        id: `checkout/${i}`,
        startedAt: new Date(NOW - (changes.length - i) * 86_400_000).toISOString(),
        ...change,
      }),
    );
  const rules = (runs: ReturnType<typeof run>[]) => suggest(runs, NOW).map((s) => s.rule);

  it("say where the limit is once it is found", () => {
    const held = Array.from({ length: 4 }, () => ({}));
    const broke = { maxPods: 2, outcome: "refuted" as const, failedProbes: ["p95"] };
    const [first] = suggest(daily(...held, broke, broke), NOW);
    expect(first?.rule).toBe("repeated-refutation");
    expect(first?.title).toBe("checkout holds at 1 pod and breaks at 2");
    expect(first?.why).toContain("It held 4 times at 1 pod");
    expect(first?.why).toContain("p95");
  });

  it("do not count pods when the size is a share of them", () => {
    const half = { percent: 50, maxPods: 10, limit: "50% of the pods, at most 10 pods" };
    const held = Array.from({ length: 5 }, () => ({}));
    const broke = { ...half, outcome: "refuted" as const };
    expect(suggest(daily(...held, broke, broke), NOW)[0]?.title).toBe(
      "checkout was refuted in its last 2 runs",
    );
    expect(rules(daily(...held.map(() => ({ ...half, maxPods: 1 }))))).toEqual([]);
  });

  it("raise the bar only while replicas are left to lose", () => {
    const held = Array.from({ length: 5 }, () => ({}));
    expect(rules(daily(...held))).toEqual(["raise-the-bar"]);
    expect(rules(daily(...held.map(() => ({ readyBefore: 2 }))))).toEqual([]);
    expect(rules(daily(...held.map(() => ({ faultType: "node-drain" }))))).toEqual([]);
  });

  it("name an experiment that never gets past its first check", () => {
    const stuck = { status: "not-steady", outcome: "inconclusive" } as const;
    expect(rules(daily(stuck, stuck, stuck))).toEqual(["blocked"]);
    expect(rules(daily({}, stuck, stuck))).toEqual([]);
  });

  it("notice a restore that keeps getting slower", () => {
    const slower = Array.from({ length: 9 }, (_, i) => ({ restoreSeconds: 10 + 3 * i, readyBefore: 1 }));
    expect(rules(daily(...slower))).toEqual(["restore-drift"]);
  });

  it("notice an experiment nobody has run for a month", () => {
    expect(rules([run({ startedAt: "2026-11-01T10:00:00Z" })])).toEqual(["stale"]);
  });

  it("never mix two clusters or count a dry run", () => {
    const refuted = { outcome: "refuted" } as const;
    expect(rules(daily({ ...refuted, cluster: "a" }, { ...refuted, cluster: "b" }))).toEqual([]);
    expect(rules(daily(refuted, { dryRun: true, outcome: "dry-run" }))).toEqual([]);
  });

  it("leave alone an experiment that is meant to abort", () => {
    const expected = { outcome: "expected", expect: "aborted" } as const;
    expect(rules(daily(...Array.from({ length: 6 }, () => expected)))).toEqual([]);
  });
});

describe("get", () => {
  it("passes on the reason the server gives", async () => {
    const answer = new Response('{"error": "the bucket refused the request"}', { status: 502 });
    vi.stubGlobal("fetch", async () => answer);
    await expect(get("runs")).rejects.toThrow("the bucket refused the request");
  });

  it("says what to check when nothing answers", async () => {
    vi.stubGlobal("fetch", async () => Promise.reject(new TypeError("Failed to fetch")));
    await expect(get("runs")).rejects.toThrow("port-forward");
  });
});
