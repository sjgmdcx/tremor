import { createContext, type ReactNode, useContext } from "react";
import type { RunList } from "./api";
import { type Loaded, useLoad } from "./useLoad";

const NOTHING: Loaded<RunList> = { data: null, problem: null, loading: false, reload: () => {} };
const Runs = createContext(NOTHING);

/** Most pages draw on the run list, so it is read once and shared. */
export function RunsProvider({ children }: { children: ReactNode }) {
  return <Runs value={useLoad<RunList>("runs")}>{children}</Runs>;
}

export const useRuns = (): Loaded<RunList> => useContext(Runs);
