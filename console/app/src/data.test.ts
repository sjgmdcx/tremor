import { afterEach, describe, expect, it, vi } from "vitest";
import { downloadUrl, get } from "./api";
import { run } from "./fixtures";
import { byExperiment, matches } from "./format";
import { parseRoute, runHref, runsHref } from "./routes";

afterEach(() => vi.unstubAllGlobals());

describe("routes", () => {
  it("round-trips a run and filters", () => {
    const id = "checkout/20261221T100000.000000Z";
    expect(parseRoute(runHref(id))).toEqual({ page: "run", id });
    const filters = { text: "shop & co", outcome: "refuted", view: "experiments" } as const;
    expect(parseRoute(runsHref(filters))).toEqual({ page: "runs", filters });
  });

  it("shows the runs for anything it does not know", () => {
    for (const hash of ["", "#", "#/", "#/nowhere", "#/runs/%E0%A4%A"]) {
      expect(parseRoute(hash).page).toBe("runs");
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
    const [row, ...others] = byExperiment([run({ dryRun: true, experiment: "dry" }), ...runs]);
    expect(others).toEqual([]);
    expect(row?.count).toBe(12);
    expect(row?.latest.id).toBe("checkout/11");
    expect(row?.recent.map((r) => r.id)).toEqual(runs.slice(2).map((r) => r.id));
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
