import { useSyncExternalStore } from "react";

export type Route =
  | { page: "experiments" }
  | { page: "experiment"; name: string; cluster: string | null }
  | { page: "runs"; filters: Filters }
  | { page: "run"; id: string }
  | { page: "findings" }
  | { page: "approvals" }
  | { page: "finding"; id: string; cluster: string | null }
  | { page: "events" }
  | { page: "insights" }
  | { page: "settings" };

export interface Filters {
  text: string;
  outcome: string;
}

export const NO_FILTERS: Filters = { text: "", outcome: "" };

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
  const [page, first, second, ...rest] = path.split("/").filter(Boolean).map(decode);
  const asked = new URLSearchParams(query);
  const cluster = asked.get("cluster");
  if (page === "runs" && first && second && !rest.length) {
    return { page: "run", id: `${first}/${second}` };
  }
  // The list by experiment used to be a view of the runs.
  if (page === "runs" && asked.get("view") !== "experiments") {
    return {
      page: "runs",
      filters: { text: asked.get("q") ?? "", outcome: asked.get("outcome") ?? "" },
    };
  }
  if (page === "experiments" && first) return { page: "experiment", name: first, cluster };
  if (page === "findings") {
    return first ? { page: "finding", id: first, cluster } : { page: "findings" };
  }
  if (page === "events" || page === "insights" || page === "approvals" || page === "settings") return { page };
  return { page: "experiments" };
}

export function runsHref(changes: Partial<Filters> = {}): string {
  const filters = { ...NO_FILTERS, ...changes };
  const query = new URLSearchParams();
  if (filters.text) query.set("q", filters.text);
  if (filters.outcome) query.set("outcome", filters.outcome);
  return `#/runs${query.size ? `?${query}` : ""}`;
}

export const runHref = (id: string) => `#/runs/${id.split("/").map(encodeURIComponent).join("/")}`;

const on = (cluster: string | null) =>
  cluster ? `?${new URLSearchParams({ cluster })}` : "";

export const experimentHref = ({ name, cluster }: { name: string; cluster: string | null }) =>
  `#/experiments/${encodeURIComponent(name)}${on(cluster)}`;

export const findingHref = ({ id, cluster }: { id: string; cluster: string | null }) =>
  `#/findings/${encodeURIComponent(id)}${on(cluster)}`;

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
