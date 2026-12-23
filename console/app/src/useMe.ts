import { createContext, useContext, useEffect, useState } from "react";
import { get, type Me, SIGNED_OUT } from "./api";

const RETURN = "tremor-return";
const NOBODY: Me = { signIn: false, user: null, approver: null, approvals: false };

/** Who is using the console, for the pages inside. */
export const MeContext = createContext(NOBODY);
export const useMe = (): Me => useContext(MeContext);

type Session = { state: "loading" } | { state: "signed-out" } | { state: "ready"; me: Me };

/** The provider sends people back to the front page, so keep the page they wanted. */
export const rememberPage = () => window.sessionStorage.setItem(RETURN, window.location.hash);

function returnToPage(): void {
  const page = window.sessionStorage.getItem(RETURN);
  window.sessionStorage.removeItem(RETURN);
  if (page?.startsWith("#/")) window.location.replace(page);
}

/** Whether someone is signed in, for as long as the server agrees. */
export function useSession(): Session {
  const [session, setSession] = useState<Session>({ state: "loading" });
  useEffect(() => {
    const stop = new AbortController();
    const signedOut = () => setSession({ state: "signed-out" });
    window.addEventListener(SIGNED_OUT, signedOut);
    get<Me>("me", stop.signal)
      .then((me) => {
        returnToPage();
        setSession({ state: "ready", me });
      })
      .catch(() => {
        // A 401 has said so already. Anything else is for the page itself to report.
        if (stop.signal.aborted) return;
        setSession((old) => (old.state === "loading" ? { state: "ready", me: NOBODY } : old));
      });
    return () => {
      stop.abort();
      window.removeEventListener(SIGNED_OUT, signedOut);
    };
  }, []);
  return session;
}
