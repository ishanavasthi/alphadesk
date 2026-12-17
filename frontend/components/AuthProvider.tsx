"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from "react";
import {
  getAuthStatus,
  logoutAuth,
  wakeBackend,
  type AuthStatus,
} from "@/lib/api";
import { useLinkConsent } from "@/components/consent/LinkConsent";

/** Turn a fetch/HTTP failure into something a user can act on. */
function describe(err: unknown): string {
  const msg = err instanceof Error ? err.message : String(err);
  // fetch() rejects with a bare TypeError for DNS/CORS/offline backends.
  if (/failed to fetch|networkerror|load failed/i.test(msg)) {
    return "Backend unreachable - is the API up and CORS configured?";
  }
  if (/\(50\d\)/.test(msg)) return `${msg} Backend is down or still starting.`;
  return msg;
}

interface AuthContextValue {
  /** null while the first status check is in flight. */
  authed: boolean | null;
  /**
   * There is a stored link the source no longer accepts (or we cannot read):
   * the useful action is a reconnect, not a disconnect. Matches the
   * dashboard's `revoked` / `needs_relink` link health (issue #80), so the Lab
   * and `/portfolio` say the same thing about the same dead link.
   */
  needsReconnect: boolean;
  /** True while we are pinging a cold/sleeping backend back into service. */
  waking: boolean;
  busy: boolean;
  error: string | null;
  connect: () => Promise<void>;
  /** OAuth start for a dead link; same flow, reconnect wording. */
  reconnect: () => Promise<void>;
  disconnect: () => Promise<void>;
  refresh: () => Promise<boolean>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

/**
 * Single source of truth for the IND Money connection, shared by the top-bar
 * button and the query form (which must not accept a query while logged out —
 * the whole pipeline is fed by the MCP).
 */
export function AuthProvider({ children }: { children: ReactNode }) {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [needsReconnect, setNeedsReconnect] = useState(false);
  const [busy, setBusy] = useState(false);
  const [waking, setWaking] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /**
   * Take both facts from one status answer.
   *
   * `revoked` and `undecryptable` are different causes with the same fix, so
   * they collapse into one "reconnect" flag here: the Lab offers exactly the
   * action the dashboard's revoked/needs_relink chip does.
   */
  const applyStatus = useCallback((s: AuthStatus) => {
    setAuthed(s.authenticated);
    // Only a link that is not usable can need reconnecting. A link the server
    // still holds (including an `unverified` one, mid IND Money outage) keeps
    // its Disconnect; a flag that contradicts `authenticated` never hides it.
    setNeedsReconnect(
      !s.authenticated && (Boolean(s.revoked) || Boolean(s.undecryptable)),
    );
  }, []);

  const refresh = useCallback(async (): Promise<boolean> => {
    try {
      const s = await getAuthStatus();
      applyStatus(s);
      return s.authenticated;
    } catch {
      setAuthed(false);
      setNeedsReconnect(false);
      return false;
    }
  }, [applyStatus]);

  // Warm-up ping. The backend sleeps when idle (free Hugging Face Space), and
  // the first request after a sleep only kicks off a ~1 min cold start. Rather
  // than showing a false "disconnected", keep pinging until it answers.
  useEffect(() => {
    const controller = new AbortController();
    (async () => {
      try {
        const s = await getAuthStatus();
        applyStatus(s);
      } catch {
        setWaking(true);
        const up = await wakeBackend({ signal: controller.signal });
        if (controller.signal.aborted) return;
        setWaking(false);
        if (up) await refresh();
        else setAuthed(false);
      }
    })();
    return () => {
      controller.abort();
    };
  }, [refresh]);

  const { begin: beginConsent, dialog: consentDialog } = useLinkConsent();

  // The real OAuth start runs when the consent screen opens (the URL is
  // prefetched there); agreeing only navigates to it.
  //
  // This navigates the current tab, like every other OAuth flow a user has
  // seen. It used to open a 520x720 popup and poll `/auth/status` from the
  // opener until the callback landed — which meant two failure modes this does
  // not have: a blocked popup fell back to navigating anyway (with nothing left
  // polling), and the backend's callback page dead-ended on its own origin
  // telling the user to close a window that was, in that case, their only tab.
  // The backend now redirects back to `/portfolio?ind=…`, so there is nothing
  // to poll for — the return trip carries the answer.
  const runConnect = useCallback((url: string) => {
    window.location.href = url;
  }, []);

  // The Connect button routes through consent, always. There is no path from
  // here to `/auth/login` that skips it (card L1).
  const connect = useCallback(async () => {
    if (busy) return;
    beginConsent(runConnect);
  }, [busy, beginConsent, runConnect]);

  // A dead link is replaced by the same OAuth start, never by an unlink first
  // (issue #80). Only the consent wording differs: it says the old connection
  // is being replaced rather than that a first one is being made.
  const reconnect = useCallback(async () => {
    if (busy) return;
    beginConsent(runConnect, "reconnect");
  }, [busy, beginConsent, runConnect]);

  const disconnect = useCallback(async () => {
    if (busy) return;
    setBusy(true);
    try {
      await logoutAuth();
      setAuthed(false);
      setNeedsReconnect(false);
      setError(null);
    } catch (err) {
      setError(describe(err));
    } finally {
      setBusy(false);
    }
  }, [busy]);

  return (
    <AuthContext.Provider
      value={{
        authed,
        needsReconnect,
        waking,
        busy,
        error,
        connect,
        reconnect,
        disconnect,
        refresh,
      }}
    >
      {children}
      {consentDialog}
    </AuthContext.Provider>
  );
}

/**
 * The IND Money link state — **not** "is the visitor signed in to AlphaDesk".
 *
 * Renamed from `useAuth` by card F2 for two reasons. It collided outright with
 * Clerk's `useAuth`, and an `import { useAuth }` whose meaning depended on which
 * file it came from is exactly the kind of ambiguity that ends with a page
 * gating on the wrong thing. And the old name was never accurate: this hook
 * answers "has a broker been linked", which after F3 will be a per-user fact
 * distinct from identity.
 */
export function useIndMoney(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useIndMoney must be used inside <AuthProvider>");
  return ctx;
}
