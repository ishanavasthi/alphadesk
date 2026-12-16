"use client";

import { useCallback, useRef, useState, type ReactNode } from "react";

import { startAuthLogin } from "@/lib/api";

/**
 * Consent-at-link-time (card L1).
 *
 * Before AlphaDesk sends anyone to IND Money's OAuth screen, it shows exactly
 * what the link will and will not do. This is a **required step in the link
 * flow**, not a checkbox buried in sign-up: every Connect button routes its OAuth
 * start through {@link useLinkConsent}, so there is no path to `/auth/login` that
 * skips it. Opening the screen starts that request in the background so Agree is
 * instant; nothing redirects until Agree is pressed (issue #92).
 *
 * The copy is single-sourced here so the three Connect entry points (the Lab
 * top-bar button, the `/portfolio` gate, and the landing gate) cannot drift.
 */

/** What linking IND Money grants AlphaDesk read access to. */
export const CONSENT_READS: readonly string[] = [
  "Your holdings — stocks, mutual funds, and other assets",
  "Their current values and, where the source has it, what you invested",
  "Your SIPs (systematic investment plans)",
  "Your net-worth totals and allocation breakdowns",
];

/** What linking never does — the reassurances that matter most. */
export const CONSENT_NEVER: readonly string[] = [
  "No trading. AlphaDesk can never place, change, or cancel an order — it is read-only.",
  "No credentials. You sign in on IND Money's own page over OAuth; AlphaDesk never sees your password.",
  "No advice. Everything shown is descriptive analytics, not a recommendation.",
];

/** The server-side `oauth_pending` state TTL (`STATE_TTL_SECONDS`). */
export const SERVER_STATE_TTL_MS = 10 * 60 * 1000;

/**
 * How long a prefetched authorization URL is reused.
 *
 * Deliberately shorter than the server's ten-minute state TTL: the state has to
 * survive the IND Money login *after* Agree too, so a URL reused at minute 9:59
 * would die on the callback. Past this, Agree fetches a fresh one.
 */
export const AUTH_URL_TTL_MS = 8 * 60 * 1000;

/**
 * Whether this consent is for a first link or for replacing a dead one.
 *
 * Same grant, same screen, different sentence: a reader whose access was
 * revoked is not "connecting" for the first time, and telling them they are
 * would hide the fact that an old connection is being replaced (issue #80).
 */
export type LinkConsentMode = "connect" | "reconnect";

/**
 * Drive an OAuth start through a consent screen.
 *
 * `begin(proceed, mode?)` opens the dialog and starts fetching the authorization
 * URL right away; `proceed(url)` runs only if the user agrees, with the URL
 * already in hand in the normal case. `mode` only changes the wording (a
 * reconnect replaces a dead link). `dialog` is the node the call site renders.
 *
 * The prefetched URL (and any in-flight request) is kept across open/cancel
 * cycles, so re-opening the screen does not register a new client or write
 * another `oauth_pending` row. It is dropped once Agree uses it (single use) or
 * after {@link AUTH_URL_TTL_MS}. Cancel never navigates; Agree waits for an
 * in-flight request or retries a failed one.
 */
export function useLinkConsent(): {
  begin: (proceed: (url: string) => void, mode?: LinkConsentMode) => void;
  dialog: ReactNode;
} {
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<LinkConsentMode>("connect");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const proceedRef = useRef<null | ((url: string) => void)>(null);
  // Guards Agree against a double click landing before React re-renders.
  const pendingRef = useRef(false);
  // Kept across open/cancel cycles on purpose (see the doc comment above).
  const cachedUrlRef = useRef<{ url: string; at: number } | null>(null);
  const inFlightRef = useRef<Promise<string> | null>(null);

  /** The authorization URL: cached while fresh, joined while in flight, else fetched. */
  const authorizationUrl = useCallback((): Promise<string> => {
    const cached = cachedUrlRef.current;
    if (cached && Date.now() - cached.at < AUTH_URL_TTL_MS) {
      return Promise.resolve(cached.url);
    }
    if (inFlightRef.current) return inFlightRef.current;
    const request = startAuthLogin()
      .then((url) => {
        cachedUrlRef.current = { url, at: Date.now() };
        return url;
      })
      .finally(() => {
        if (inFlightRef.current === request) inFlightRef.current = null;
      });
    inFlightRef.current = request;
    return request;
  }, []);

  const begin = useCallback(
    (proceed: (url: string) => void, nextMode: LinkConsentMode = "connect") => {
      proceedRef.current = proceed;
      setMode(nextMode);
      setError(null);
      setOpen(true);
      // Warm the URL while the screen is read. A failure is silent here: Agree
      // retries, and a broken prefetch alone must not fail the dialog.
      void authorizationUrl().catch(() => {});
    },
    [authorizationUrl],
  );

  const agree = useCallback(async () => {
    const proceed = proceedRef.current;
    if (!proceed || pendingRef.current) return;
    pendingRef.current = true;
    setPending(true);
    setError(null);
    // Captured before awaiting: if this request rejects, retry once. With no
    // prefetch in flight, the attempt below *is* the retry.
    const prefetched = inFlightRef.current;
    try {
      let url: string;
      try {
        url = await (prefetched ?? authorizationUrl());
      } catch (err) {
        if (!prefetched) throw err;
        url = await authorizationUrl();
      }
      // Cancel may have closed the screen while we waited.
      if (proceedRef.current !== proceed) return;
      proceedRef.current = null;
      // Single use: the server consumes the state on the callback, so this URL
      // must never be offered again (e.g. after the user comes back from IND
      // Money without finishing and presses Connect a second time).
      if (cachedUrlRef.current?.url === url) cachedUrlRef.current = null;
      setOpen(false);
      proceed(url);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      pendingRef.current = false;
      setPending(false);
    }
  }, [authorizationUrl]);

  const cancel = useCallback(() => {
    proceedRef.current = null;
    setOpen(false);
  }, []);

  return {
    begin,
    dialog: (
      <LinkConsentDialog
        open={open}
        mode={mode}
        pending={pending}
        error={error}
        onAgree={agree}
        onCancel={cancel}
      />
    ),
  };
}

function LinkConsentDialog({
  open,
  mode,
  pending,
  error,
  onAgree,
  onCancel,
}: {
  open: boolean;
  mode: LinkConsentMode;
  pending: boolean;
  error: string | null;
  onAgree: () => void;
  onCancel: () => void;
}) {
  if (!open) return null;
  const reconnect = mode === "reconnect";
  return (
    <div
      role="presentation"
      onClick={onCancel}
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 60,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: "rgba(3, 5, 8, 0.66)",
        padding: "16px",
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="link-consent-title"
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-md rounded-lg border border-border bg-background p-5 text-foreground shadow-xl"
      >
        <h2 id="link-consent-title" className="text-base font-semibold tracking-[-0.01em]">
          {reconnect ? "Reconnect IND Money" : "Before you connect IND Money"}
        </h2>
        <p className="mt-1.5 text-[13px] leading-relaxed text-muted-foreground">
          {reconnect
            ? "Reconnecting replaces the stored connection and gives AlphaDesk "
            : "Connecting gives AlphaDesk "}
          <b className="font-semibold text-foreground">read-only</b> access, over
          IND Money&rsquo;s OAuth, to:
        </p>
        <ul className="mt-2.5 space-y-1.5 text-[13px]">
          {CONSENT_READS.map((item) => (
            <li key={item} className="flex gap-2">
              <span aria-hidden className="text-[var(--adp-accent)]">
                ✓
              </span>
              <span>{item}</span>
            </li>
          ))}
        </ul>
        <p className="mt-3.5 text-[13px] font-medium text-foreground">What it never does:</p>
        <ul className="mt-1.5 space-y-1.5 text-[13px] text-muted-foreground">
          {CONSENT_NEVER.map((item) => (
            <li key={item} className="flex gap-2">
              <span aria-hidden>·</span>
              <span>{item}</span>
            </li>
          ))}
        </ul>
        <p className="mt-3.5 text-xs text-[var(--adp-faint)]">
          You can disconnect and{" "}
          <a className="underline hover:text-foreground" href="/privacy">
            delete your data
          </a>{" "}
          at any time. See the{" "}
          <a className="underline hover:text-foreground" href="/privacy">
            privacy policy
          </a>
          .
        </p>
        {error ? (
          <p role="alert" className="mt-3.5 text-xs text-[var(--adp-bad)]">
            {error}
          </p>
        ) : null}
        <div className="mt-5 flex justify-end gap-2.5">
          <button
            type="button"
            onClick={onCancel}
            className="rounded-md border border-border px-3.5 py-1.5 text-[13px] font-medium text-muted-foreground transition hover:text-foreground"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={onAgree}
            className="rounded-md bg-[var(--adp-accent)] px-3.5 py-1.5 text-[13px] font-semibold text-white transition hover:brightness-110"
          >
            {pending
              ? reconnect
                ? "Reconnecting…"
                : "Connecting…"
              : reconnect
                ? "Agree & reconnect"
                : "Agree & connect"}
          </button>
        </div>
      </div>
    </div>
  );
}
