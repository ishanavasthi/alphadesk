"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import {
  PortfolioError,
  capturePortfolioSnapshot,
  excludeHolding,
  getPortfolioAllocation,
  getPortfolioHistory,
  getPortfolioHoldingsAll,
  getPortfolioSummary,
  listExclusions,
  listFds,
  listInvestments,
  restoreHolding,
  type AllocationSlice,
  type BatchBucket,
  type BatchHoldingsResponse,
  type CapturedReading,
  type HoldingExclusion,
  type ManualFd,
  type ManualInvestment,
  type OverviewComplete,
  type PortfolioHolding,
  type PortfolioSummary,
} from "@/lib/api";
import {
  AUTH_ENABLED,
  IDENTITY_TIMEOUT_MS,
  getIdentitySnapshot,
  sessionToken,
  subscribeIdentity,
} from "@/lib/auth";
import { useLinkConsent } from "@/components/consent/LinkConsent";
import { toTrendPoints, type TrendPoint } from "@/components/portfolio/NetWorthTrend";
import type { CaptureState } from "@/components/portfolio/PortfolioTopBar";
import { num, typeLabel } from "@/components/portfolio/format";
import {
  applyExclusions,
  holdingKey,
  type ExclusionAdjustment,
} from "@/components/portfolio/exclusions";
import { toggleAmountsHidden, useAmountsHidden } from "@/components/portfolio/privacy";
import {
  ConnectGate,
  LockedState,
  PortfolioLoadingState,
  PortfolioStalledState,
  SourceErrorState,
  UnauthorizedState,
} from "@/components/portfolio/states";

/**
 * Everything the `/portfolio` surface knows, fetched once for all three pages.
 *
 * The dashboard is three routes (Overview / Holdings / Performance) sharing one
 * load. This provider sits in the route *layout*, which the App Router keeps
 * mounted across navigations between its children — so switching tabs re-renders
 * pages against state that is already in hand and never re-walks the source.
 * That is not a nicety: one load costs most of the source's
 * 15-calls-per-minute-per-tool budget (see `loadHoldings`), and a nav bar that
 * spent it on every click would be a rate-limit generator.
 *
 * Three properties are deliberate and worth stating up front:
 *
 * 1. **Holdings are fetched per asset type, only for the buckets the snapshot
 *    actually reported, one at a time.** The source rate-limits 15 calls/min per
 *    tool; walking the 16-member enum would trip that on an ordinary portfolio,
 *    and the answer for most of it would be `[]` anyway.
 * 2. **Every failure has a shape.** Unlinked is a Connect gate, throttled is a
 *    quiet inline wait, an unverified row shape is a labeled boundary — none of
 *    them is an empty table, because an empty table is a claim about what you
 *    own.
 * 3. **Nothing is synthesized.** The trend draws only the days that were
 *    actually captured — no interpolation, no forward-fill — and when captures
 *    stop, the amber banner says so instead of the line quietly flattening.
 *    A missed day cannot be backfilled from a point-in-time source, so the gap
 *    is the truth and hiding it would be the lie.
 *
 * The gates are rendered *here*, in place of the children, so a reader who deep-
 * links to any of the three URLs while unlinked meets the Connect screen rather
 * than a page-shaped hole. Pages therefore only ever render ready content, and
 * `usePortfolio()` can promise a non-null summary.
 */

/**
 * How long Refresh stays disabled after a load starts.
 *
 * One load re-walks every bucket the snapshot reported — on a diversified
 * account that is most of the source's 15-calls-per-minute-per-tool budget, and
 * a reader who clicks Refresh five times in ten seconds would spend the rest of
 * it on 429s. The cooldown makes the button honest about the cost behind it.
 */
const REFRESH_COOLDOWN_S = 30;
/**
 * How much captured history to fetch — once, for every page.
 *
 * Performance offers 30D / 90D / 1Y windows, and they are *slices* of this one
 * response rather than three requests: the points are a few hundred bytes and a
 * chip that re-fetched would spend the source's budget to redraw data already in
 * hand. Fetching the widest window is what makes the narrow ones free.
 */
const HISTORY_DAYS = 365;
/**
 * How old the remembered walk may be before the buckets are re-read (issue #15).
 *
 * The instant paint below re-uses the last holdings walk when the summary says
 * nothing has moved. This is the other half of that judgement: a page left open
 * across a lunch break should re-read the rows even if the source's `as_of`
 * happens to match, because "nothing changed" gets less believable with time.
 */
const REWALK_AFTER_MS = 15 * 60 * 1000;

/**
 * The last successful load, kept at module scope so a remount can paint it.
 *
 * Deliberately **not** React state (a fresh provider has none), and deliberately
 * **not** localStorage (per the issue's decision): holdings are the most
 * sensitive thing this app touches, and memory that dies with the tab is the
 * honest storage for them. Its only job is that leaving `/portfolio` and coming
 * back — or a nav that unmounts the layout — repaints what was on screen a
 * moment ago instead of an empty "Reading your portfolio…" while the source is
 * walked again.
 *
 * Nothing here invents a number: what is painted is a real reading, and the
 * existing "read <time>" stamp shows the *stored* `as_of`, so the page never
 * claims to be fresher than it is. The revalidation that follows is what makes
 * it true again.
 */
interface LastKnown {
  summary: PortfolioSummary;
  buckets: Bucket[];
  history: TrendPoint[];
  lastCapturedAt: string | null;
  /** When this walk completed, in `Date.now()` terms. */
  fetchedAt: number;
}

let lastKnown: LastKnown | null = null;

/**
 * Whose reading `lastKnown` is, as Clerk last reported it (issue #78).
 *
 * Kept beside the memory rather than inside it because it is not part of the
 * paint: it is the guard that decides whether the paint is still this reader's
 * to see. `null` means the load that filled the memory ran before identity was
 * known, which is not a confirmed change and must not reset anything.
 */
let lastUserId: string | null = null;

/**
 * Forget the instant-paint store.
 *
 * Called when a gate answers (there is nothing this reader may see), when a
 * confirmed user change makes the memory somebody else's, and by tests that
 * render the provider more than once in a file — a module-level cache would
 * otherwise let one test's portfolio paint inside the next one's.
 */
export function resetPortfolioMemory(): void {
  lastKnown = null;
  lastUserId = null;
}

/**
 * The remembered reading, if it is still this visitor's to see.
 *
 * The guards in the load effect are authoritative, but they run after the
 * first paint. This keeps a signed-out (or different-user) remount from even
 * seeding its state with the previous session's numbers, so there is no frame
 * in which they could show.
 */
function visibleMemory(): LastKnown | null {
  const who = getIdentitySnapshot();
  if (who !== null && who.isLoaded && !who.isSignedIn) return null;
  if (who?.userId && lastUserId && who.userId !== lastUserId) return null;
  return lastKnown;
}

type Phase =
  | "loading"
  | "ready"
  | "locked"
  | "unauthorized"
  | "connect"
  | "error"
  // The first read cannot proceed and nothing is painted: Clerk never finished
  // loading, or it is signed in but handed back no token (issue #78). Retry
  // re-runs the load instead of leaving the skeleton up forever.
  | "stalled";

/** Why the first read stalled, which picks the copy on the Retry screen. */
type StallReason = "identity" | "token";

type BucketStatus = "ok" | "unsupported" | "unverified" | "rate_limited" | "error";

export interface Bucket {
  assetType: string;
  label: string;
  status: BucketStatus;
  rows: PortfolioHolding[];
  /** The snapshot's value for this bucket, so an empty table can name the gap. */
  reportedValue: number | null;
  retryAfter: number | null;
}

/**
 * What `?reason=<code>` from the OAuth callback means, in the reader's terms.
 *
 * The backend sends a code from a closed set rather than the broker's own error
 * text: that text is attacker-influenced, and putting it in a query string
 * would hand this origin a string it then has to be careful with. Copy lives
 * here, where it can say something useful; an unrecognised code falls back to
 * `failed`.
 */
const LINK_FAILURES: Record<string, string> = {
  denied: "You declined the IND Money authorisation. Nothing was connected.",
  missing_params: "IND Money sent an incomplete response. Please try again.",
  state: "That connection attempt expired. Please start again.",
  failed: "Connecting to IND Money failed. Please try again.",
};

/** What every page under `/portfolio` reads. The summary is never null here. */
export interface PortfolioContextValue {
  summary: PortfolioSummary;
  /** `source === "stub"` — the invented portfolio, labelled wherever it shows. */
  demo: boolean;
  history: TrendPoint[];
  lastCapturedAt: string | null;
  buckets: Bucket[];
  holdings: PortfolioHolding[];
  loadingHoldings: boolean;
  /**
   * A load is in flight while the last reading is still painted: the values on
   * screen are real, but may be about to change. Distinct from the initial
   * read, which has nothing to paint and renders the shell's skeleton instead.
   */
  revalidating: boolean;
  throttle: number | null;
  refresh: () => void;
  /**
   * Replace a dead link (revoked / needs_relink): starts OAuth directly.
   *
   * Never an unlink first (issue #80) — the stored grant is already dead, and
   * removing it would only flip the surface to the Connect gate on the way to
   * the same authorization screen.
   */
  reconnect: () => void;
  cooldown: number;
  capture: () => Promise<void>;
  captureState: CaptureState;
  /** Today's stored reading when the reader may replace it; `null` otherwise. */
  captureOffer: CapturedReading | null;
  dismissCaptureOffer: () => void;
  /** Replace today's reading. Resolves to why it was kept, or `null` on success. */
  recapture: () => Promise<string | null>;
  /** Selected drill-down, or `null` for the whole portfolio. */
  sectorType: string | null;
  /** The sector bars to draw: never the portfolio-wide fallback under a drill-down. */
  sectorSource: AllocationSlice[];
  sectorError: string | null;
  sectorLoading: boolean;
  chooseSector: (assetType: string | null) => void;
  /** Asset types the snapshot can be drilled into. */
  drillTypes: string[];
  /**
   * The last completed AI overview, so leaving Overview and coming back does not
   * re-run five agents against a paid model to re-say what is already on screen.
   */
  overview: OverviewComplete | null;
  setOverview: (overview: OverviewComplete) => void;
  /** Are rupee amounts hidden? See `privacy.ts` for why the flag lives outside React. */
  hideAmounts: boolean;
  toggleAmounts: () => void;
  /** Manually-entered fixed deposits (card B10), freshly accrued by the server. */
  fds: ManualFd[];
  fdsLoading: boolean;
  /** The backend's own explanation for an empty list (no database configured). */
  fdsNote: string | null;
  /** A read that failed. Never a reason to take the rest of the page down. */
  fdsError: string | null;
  /** Re-read the list. Every write awaits this — the card owns no copy of a row. */
  refreshFds: () => Promise<void>;
  /** Manually-entered non-FD holdings (issue #55), same contract as `fds`. */
  investments: ManualInvestment[];
  investmentsLoading: boolean;
  investmentsNote: string | null;
  investmentsError: string | null;
  refreshInvestments: () => Promise<void>;
  /**
   * What the manual rows add to the net worth, or `null` when there are none.
   *
   * Summed from the rows in hand rather than read from `summary.manual`, and for
   * one reason: the summary is fetched once per load, so after an add or a
   * delete its block would state a total the list beside it contradicts. Both
   * numbers come from the same server-side accrual — this one is simply the
   * fresher of the two. Falls back to `summary.manual` before the list arrives.
   */
  manual: { total: number; count: number } | null;
  /** The non-FD half of the same addition, from `summary.manual_investments`. */
  manualInvestments: { total: number; count: number } | null;
  /** Holdings the reader excluded from every figure (#65's misreported FDs). */
  exclusions: HoldingExclusion[];
  /** `holdingKey(source, external_id)` of every excluded holding. */
  excludedKeys: Set<string>;
  /** Why the exclusion list is empty when there is no database behind it. */
  exclusionsNote: string | null;
  /** The last exclude/restore that failed, in the reader's terms. */
  exclusionsError: string | null;
  /** Keys with an exclude/restore in flight, so their buttons can say so. */
  exclusionsBusy: Set<string>;
  /** Exclude a holding, or put it back when it already is excluded. */
  toggleExclusion: (holding: PortfolioHolding) => Promise<void>;
  /** Put an excluded holding back by its exclusion id (the "Excluded" list). */
  restoreExclusion: (exclusion: HoldingExclusion) => Promise<void>;
  /**
   * The summary with excluded holdings taken out, and what came off. Every
   * headline figure reads `adjusted.summary`; `summary` stays the source's own.
   */
  adjusted: ExclusionAdjustment;
  /** Bumped after every exclusion change; server-adjusted reads key on it. */
  exclusionsVersion: number;
}

const PortfolioContext = createContext<PortfolioContextValue | null>(null);

/** Read the shared dashboard state. Only valid under `<PortfolioProvider>`. */
export function usePortfolio(): PortfolioContextValue {
  const value = useContext(PortfolioContext);
  if (!value) {
    throw new Error("usePortfolio must be used inside <PortfolioProvider>");
  }
  return value;
}

export function PortfolioProvider({ children }: { children: ReactNode }) {
  // The instant paint: a remount starts from the last successful load rather
  // than from nothing. The revalidation in the effect below is what keeps that
  // honest — this is a head start, not a substitute for reading the source.
  // Read through `visibleMemory` so a session that already ended paints nothing.
  const seed = visibleMemory();
  const [phase, setPhase] = useState<Phase>(
    AUTH_ENABLED && seed ? "ready" : "loading",
  );
  const [errorMessage, setErrorMessage] = useState("");
  const [stallReason, setStallReason] = useState<StallReason>("identity");
  const [summary, setSummary] = useState<PortfolioSummary | null>(
    seed?.summary ?? null,
  );
  const [history, setHistory] = useState<TrendPoint[]>(seed?.history ?? []);
  const [lastCapturedAt, setLastCapturedAt] = useState<string | null>(
    seed?.lastCapturedAt ?? null,
  );
  const [buckets, setBuckets] = useState<Bucket[]>(seed?.buckets ?? []);
  const [loadingHoldings, setLoadingHoldings] = useState(false);
  const [revalidating, setRevalidating] = useState(false);
  const [throttle, setThrottle] = useState<number | null>(null);
  // `fresh` is the Refresh button: it bypasses the backend cache and always
  // re-walks, so it is part of the reload identity rather than a separate ref.
  const [reload, setReload] = useState<{ key: number; fresh: boolean }>({
    key: 0,
    fresh: false,
  });

  const [cooldown, setCooldown] = useState(0);

  // Sector drill-down: portfolio-wide by default (it rides the snapshot call),
  // one lazy request per asset type the reader actually asks for.
  const [sectorType, setSectorType] = useState<string | null>(null);
  const [sectorSlices, setSectorSlices] = useState<AllocationSlice[] | null>(null);
  const [sectorError, setSectorError] = useState<string | null>(null);
  const [sectorLoading, setSectorLoading] = useState(false);

  const [connectError, setConnectError] = useState<string | null>(null);
  const { begin: beginConsent, dialog: consentDialog } = useLinkConsent();

  const [captureState, setCaptureState] = useState<CaptureState>("idle");
  /** Today's stored reading, offered for replacement after `already_captured`. */
  const [captureOffer, setCaptureOffer] = useState<CapturedReading | null>(null);

  const [overview, setOverview] = useState<OverviewComplete | null>(null);

  // Manual fixed deposits (card B10). Kept out of the bucket walk on purpose:
  // this is one cheap database read, it costs the rate-limited source nothing,
  // and its list has to be re-read after every write the card makes.
  const [fds, setFds] = useState<ManualFd[]>([]);
  const [fdsLoading, setFdsLoading] = useState(AUTH_ENABLED);
  const [fdsNote, setFdsNote] = useState<string | null>(null);
  const [fdsError, setFdsError] = useState<string | null>(null);

  // Manual investments (issue #55). Same shape and reasons as the FD list:
  // one cheap database read, re-read after every write.
  const [investments, setInvestments] = useState<ManualInvestment[]>([]);
  const [investmentsLoading, setInvestmentsLoading] = useState(AUTH_ENABLED);
  const [investmentsNote, setInvestmentsNote] = useState<string | null>(null);
  const [investmentsError, setInvestmentsError] = useState<string | null>(null);

  // Excluded holdings. One cheap database read like the FD list, re-read after
  // every write so the set on screen is always the server's.
  const [exclusions, setExclusions] = useState<HoldingExclusion[]>([]);
  const [exclusionsNote, setExclusionsNote] = useState<string | null>(null);
  const [exclusionsError, setExclusionsError] = useState<string | null>(null);
  const [exclusionsBusy, setExclusionsBusy] = useState<Set<string>>(() => new Set());
  const [exclusionsVersion, setExclusionsVersion] = useState(0);

  const aborter = useRef<AbortController | null>(null);
  const sectorAborter = useRef<AbortController | null>(null);
  /**
   * Monotonic id of the newest drill-down request.
   *
   * Aborting the previous fetch is not enough on its own: a response already in
   * flight can resolve after the abort, and the two requests are indistinguishable
   * once the promises are pending. Only the request whose token still matches is
   * allowed to write state, so a stale bucket can never land under a newer chip's
   * label.
   */
  const sectorToken = useRef(0);

  /**
   * Read the outcome the OAuth callback redirected back with, then erase it.
   *
   * The backend used to end the link flow on its own origin with a "you can
   * close this window" page — correct for the popup it was written for, a dead
   * end once every call site navigates the current tab. It now sends the
   * browser here with `?ind=connected` or `?ind=error&reason=<code>`.
   *
   * The parameters are stripped with `replaceState` so a refresh (or a shared
   * URL) cannot replay an outcome that is no longer true. On success there is
   * nothing else to do: the status fetch below finds the link and renders the
   * dashboard.
   */
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const outcome = params.get("ind");
    if (!outcome) return;
    if (outcome === "error") {
      const reason = params.get("reason") ?? "";
      setConnectError(LINK_FAILURES[reason] ?? LINK_FAILURES.failed);
    }
    // A successful return means the grant was just replaced. Whatever is
    // remembered from before the round trip described the dead one, so forget
    // it before the first load reads the memory: otherwise the dashboard
    // instant-paints the stale "access revoked" summary for one frame
    // (issue #80). The backend has already evicted its own caches.
    if (outcome === "connected") resetPortfolioMemory();
    params.delete("ind");
    params.delete("reason");
    const rest = params.toString();
    window.history.replaceState(
      null,
      "",
      window.location.pathname + (rest ? `?${rest}` : ""),
    );
  }, []);

  // Who Clerk says this is, where a plain module can see it (issue #78).
  // `null` means there is no Clerk bridge in this build (flag off, tests):
  // nothing to wait for, and nothing to gate on.
  const identity = useSyncExternalStore(
    subscribeIdentity,
    getIdentitySnapshot,
    getIdentitySnapshot,
  );

  useEffect(() => {
    // Flag off there is no credential this build can send, so it is locked.
    // Flag on, a signed-out visitor is a normal state the backend answers 401
    // for, and `unauthorized` is what renders.
    if (!AUTH_ENABLED) {
      resetPortfolioMemory();
      setPhase("locked");
      return;
    }

    const who = identity;
    const identityResolved = who === null || who.isLoaded;

    // A confirmed sign-out is a gate, not a wait: a signed-out tab must never
    // keep showing the previous session's holdings (pinned by the instant-paint
    // tests). Checked before anything can paint past it.
    if (who !== null && who.isLoaded && !who.isSignedIn) {
      resetPortfolioMemory();
      setRevalidating(false);
      setPhase("unauthorized");
      return;
    }
    // A different person's reading is not this person's to paint. Only a
    // *confirmed* change resets: a userId that is merely not known yet does not,
    // or the sign-in itself would throw away the memory it is meant to reuse.
    if (who?.userId && lastUserId && who.userId !== lastUserId) {
      resetPortfolioMemory();
    }
    // Clerk has not said who this is yet. Keep whatever memory painted (the
    // state initialisers already seeded it) and send no request that could only
    // go out tokenless. Identity is a dependency, so this re-runs when it lands.
    if (!identityResolved) {
      setRevalidating(false);
      // ...but not forever. With nothing painted, a Clerk that never loads
      // would leave the skeleton up indefinitely; past the timeout show a
      // Retry instead. A painted reading stays painted (functional update).
      const timer = setTimeout(() => {
        setStallReason("identity");
        setPhase((current) => (current === "loading" ? "stalled" : current));
      }, IDENTITY_TIMEOUT_MS);
      return () => clearTimeout(timer);
    }

    setCooldown(REFRESH_COOLDOWN_S);
    const controller = new AbortController();
    aborter.current?.abort();
    aborter.current = controller;
    const { signal } = controller;
    // Refresh is a deliberate re-read, so it never paints from memory.
    const memory = reload.fresh ? null : lastKnown;
    // A load with a real reading still on screen is a revalidation, not an
    // initial read: the values stay up and only the "updating" cue changes.
    setRevalidating(memory !== null);

    const run = async () => {
      setThrottle(null);
      if (memory === null) {
        setPhase("loading");
        setBuckets([]);
      }
      // A reload invalidates any drill-down in flight along with everything else.
      sectorToken.current += 1;
      sectorAborter.current?.abort();
      sectorAborter.current = null;
      setSectorType(null);
      setSectorSlices(null);
      setSectorError(null);
      setSectorLoading(false);

      // Issue #72, phase 1: the summary and the history are independent reads,
      // so they go out together instead of one after the other. (The holdings
      // walk below still waits for the summary — it needs the snapshot's
      // bucket list.) The `timed` wrapper logs per-fetch start/finish offsets
      // in dev only, so a slow open can be attributed to a fetch, not guessed.
      const t0 = Date.now();
      const timed = async <T,>(label: string, work: Promise<T>): Promise<T> => {
        const start = Date.now();
        if (process.env.NODE_ENV !== "production") {
          // eslint-disable-next-line no-console
          console.debug(`[portfolio-load] ${label} started at +${start - t0}ms`);
        }
        try {
          return await work;
        } finally {
          if (process.env.NODE_ENV !== "production") {
            // eslint-disable-next-line no-console
            console.debug(
              `[portfolio-load] ${label} finished at +${Date.now() - t0}ms`,
            );
          }
        }
      };
      // When nothing is remembered (or on Refresh) the holdings walk is certain,
      // so it goes out *with* the summary instead of one full browser↔backend
      // round trip after it: the backend works out the bucket list itself, and
      // the two requests share one source read of the snapshot there. Its result
      // is only ever applied after the summary succeeds — a gate (signed out,
      // unlinked, locked) still wins and the early response is dropped unread.
      const earlyHoldings =
        memory === null
          ? timed("holdings/all", getPortfolioHoldingsAll(signal, reload.fresh))
          : null;
      // Never an unhandled rejection: the gate path below may not read it.
      earlyHoldings?.catch(() => undefined);
      const [summaryOutcome, historyOutcome] = await Promise.allSettled([
        timed("summary", getPortfolioSummary(signal, reload.fresh)),
        timed("history", getPortfolioHistory(HISTORY_DAYS, signal)),
      ]);

      let snapshot: PortfolioSummary;
      if (summaryOutcome.status === "rejected") {
        if (signal.aborted) return;
        const failure = summaryOutcome.reason as PortfolioError;
        // A gate always beats the memory: whatever was painted, this reader may
        // not see it now. Forgetting it is what stops a signed-out tab from
        // showing the previous session's holdings behind the gate.
        if (failure.code === "locked") {
          resetPortfolioMemory();
          setPhase("locked");
        } else if (failure.code === "unauthorized") {
          // Issue #78: a 401 is only a statement about the reader when the
          // request actually carried a token. Pre-token (Clerk still
          // hydrating, the token getter not registered yet) it says nothing
          // about them: keep the memory and wait for identity, which is a
          // dependency, instead of wiping a portfolio that was just on screen.
          const token = await sessionToken();
          if (signal.aborted) return;
          if (token === null) {
            if (lastKnown !== null) {
              setPhase("ready");
            } else {
              // No memory and no token: nothing will re-run this on its own
              // when identity has already landed, so offer a Retry rather than
              // a skeleton that never resolves.
              setStallReason("token");
              setPhase("stalled");
            }
          } else {
            resetPortfolioMemory();
            setPhase("unauthorized");
          }
        } else if (failure.code === "not_linked") {
          resetPortfolioMemory();
          setPhase("connect");
        } else {
          setErrorMessage(failure.message || "The portfolio source could not be read.");
          setPhase("error");
        }
        setRevalidating(false);
        return;
      }
      snapshot = summaryOutcome.value;
      if (signal.aborted) return;
      setSummary(snapshot);
      setPhase("ready");

      let points = memory?.history ?? [];
      let capturedAt = memory?.lastCapturedAt ?? null;
      if (historyOutcome.status === "fulfilled") {
        if (signal.aborted) return;
        const captured = historyOutcome.value;
        points = toTrendPoints(captured.points);
        capturedAt = captured.last_captured_at;
        setHistory(points);
        setLastCapturedAt(capturedAt);
      } else if (!signal.aborted) {
        // History is additive; its absence must never take the page down.
        points = [];
        setHistory(points);
      }

      // The expensive part. Skipped entirely when the painted walk is still the
      // answer — same reading (`as_of`), recent enough — which is what makes a
      // return to this surface cost one cached summary call instead of a walk of
      // every bucket the portfolio has.
      let walked = memory?.buckets ?? [];
      const rewalk =
        memory === null ||
        memory.summary.as_of !== snapshot.as_of ||
        Date.now() - memory.fetchedAt > REWALK_AFTER_MS;
      if (rewalk) {
        if (memory !== null) setBuckets([]);
        walked = await loadHoldings(
          snapshot,
          signal,
          setBuckets,
          setLoadingHoldings,
          setThrottle,
          reload.fresh,
          earlyHoldings,
        );
      }
      if (signal.aborted) return;
      lastKnown = {
        summary: snapshot,
        buckets: walked,
        history: points,
        lastCapturedAt: capturedAt,
        fetchedAt: Date.now(),
      };
      // Remember whose reading this is, so the next identity check can tell a
      // same-user return from a different person using the same tab.
      lastUserId = who?.userId ?? null;
      setRevalidating(false);
    };

    void run();
    return () => {
      controller.abort();
      sectorAborter.current?.abort();
    };
    // Identity is a dependency on purpose: a pre-token 401 cannot retry itself,
    // and this is the only thing that changes when the token becomes available.
  }, [reload, identity]);

  /**
   * Re-read the manual FD list (card B10).
   *
   * The one call every write ends with, which is what makes the card's numbers
   * the server's rather than an optimistic guess: an edited rate changes the
   * accrual, and only the backend recomputes that. A failure is recorded and
   * shown *in the card* — the rest of the dashboard is the source's data and
   * has no reason to fall over because a manual row could not be read.
   */
  const refreshFds = useCallback(async () => {
    if (!AUTH_ENABLED) return;
    setFdsLoading(true);
    try {
      const payload = await listFds();
      setFds(payload.fds ?? []);
      setFdsNote(payload.note ?? null);
      setFdsError(null);
    } catch (err) {
      const failure = err as PortfolioError;
      // A backend older than card B10 has no such route. That is "there are no
      // manual deposits here", not a fault worth alarming the reader about.
      setFds([]);
      setFdsError(
        failure.status === 404
          ? null
          : failure.message || "Your manual deposits could not be read.",
      );
    } finally {
      setFdsLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshFds();
  }, [reload, refreshFds]);

  /**
   * Re-read the manual investment list (issue #55).
   *
   * The same contract as `refreshFds`: every write ends here, so what the card
   * shows is the server's rows and never an optimistic copy. A failure is shown
   * in the card, never as a page failure.
   */
  const refreshInvestments = useCallback(async () => {
    if (!AUTH_ENABLED) return;
    setInvestmentsLoading(true);
    try {
      const payload = await listInvestments();
      setInvestments(payload.investments ?? []);
      setInvestmentsNote(payload.note ?? null);
      setInvestmentsError(null);
    } catch (err) {
      const failure = err as PortfolioError;
      // A backend older than this card has no such route: that is "no rows",
      // not a fault worth alarming the reader about.
      setInvestments([]);
      setInvestmentsError(
        failure.status === 404
          ? null
          : failure.message || "Your manual investments could not be read.",
      );
    } finally {
      setInvestmentsLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshInvestments();
  }, [reload, refreshInvestments]);

  const refreshExclusions = useCallback(async () => {
    if (!AUTH_ENABLED) return;
    try {
      const payload = await listExclusions();
      setExclusions(payload.exclusions ?? []);
      setExclusionsNote(payload.note ?? null);
    } catch (err) {
      // A backend without the route has nothing excluded; anything else is
      // reported where the reader would act on it, never as a page failure.
      const failure = err as PortfolioError;
      if (failure.status !== 404) {
        setExclusionsError(failure.message || "Excluded holdings could not be read.");
      }
    }
  }, []);

  useEffect(() => {
    void refreshExclusions();
  }, [reload, refreshExclusions]);

  /**
   * One exclusion write, then everything that depends on the set.
   *
   * The live figures recompute from the re-read list on their own. History and
   * movers are adjusted server-side, so the line is re-read and the movers card
   * keys on `exclusionsVersion`; the AI overview in memory described the old
   * figures, so it is dropped and the next visit to Overview writes a new one.
   */
  const changeExclusion = useCallback(
    async (key: string, write: () => Promise<unknown>) => {
      setExclusionsBusy((current) => new Set(current).add(key));
      setExclusionsError(null);
      try {
        await write();
        await refreshExclusions();
        setOverview(null);
        setExclusionsVersion((v) => v + 1);
        try {
          const captured = await getPortfolioHistory(HISTORY_DAYS);
          const points = toTrendPoints(captured.points);
          setHistory(points);
          if (lastKnown) lastKnown = { ...lastKnown, history: points };
        } catch {
          // The line keeps its previous shape; the next load corrects it.
        }
      } catch (err) {
        setExclusionsError(
          (err as PortfolioError).message || "That change could not be saved.",
        );
      } finally {
        setExclusionsBusy((current) => {
          const next = new Set(current);
          next.delete(key);
          return next;
        });
      }
    },
    [refreshExclusions],
  );

  const toggleExclusion = useCallback(
    async (holding: PortfolioHolding) => {
      const key = holdingKey(holding.source, holding.external_id);
      const existing = exclusions.find((e) => holdingKey(e.source, e.external_id) === key);
      await changeExclusion(key, () =>
        existing ? restoreHolding(existing.id) : excludeHolding(holding),
      );
    },
    [exclusions, changeExclusion],
  );

  const restoreExclusion = useCallback(
    async (exclusion: HoldingExclusion) => {
      await changeExclusion(holdingKey(exclusion.source, exclusion.external_id), () =>
        restoreHolding(exclusion.id),
      );
    },
    [changeExclusion],
  );

  // Counts the Refresh cooldown down one second at a time, purely for the label.
  useEffect(() => {
    if (cooldown <= 0) return;
    const timer = setTimeout(() => setCooldown((seconds) => seconds - 1), 1000);
    return () => clearTimeout(timer);
  }, [cooldown]);

  // Refresh is the one read that is *always* a real one: it skips the painted
  // memory, sends `fresh=1` past the backend's cache, and re-walks every bucket.
  /**
   * Retry a stalled first read (issue #78). Back to the skeleton and re-run the
   * load: not `fresh`, since there is no cache to bypass and no cooldown to
   * respect when nothing was read. An identity stall restarts the wait (and its
   * timeout); a token stall asks Clerk for a token again.
   */
  const retry = useCallback(() => {
    setPhase("loading");
    setReload((current) => ({ key: current.key + 1, fresh: false }));
  }, []);

  const refresh = useCallback(
    () => setReload((current) => ({ key: current.key + 1, fresh: true })),
    [],
  );

  /**
   * Take today's snapshot now, and reload the history line when one lands.
   *
   * The button is awaited rather than fire-and-forget: someone who pressed it is
   * owed an answer. It walks every bucket the snapshot reports, paced, so this
   * takes seconds — which is why the label says "Capturing…" instead of a bare
   * spinner. A day that already has a row comes back `already_captured`, and the
   * label says exactly that rather than pretending to have done work — while
   * the stored reading is offered for replacement (`captureOffer`), because the
   * source's freshness is not the clock's: IND Money serves a stale bank
   * balance until it is refreshed in their app.
   */
  const reloadHistory = useCallback(async () => {
    const captured = await getPortfolioHistory(HISTORY_DAYS);
    const points = toTrendPoints(captured.points);
    setHistory(points);
    setLastCapturedAt(captured.last_captured_at);
    if (lastKnown) {
      lastKnown = { ...lastKnown, history: points, lastCapturedAt: captured.last_captured_at };
    }
  }, []);

  const capture = useCallback(async () => {
    setCaptureState("busy");
    try {
      const result = await capturePortfolioSnapshot();
      if (result.status === "captured") {
        setCaptureState("done");
        await reloadHistory();
      } else if (result.status === "already_captured") {
        setCaptureState("existing");
        setCaptureOffer(result.existing ?? { total_value: "", captured_at: null });
      } else if (result.status === "in_flight") {
        // Opening this page starts a capture when today's row is missing, so
        // pressing the button a second later legitimately finds one running.
        // Nothing failed, and saying "failed" would send the reader looking for
        // a problem that does not exist.
        setCaptureState("in_flight");
      } else {
        // `skipped` (no usable link) and `failed` (the source could not be
        // read) are both "no snapshot exists for today", and the button should
        // not claim otherwise.
        setCaptureState("failed");
      }
    } catch {
      setCaptureState("failed");
    }
  }, [reloadHistory]);

  /**
   * Replace today's reading with a fresh one — the offer above, accepted.
   *
   * Resolves to a sentence for the dialog when the earlier reading was kept
   * (the source could not be read, or only partly), and to `null` on success.
   */
  const recapture = useCallback(async (): Promise<string | null> => {
    setCaptureState("busy");
    try {
      const result = await capturePortfolioSnapshot(undefined, true);
      if (result.status === "recaptured" || result.status === "captured") {
        setCaptureState(result.status === "recaptured" ? "replaced" : "done");
        setCaptureOffer(null);
        await reloadHistory();
        return null;
      }
      setCaptureState("idle");
      if (result.status === "in_flight") {
        return "A capture is already running. Try again in a moment.";
      }
      if (result.reason === "partial_recapture") {
        return "Some holdings could not be read just now, so today's complete earlier reading was kept. Try again in a minute.";
      }
      return "IND Money could not be read just now, so today's earlier reading was kept.";
    } catch {
      setCaptureState("idle");
      return "The snapshot could not be replaced. Today's earlier reading was kept.";
    }
  }, [reloadHistory]);

  /**
   * Return the button to "Capture snapshot" a few seconds after it settles.
   *
   * Every terminal state is a *result*, not a mode: "Captured" is worth reading
   * once and then in the way. Without this the only route back to a usable
   * button is a page reload — which is a silly thing to ask of someone whose
   * capture just failed and who wants to try again.
   */
  useEffect(() => {
    if (captureState === "idle" || captureState === "busy") return;
    const timer = setTimeout(() => setCaptureState("idle"), 5000);
    return () => clearTimeout(timer);
  }, [captureState]);

  // The OAuth URL is prefetched by the consent screen; agreeing navigates to it.
  const runConnect = useCallback((url: string) => {
    window.location.href = url;
  }, []);

  // The Connect button routes through the link-time consent screen (card L1) —
  // there is no path to `/auth/login` here that skips it.
  const connect = useCallback(() => beginConsent(runConnect), [beginConsent, runConnect]);
  // A dead link reconnects through the same consent screen, worded as a
  // replacement (issue #80). No unlink is sent: the row is overwritten by the
  // callback.
  const reconnect = useCallback(
    () => beginConsent(runConnect, "reconnect"),
    [beginConsent, runConnect],
  );

  /**
   * Switch the sector card to one asset type (or back to the whole portfolio).
   *
   * Three clicks in a second used to be three unguarded fetches racing to write
   * the same state, and the slowest one won — the card could end up showing
   * mutual-fund sectors under an "Within US stocks" heading, which is worse than
   * showing nothing. Now the previous request is aborted, only the newest token
   * may write, and the card renders a skeleton rather than the outgoing data
   * while a fetch is open. The label and the bars can never disagree.
   */
  const chooseSector = useCallback(async (assetType: string | null) => {
    const token = (sectorToken.current += 1);
    sectorAborter.current?.abort();
    sectorAborter.current = null;

    setSectorType(assetType);
    setSectorError(null);
    if (assetType === null) {
      setSectorSlices(null);
      setSectorLoading(false);
      return;
    }

    const controller = new AbortController();
    sectorAborter.current = controller;
    setSectorSlices(null);
    setSectorLoading(true);
    try {
      const result = await getPortfolioAllocation(assetType, "sector", controller.signal);
      if (token !== sectorToken.current) return;
      setSectorSlices(result.slices);
    } catch (err) {
      if (token !== sectorToken.current || controller.signal.aborted) return;
      setSectorSlices([]);
      setSectorError((err as PortfolioError).message);
    } finally {
      if (token === sectorToken.current) setSectorLoading(false);
    }
  }, []);

  const holdings = useMemo(() => buckets.flatMap((bucket) => bucket.rows), [buckets]);
  const drillTypes = useMemo(
    () =>
      (summary?.by_asset_type ?? [])
        .filter((slice) => slice.asset_type && slice.asset_type !== "UNKNOWN")
        .map((slice) => slice.asset_type as string),
    [summary],
  );

  /**
   * The privacy flag mirrored into React.
   *
   * The value the formatters read lives at module scope (`privacy.ts`) because
   * they are pure functions called during render. This subscription exists only
   * so a flip re-renders the surface; nothing under this provider is memoised,
   * so one re-render reaches every number on the page. The server snapshot is
   * `false`, which is what the server would have rendered anyway — it paints no
   * amounts at all while `phase` is `loading`.
   */
  const hideAmounts = useAmountsHidden();
  const toggleAmounts = toggleAmountsHidden;

  const demo = summary?.source === "stub";

  const excludedKeys = useMemo(
    () => new Set(exclusions.map((e) => holdingKey(e.source, e.external_id))),
    [exclusions],
  );
  const adjusted = useMemo<ExclusionAdjustment | null>(
    () => (summary ? applyExclusions(summary, holdings, exclusions) : null),
    [summary, holdings, exclusions],
  );

  // The manual addition, live. `summary.manual` is the same figure a moment
  // earlier; the rows are what the reader just changed.
  const manual = useMemo<{ total: number; count: number } | null>(() => {
    if (fds.length) {
      const total = fds.reduce((sum, fd) => sum + (num(fd.current_value) ?? 0), 0);
      return { total, count: fds.length };
    }
    if (fdsLoading && summary?.manual && summary.manual.fd_count > 0) {
      return { total: num(summary.manual.total) ?? 0, count: summary.manual.fd_count };
    }
    return null;
  }, [fds, fdsLoading, summary]);

  // The non-FD half, same rule: the rows in hand beat the summary fetched at load.
  const manualInvestments = useMemo<{ total: number; count: number } | null>(() => {
    if (investments.length) {
      const total = investments.reduce(
        (sum, investment) => sum + (num(investment.current_value) ?? 0),
        0,
      );
      return { total, count: investments.length };
    }
    const block = summary?.manual_investments;
    if (investmentsLoading && block && block.count > 0) {
      return { total: num(block.total) ?? 0, count: block.count };
    }
    return null;
  }, [investments, investmentsLoading, summary]);
  // Never the whole-portfolio fallback while a drill-down is selected: that
  // would print portfolio-wide sectors under a "Within <asset type>" heading.
  const sectorSource =
    sectorType === null ? summary?.by_sector ?? [] : sectorSlices ?? [];

  const value = useMemo<PortfolioContextValue | null>(
    () =>
      summary && adjusted
        ? {
            summary,
            demo,
            history,
            lastCapturedAt,
            buckets,
            holdings,
            loadingHoldings,
            revalidating,
            throttle,
            refresh,
            reconnect,
            cooldown,
            capture,
            captureState,
            captureOffer,
            dismissCaptureOffer: () => setCaptureOffer(null),
            recapture,
            sectorType,
            sectorSource,
            sectorError,
            sectorLoading,
            chooseSector: (assetType: string | null) => void chooseSector(assetType),
            drillTypes,
            overview,
            setOverview,
            hideAmounts,
            toggleAmounts,
            fds,
            fdsLoading,
            fdsNote,
            fdsError,
            refreshFds,
            investments,
            investmentsLoading,
            investmentsNote,
            investmentsError,
            refreshInvestments,
            manual,
            manualInvestments,
            exclusions,
            excludedKeys,
            exclusionsNote,
            exclusionsError,
            exclusionsBusy,
            toggleExclusion,
            restoreExclusion,
            adjusted,
            exclusionsVersion,
          }
        : null,
    [
      summary,
      demo,
      history,
      lastCapturedAt,
      buckets,
      holdings,
      loadingHoldings,
      revalidating,
      throttle,
      refresh,
      reconnect,
      cooldown,
      capture,
      captureState,
      captureOffer,
      recapture,
      sectorType,
      sectorSource,
      sectorError,
      sectorLoading,
      chooseSector,
      drillTypes,
      overview,
      hideAmounts,
      toggleAmounts,
      fds,
      fdsLoading,
      fdsNote,
      fdsError,
      refreshFds,
      investments,
      investmentsLoading,
      investmentsNote,
      investmentsError,
      refreshInvestments,
      manual,
      manualInvestments,
      exclusions,
      excludedKeys,
      exclusionsNote,
      exclusionsError,
      exclusionsBusy,
      toggleExclusion,
      restoreExclusion,
      adjusted,
      exclusionsVersion,
    ],
  );

  if (phase === "locked") return <LockedState />;
  if (phase === "unauthorized") return <UnauthorizedState />;
  if (phase === "connect") {
    return (
      <>
        <ConnectGate onConnect={connect} error={connectError} />
        {consentDialog}
      </>
    );
  }
  if (phase === "error") return <SourceErrorState message={errorMessage} onRetry={refresh} />;
  if (phase === "stalled") return <PortfolioStalledState reason={stallReason} onRetry={retry} />;
  if (phase === "loading" || !value) {
    // Never the bare centered line again: the shell stays shaped around a
    // skeleton while the first read is in flight (issue #78, phase 2).
    return <PortfolioLoadingState />;
  }

  return <PortfolioContext.Provider value={value}>{children}</PortfolioContext.Provider>;
}

/**
 * Fetch holdings for the buckets the snapshot reported, in one batch call.
 *
 * Issue #72, phase 2: this used to be N sequential `getPortfolioHoldings`
 * calls (one per bucket + 180ms pacing + a throttle wait each) — N
 * client↔server roundtrips, each carrying its own identity + database cost
 * even on a cache hit. The backend now fans the same reads out concurrently
 * (`GET /portfolio/holdings/all`, same per-bucket cache rows, same statuses)
 * and this function maps that one response back onto the `Bucket[]` the pages
 * render. Ordered by value so the biggest positions still appear first.
 *
 * Returns the walk it completed, so the caller can remember it for the instant
 * paint.
 */
async function loadHoldings(
  snapshot: PortfolioSummary,
  signal: AbortSignal,
  setBuckets: (update: (current: Bucket[]) => Bucket[]) => void,
  setLoadingHoldings: (value: boolean) => void,
  setThrottle: (value: number | null) => void,
  fresh = false,
  /** The batch, already requested alongside the summary (first load / Refresh). */
  inFlight: Promise<BatchHoldingsResponse> | null = null,
): Promise<Bucket[]> {
  const wanted = new Map<string, { label: string; value: number | null }>();
  for (const slice of snapshot.by_asset_type) {
    const key = slice.asset_type;
    if (!key) continue;
    const label =
      key === "UNKNOWN"
        ? typeLabel(null, slice.asset_type_raw)
        : typeLabel(key, slice.asset_type_raw);
    const existing = wanted.get(key);
    const value = num(slice.current_value);
    if (existing) {
      existing.value = (existing.value ?? 0) + (value ?? 0);
    } else {
      wanted.set(key, { label, value });
    }
  }

  const ordered = [...wanted.entries()].sort(
    (a, b) => (b[1].value ?? 0) - (a[1].value ?? 0),
  );

  const toBucket = (
    assetType: string,
    meta: { label: string; value: number | null },
    status: BucketStatus,
    rows: PortfolioHolding[],
    retryAfter: number | null,
  ): Bucket => ({
    assetType,
    label: meta.label,
    status,
    rows,
    reportedValue: meta.value,
    retryAfter,
  });

  setLoadingHoldings(true);
  let byType = new Map<string, BatchBucket>();
  let batches: BatchBucket[] = [];
  try {
    const response = await (inFlight ?? getPortfolioHoldingsAll(signal, fresh));
    if (signal.aborted) return [];
    batches = response.buckets;
    byType = new Map(response.buckets.map((bucket) => [bucket.asset_type, bucket]));
  } catch (err) {
    // The whole batch failed (the summary already gated, so this is the
    // source, not the reader). Every bucket is an honest error, never a hole.
    if (signal.aborted) return [];
    const failure = err as PortfolioError;
    const status: BucketStatus =
      failure.code === "rate_limited" ? "rate_limited" : "error";
    if (status === "rate_limited") setThrottle(failure.retryAfter);
    const walked = ordered.map(([assetType, meta]) =>
      toBucket(assetType, meta, status, [], failure.retryAfter ?? null),
    );
    setBuckets(() => walked);
    setLoadingHoldings(false);
    return walked;
  }

  const walked = ordered.map(([assetType, meta]) => {
    const batch = byType.get(assetType);
    if (!batch) return toBucket(assetType, meta, "error", [], null);
    return toBucket(assetType, meta, batch.status, batch.holdings, batch.retry_after);
  });
  // Buckets the snapshot never reported but the backend returned anyway: they
  // carry only manual rows (gold, unlisted equity, "other"…), which count
  // toward net worth and so must appear in the table too (issue #55).
  for (const batch of batches) {
    if (wanted.has(batch.asset_type) || !batch.holdings.length) continue;
    const label =
      batch.asset_type === "UNKNOWN" ? "Other manual holdings" : typeLabel(batch.asset_type);
    walked.push(
      toBucket(
        batch.asset_type,
        { label, value: null },
        batch.status,
        batch.holdings,
        batch.retry_after,
      ),
    );
  }
  if (signal.aborted) return [];
  const throttled = walked.filter((bucket) => bucket.status === "rate_limited");
  setThrottle(
    throttled.length
      ? Math.max(...throttled.map((bucket) => bucket.retryAfter ?? 0))
      : null,
  );
  setBuckets(() => walked);
  setLoadingHoldings(false);
  return walked;
}
