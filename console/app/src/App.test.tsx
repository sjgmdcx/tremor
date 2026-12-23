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
  expect(link.getAttribute("href")).toBe(`#/runs/${id}`);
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
});

it("says how to get a first run", async () => {
  serve({ runs: runList([]) });
  open("#/runs");
  expect(await screen.findByText(/No runs yet/)).toBeTruthy();
});

it("sums up each experiment", async () => {
  serve({ runs: runList([run(), run({ id: "checkout/2", outcome: "refuted" })]) });
  open("#/runs?view=experiments");
  expect(await screen.findByRole("img", { name: /1 held, 1 refuted/ })).toBeTruthy();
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
});

it("says so when a run is not there", async () => {
  serve({});
  open("#/runs/gone/1");
  expect(await screen.findByText(/not found/)).toBeTruthy();
});

it("links each finding to the latest run that shows it", async () => {
  serve({ findings });
  open("#/findings");
  const row = (await screen.findByText("Hypothesis refuted")).closest("tr") as HTMLElement;
  expect(within(row).getByRole("link").getAttribute("href")).toBe("#/runs/cart/20261221T100000.000000Z");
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
  expect(await screen.findByText("Refused")).toBeTruthy();
});
