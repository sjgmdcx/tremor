import { useCallback, useEffect, useState } from "react";
import { get, getText } from "./api";

export interface Loaded<T> {
  data: T | null;
  problem: string | null;
  loading: boolean;
  reload: () => void;
}

/** Reads a path when it changes, on reload, and when the tab comes back into view. */
export function useLoad<T>(path: string): Loaded<T> {
  return useAnswer<T>(path, get);
}

export function useText(path: string): Loaded<string> {
  return useAnswer<string>(path, getText);
}

function useAnswer<T>(
  path: string,
  ask: (path: string, signal: AbortSignal) => Promise<T>,
): Loaded<T> {
  const [turn, setTurn] = useState(0);
  const [state, setState] = useState<{ path: string; data: T | null; problem: string | null }>();
  const [loading, setLoading] = useState(true);
  const reload = useCallback(() => setTurn((n) => n + 1), []);

  useEffect(() => {
    const stop = new AbortController();
    setLoading(true);
    ask(path, stop.signal)
      .then((data) => setState({ path, data, problem: null }))
      .catch((error: Error) => {
        if (stop.signal.aborted) return;
        // Keep what is on the page. Old runs with a warning beat an empty page.
        setState((old) => ({
          path,
          data: old?.path === path ? old.data : null,
          problem: error.message,
        }));
      })
      .finally(() => {
        if (!stop.signal.aborted) setLoading(false);
      });
    return () => stop.abort();
  }, [path, turn, ask]);

  useEffect(() => {
    const seen = () => {
      if (document.visibilityState === "visible") reload();
    };
    document.addEventListener("visibilitychange", seen);
    return () => document.removeEventListener("visibilitychange", seen);
  }, [reload]);

  // Never show one run's data under another run's address.
  const current = state?.path === path ? state : undefined;
  return { data: current?.data ?? null, problem: current?.problem ?? null, loading, reload };
}
