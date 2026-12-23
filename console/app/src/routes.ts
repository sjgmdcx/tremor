import { useSyncExternalStore } from "react";

export type Route =
  | { page: "runs"; filters: Filters }
  | { page: "run"; id: string }
  | { page: "findings" }
  | { page: "approvals" }
  | { page: "settings" };

export interface Filters {
  text: string;
  outcome: string;
  view: "runs" | "experiments";
}

export const NO_FILTERS: Filters = { text: "", outcome: "", view: "runs" };

function decode(part: string): string {
  try {
    return decodeURIComponent(part);
  } catch {
    return part;
  }
}

/** The page is in the hash, so the server has one page to serve and links can be shared. */
export function parseRoute(hash: string): Route {
  const [path = "", query = ""] = hash.replace(/^#\/?/, "").split("?", 2);
  const parts = path.split("/").filter(Boolean).map(decode);
  if (parts[0] === "runs" && parts.length === 3) return { page: "run", id: `${parts[1]}/${parts[2]}` };
  if (parts[0] === "findings") return { page: "findings" };
  if (parts[0] === "approvals") return { page: "approvals" };
  if (parts[0] === "settings") return { page: "settings" };
  const asked = new URLSearchParams(query);
  return {
    page: "runs",
    filters: {
      text: asked.get("q") ?? "",
      outcome: asked.get("outcome") ?? "",
      view: asked.get("view") === "experiments" ? "experiments" : "runs",
    },
  };
}

export function runsHref(changes: Partial<Filters> = {}): string {
  const filters = { ...NO_FILTERS, ...changes };
  const query = new URLSearchParams();
  if (filters.text) query.set("q", filters.text);
  if (filters.outcome) query.set("outcome", filters.outcome);
  if (filters.view !== "runs") query.set("view", filters.view);
  return `#/runs${query.size ? `?${query}` : ""}`;
}

export const runHref = (id: string) => `#/runs/${id.split("/").map(encodeURIComponent).join("/")}`;

function subscribe(changed: () => void): () => void {
  window.addEventListener("hashchange", changed);
  return () => window.removeEventListener("hashchange", changed);
}

export function useRoute(): Route {
  return parseRoute(useSyncExternalStore(subscribe, () => window.location.hash));
}

/** Typing in a filter should not fill the browser's history. */
export function replaceHash(href: string): void {
  window.history.replaceState(null, "", href);
  window.dispatchEvent(new HashChangeEvent("hashchange"));
}
