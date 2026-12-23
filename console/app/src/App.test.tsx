import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { App } from "./App";
import { detail, findings, run, runList } from "./fixtures";

const id = "checkout/20261221T100000.000000Z";

/** Answers by path under /api/v1/. Anything else is a 404. */
function serve(answers: Record<string, unknown>) {
  vi.stubGlobal("fetch", async (url: string) => {
    const path = url.replace("./api/v1/", "");
    return path in answers
      ? new Response(JSON.stringify(answers[path]))
      : new Response('{"error": "not found"}', { status: 404 });
  });
}

function open(hash: string) {
  window.location.hash = hash;
  render(<App nonce="n" />);
}

beforeEach(() => {
  // As Chromium does now: a promise, not undefined.
  vi.stubGlobal("scrollTo", () => Promise.resolve());
  window.localStorage.clear();
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("lists runs and filters them by text and outcome", async () => {
  const cart = run({ id: "cart/1", experiment: "cart", outcome: "refuted" });
  serve({ runs: runList([run(), cart]) });
  open("#/runs");
  const link = await screen.findByRole("link", { name: "checkout" });
  const row = link.closest("tr") as HTMLElement;
  expect(within(row).getAllByRole("link")[0]?.getAttribute("href")).toBe(`#/runs/${id}`);
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "cart" } });
  await waitFor(() => expect(screen.queryByRole("link", { name: "checkout" })).toBeNull());
  expect(screen.getByRole("link", { name: "cart" })).toBeTruthy();
  expect(window.location.hash).toBe("#/runs?q=cart");
});

it("shows what it could not read, and what it left out", async () => {
  const skipped = [{ id: "old/1", reason: "schemaVersion 99 is not one this console knows" }];
  serve({ runs: runList([run()], { skipped, notShown: 40, error: "the bucket timed out" }) });
  open("#/runs");
  expect(await screen.findByText(/the bucket timed out/)).toBeTruthy();
  expect(screen.getByText(/40 older runs/)).toBeTruthy();
  expect(screen.getByText(/schemaVersion 99/)).toBeTruthy();
  expect(screen.getByRole("link", { name: "old" }).getAttribute("href")).toBe("#/runs/old/1");
});

it("says how to get a first run", async () => {
  serve({ runs: runList([]) });
  open("#/runs");
  expect(await screen.findByText(/No runs yet/)).toBeTruthy();
});

it("opens on the experiments, with the one to look at first", async () => {
  const refuted = run({ id: "cart/2", experiment: "cart", outcome: "refuted", headline: "p95 failed" });
  serve({ runs: runList([run(), run({ id: "checkout/2", outcome: "refuted", startedAt: "2026-12-01T10:00:00Z" }), refuted]) });
  open("");
  expect(await screen.findByRole("heading", { level: 1, name: "Experiments" })).toBeTruthy();
  expect(await screen.findByRole("img", { name: /1 held, 1 refuted/ })).toBeTruthy();
  expect(screen.getByText("cart was refuted in its last run")).toBeTruthy();
  expect(screen.getByRole("link", { name: "View run" }).getAttribute("href")).toBe("#/runs/cart/2");
  expect(screen.getByRole("link", { name: "cart" }).getAttribute("href")).toBe("#/experiments/cart");
});

it("does not call an expected abort a problem", async () => {
  serve({ runs: runList([run({ outcome: "refuted", expect: "aborted" })]) });
  open("#/experiments");
  expect(await screen.findByText("Expected to abort")).toBeTruthy();
  expect(screen.queryByText(/was refuted in its last run/)).toBeNull();
});

it("tells apart one experiment on two clusters", async () => {
  const there = run({ id: "checkout/2", cluster: "bbbb-2", outcome: "refuted" });
  serve({ runs: runList([run({ cluster: "aaaa-1" }), there]) });
  open("#/experiments");
  const links = await screen.findAllByRole("link", { name: "checkout" });
  expect(links.map((l) => l.getAttribute("href")).sort()).toEqual([
    "#/experiments/checkout?cluster=aaaa-1",
    "#/experiments/checkout?cluster=bbbb-2",
  ]);
});

it("shows an experiment as it last ran, with its history", async () => {
  serve({ runs: runList([run()]), [`runs/${id}`]: detail() });
  open("#/experiments/checkout");
  expect(await screen.findByText("Deletes up to 1 pod matching app=web in namespace shop.")).toBeTruthy();
  expect(screen.getByText(/namespace: shop/)).toBeTruthy();
  expect(screen.getByRole("table")).toBeTruthy();
});

it("suggests what to do next from the runs, and forgets a dismissed suggestion", async () => {
  const twice = [1, 2].map((n) =>
    run({ id: `cart/${n}`, experiment: "cart", outcome: "refuted", startedAt: `2026-12-2${n}T10:00:00Z` }),
  );
  serve({ runs: runList(twice) });
  open("#/insights");
  expect(await screen.findByText("cart was refuted in its last 2 runs")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Dismiss for 30 days/ }));
  expect(await screen.findByText(/Nothing to suggest/)).toBeTruthy();
});

it("shows which tools each run reached", async () => {
  const deliveries = [
    { to: "PagerDuty", what: "alert, trigger", delivered: false, text: "Not delivered after 3 attempts, HTTP 503" },
  ];
  serve({ runs: runList([run({ deliveries })]) });
  open("#/events");
  expect(await screen.findByText(/Not delivered after 3 attempts/)).toBeTruthy();
  expect(screen.getByText("PagerDuty")).toBeTruthy();
});

it("shows a run as text, with its evidence and downloads", async () => {
  serve({ [`runs/${id}`]: detail() });
  open(`#/runs/${id}`);
  expect(await screen.findByRole("heading", { level: 1, name: /Tremor stopped the run/ })).toBeTruthy();
  // The report is data: markup in it is never markup in the page.
  expect(screen.getByText(/<b>One pod<\/b> can go/)).toBeTruthy();
  expect(screen.getByText("kubectl -n shop rollout undo deploy/web")).toBeTruthy();
  expect(screen.getByRole("img", { name: /web: 3 checks, 2 failed/ })).toBeTruthy();
  expect(screen.getByText("1b2c3d4e-uid")).toBeTruthy();
  expect(screen.getByText(/alice \(a name only, not authenticated\)/)).toBeTruthy();
  const pdf = screen.getByRole("link", { name: /PDF/ });
  expect(pdf.getAttribute("href")).toBe(`./api/v1/runs/${id}/report.pdf`);
  expect(screen.getByText("Fault: pod-delete on 1 target")).toBeTruthy();
  expect(screen.getByText("Abort 4s")).toBeTruthy();
});

it("shows the raw record of a run it cannot read", async () => {
  const skipped = [{ id: "old/1", reason: "schemaVersion 99 is not one this console knows" }];
  serve({ runs: runList([], { skipped }), "runs/old/1/report.json": { schemaVersion: 99 } });
  open("#/runs/old/1");
  expect(await screen.findByText(/"schemaVersion": 99/)).toBeTruthy();
  expect(screen.getByText("Unknown format")).toBeTruthy();
});

it("says so when a run is not there", async () => {
  serve({});
  open("#/runs/gone/1");
  expect(await screen.findByText(/not found/)).toBeTruthy();
});

it("links each finding to the latest run that shows it", async () => {
  serve({ findings, runs: runList([]) });
  open("#/findings");
  const row = (await screen.findByRole("link", { name: "Hypothesis refuted" })).closest("tr") as HTMLElement;
  const links = within(row).getAllByRole("link").map((link) => link.getAttribute("href"));
  expect(links).toContain("#/runs/cart/20261221T100000.000000Z");
  expect(links).toContain("#/findings/f-1");
});

it("shows the evidence behind a finding", async () => {
  const cart = run({ id: "cart/20261221T100000.000000Z", experiment: "cart", outcome: "refuted", failedProbes: ["p95"] });
  serve({ findings, runs: runList([cart]) });
  open("#/findings/f-1");
  expect(await screen.findByRole("heading", { level: 1, name: /Hypothesis refuted/ })).toBeTruthy();
  expect(await screen.findByText("p95")).toBeTruthy();
});

it("remembers the theme", async () => {
  serve({ runs: runList([]) });
  open("#/settings");
  fireEvent.click(await screen.findByRole("radio", { name: "Dark" }));
  await waitFor(() => expect(document.documentElement.getAttribute("data-theme")).toBe("dark"));
  expect(Object.values({ ...window.localStorage })).toContain("dark");
});

it("moves between pages without a reload", async () => {
  serve({ runs: runList([run()]), findings });
  open("#/runs");
  await screen.findByRole("link", { name: "checkout" });
  window.location.hash = "#/findings";
  expect(await screen.findByRole("heading", { level: 1, name: "Findings" })).toBeTruthy();
  window.location.hash = "#/runs";
  expect(await screen.findByRole("link", { name: "checkout" })).toBeTruthy();
});

it("names a run that was refused", async () => {
  serve({ runs: runList([run({ outcome: "refused", restoreOk: null })]) });
  open("#/runs");
  expect(await screen.findByText("Refused", { selector: "span" })).toBeTruthy();
});
