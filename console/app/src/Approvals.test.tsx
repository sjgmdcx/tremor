import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { App } from "./App";
import { alice, approvals, run, runList } from "./fixtures";

interface Sent {
  path: string;
  body: unknown;
}

/** Answers GETs by path, 401 for the rest if nobody is signed in. Returns what was posted. */
function serve(answers: Record<string, unknown>, post?: { status: number; body: unknown }): Sent[] {
  const sent: Sent[] = [];
  vi.stubGlobal("fetch", async (url: string, options?: RequestInit) => {
    const path = url.replace("./api/v1/", "");
    if (options?.method === "POST") {
      sent.push({ path, body: options.body ? JSON.parse(String(options.body)) : undefined });
      return new Response(JSON.stringify(post?.body ?? {}), { status: post?.status ?? 200 });
    }
    if (path in answers) return new Response(JSON.stringify(answers[path]));
    const status = "me" in answers ? 404 : 401;
    return new Response(JSON.stringify({ error: "sign in to use this console" }), { status });
  });
  return sent;
}

function open(hash: string) {
  window.location.hash = hash;
  render(<App nonce="n" />);
}

beforeEach(() => {
  vi.stubGlobal("scrollTo", () => Promise.resolve());
  window.localStorage.clear();
  window.sessionStorage.clear();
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

it("asks a stranger to sign in, and shows nothing else", async () => {
  serve({});
  open("#/approvals");
  const link = await screen.findByRole("link", { name: "Sign in" });
  expect(link.getAttribute("href")).toBe("./auth/login");
  expect(screen.queryByRole("navigation")).toBeNull();
  fireEvent.click(link);
  expect(window.sessionStorage.getItem("tremor-return")).toBe("#/approvals");
});

it("goes back to the page someone signed in from", async () => {
  window.sessionStorage.setItem("tremor-return", "#/settings");
  serve({ me: alice, runs: runList([]) });
  open("");
  expect(await screen.findByRole("heading", { level: 1, name: "Settings" })).toBeTruthy();
  expect(screen.getByText("You approve experiments as alice.")).toBeTruthy();
  expect(window.sessionStorage.getItem("tremor-return")).toBeNull();
});

it("has no approvals page when the console takes none", async () => {
  serve({ me: { signIn: false, user: null, approver: null, approvals: false }, runs: runList([run()]) });
  open("#/runs");
  await screen.findByRole("link", { name: "checkout" });
  expect(screen.queryByRole("link", { name: "Approvals" })).toBeNull();
});

it("approves the version shown, once it has been read and confirmed", async () => {
  const sent = serve({ me: alice, approvals: approvals() }, { status: 201, body: { approval: "x" } });
  open("#/approvals");
  fireEvent.click(await screen.findByRole("button", { name: "Review checkout" }));
  const dialog = await screen.findByRole("dialog");
  // The experiment is data: markup in it is never markup in the page.
  expect(within(dialog).getByText(/<b>One pod<\/b> can go/)).toBeTruthy();
  expect(within(dialog).getByText("sha256:abc")).toBeTruthy();
  expect(sent).toEqual([]);
  fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Game day" } });
  fireEvent.click(within(dialog).getByRole("button", { name: "Approve as alice" }));
  await waitFor(() =>
    expect(sent).toEqual([
      { path: "approvals", body: { experiment: "checkout", specHash: "sha256:abc", note: "Game day" } },
    ]),
  );
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("says why an approval was not accepted and keeps the dialog open", async () => {
  serve(
    { me: alice, approvals: approvals() },
    { status: 409, body: { error: "checkout has changed since you opened it" } },
  );
  open("#/approvals");
  fireEvent.click(await screen.findByRole("button", { name: "Review checkout" }));
  fireEvent.click(await screen.findByRole("button", { name: "Approve as alice" }));
  expect(await screen.findByText(/has changed since you opened it/)).toBeTruthy();
  expect(screen.getByRole("dialog")).toBeTruthy();
});

it("tells the first of two approvers that it waits for someone else", async () => {
  const waiting = approvals({ state: "needs-second", signedBy: ["alice"], canApprove: false });
  serve({ me: alice, approvals: waiting });
  open("#/approvals");
  expect(await screen.findByText("Needs a second approver")).toBeTruthy();
  expect(screen.getByText("Signed by alice")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Review checkout" }));
  await screen.findByRole("dialog");
  expect(screen.queryByRole("button", { name: /Approve as/ })).toBeNull();
});

it("says on every page who is signed in", async () => {
  serve({ me: alice, runs: runList([run()]) });
  open("#/runs");
  const who = await screen.findByRole("link", { name: "Signed in as alice@example.com" });
  expect(who.getAttribute("href")).toBe("#/settings");
});

it("signs out", async () => {
  const sent = serve({ me: alice, runs: runList([]) });
  open("#/settings");
  fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
  await waitFor(() => expect(sent.map((s) => s.path)).toEqual(["./auth/logout"]));
  expect(await screen.findByRole("link", { name: "Sign in" })).toBeTruthy();
});
