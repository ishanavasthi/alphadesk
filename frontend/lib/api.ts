// Typed client for the AlphaDesk FastAPI backend (SSE + approval).

import { AUTH_ENABLED, withAuth } from "@/lib/auth";

// Default to 127.0.0.1 (not "localhost") so the browser doesn't try IPv6 ::1,
// where uvicorn isn't listening. Override with NEXT_PUBLIC_API_URL if needed.
export const API_BASE =
  process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "") || "http://127.0.0.1:8000";

/**
 * `fetch`, plus the Clerk session token when there is one.
 *
 * **Every** call to the backend in this file goes through here, so "which
 * requests carry identity" has one answer rather than one per endpoint — the
 * failure mode of the alternative is a single forgotten call site that works
 * fine today and 401s the day F3 turns the gate on.
 *
 * With `NEXT_PUBLIC_AUTH_ENABLED` off (or nobody signed in) `withAuth` returns
 * the caller's headers unchanged and this is a plain `fetch` — same method,
 * same headers, same body as before card F2.
 *
 * Card F3 made the backend per-user, so the Clerk token is the only credential
 * that matters. The interim C0 admin-secret header is **gone** — card L1 removed
 * `withAuth`'s admin path and the backend no longer accepts one anywhere, so no
 * request from this client carries it, on `/portfolio/*` or elsewhere.
 */
async function apiFetch(url: string, init: RequestInit = {}): Promise<Response> {
  return fetch(url, { ...init, headers: await withAuth(init.headers) });
}

export type RiskDecision = "PASS" | "REJECT" | "FLAG";
export type AnalystAction = "buy" | "hold" | "avoid";

export interface AnalystRecommendation {
  symbol: string;
  action: AnalystAction;
  /**
   * The analyst's *directional* conviction: its self-reported probability that
   * the action is right over the horizon (for "buy", that the stock beats NIFTY
   * 50). A model self-assessment, not a calibrated probability, and deliberately
   * separate from `evidence_quality` — see docs/SPECS/B11.md.
   */
  confidence: number;
  /** How much of that view rests on real data. Null on runs before B11. */
  evidence_quality?: number | null;
  /** What the analyst would have needed to be more sure. */
  data_gaps?: string[];
  thesis?: string | null;
  bull_thesis: string;
  bear_thesis: string;
  key_risks: string[];
  catalysts: string[];
  target_price?: number | null;
  time_horizon?: string | null;
  citations: string[];
}

export interface RiskAssessment {
  symbol: string;
  sector?: string | null;
  approved: boolean;
  decision: RiskDecision;
  confidence: number;
  evidence_quality?: number | null;
  /** Guardrails breached. Non-empty means REJECT. */
  violations: string[];
  /** Non-fatal cautions behind a FLAG, e.g. "thin_evidence". Never blocks approval. */
  flags?: string[];
  notes?: string | null;
}

export interface AgentUpdate {
  node: string;
  rejection_reason?: string | null;
  [key: string]: unknown;
}

export interface CompleteEvent {
  run_id: string;
  status: string;
  awaiting_approval: boolean;
  action_id: string | null;
  analyst_recommendations: AnalystRecommendation[];
  risk_assessments: RiskAssessment[];
  rejection_reason?: string | null;
}

export interface ApproveResult {
  run_id: string;
  status: string;
  state: {
    paper_watchlist?: string[];
    approved_actions?: unknown[];
    pending_actions?: unknown[];
    [key: string]: unknown;
  };
}

export interface AnalysisPayload {
  run_id: string;
  query: string;
  status: string;
  awaiting_approval: boolean;
  action_id: string | null;
  analyst_recommendations: AnalystRecommendation[];
  risk_assessments: RiskAssessment[];
  rejection_reason?: string | null;
  paper_watchlist?: string[];
  created_at?: string;
}

/**
 * GET / — cheap liveness ping. Resolves true once the backend answers.
 *
 * The backend runs on a free Hugging Face Space that sleeps when idle, and the
 * first request after a sleep only *starts* the container (~1 min of cold
 * start) while everything in flight fails. Poll the root route until it answers
 * so the rest of the app can wait instead of rendering a false "disconnected".
 */
export async function wakeBackend(
  { attempts = 24, intervalMs = 5000, signal }: WakeOptions = {},
): Promise<boolean> {
  for (let i = 0; i < attempts; i += 1) {
    if (signal?.aborted) return false;
    try {
      const response = await apiFetch(`${API_BASE}/`, { cache: "no-store", signal });
      if (response.ok) return true;
    } catch {
      // Network error while the Space boots — fall through and retry.
    }
    if (i < attempts - 1) {
      await new Promise((resolve) => setTimeout(resolve, intervalMs));
    }
  }
  return false;
}

export interface WakeOptions {
  attempts?: number;
  intervalMs?: number;
  signal?: AbortSignal;
}

/** GET /analysis/{id} — full stored analysis for the /a/<id> view. */
export async function getAnalysis(runId: string): Promise<AnalysisPayload> {
  const response = await apiFetch(`${API_BASE}/analysis/${encodeURIComponent(runId)}`);
  if (response.status === 404) throw new Error("not_found");
  if (!response.ok) throw new Error(`Analysis fetch failed (${response.status}).`);
  return response.json();
}

export interface RunStatusPayload {
  run_id: string;
  status: string;
  query?: string | null;
  action_id: string | null;
  awaiting_approval: boolean;
  next: string[];
  state: Record<string, unknown>;
}

/**
 * GET /status/{id} — the live status of a run, including one still in flight.
 *
 * `/analysis/{id}` only exists once the run has finished (the backend writes the
 * record on the `complete` event), so a run being re-attached mid-flight is a
 * 404 there and a `"running"` here. Same ownership rule as everything else in
 * the Lab: someone else's run is a 404, never a 403.
 */
export async function getRunStatus(runId: string): Promise<RunStatusPayload> {
  const response = await apiFetch(`${API_BASE}/status/${encodeURIComponent(runId)}`, {
    cache: "no-store",
  });
  if (response.status === 404) throw new Error("not_found");
  if (!response.ok) throw new Error(`Status fetch failed (${response.status}).`);
  return response.json();
}

interface StreamHandlers {
  onStart?: (e: { run_id: string; status: string }) => void;
  onUpdate?: (e: AgentUpdate) => void;
  onComplete?: (e: CompleteEvent) => void;
  /** status is the HTTP code when the request itself was rejected (e.g. 409 = not connected). */
  onError?: (message: string, status?: number) => void;
}

/**
 * POST /analyze and dispatch the Server-Sent Events as they stream in.
 * EventSource only supports GET, so we read the POST response body manually.
 */
export async function streamAnalyze(
  query: string,
  handlers: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  let response: Response;
  try {
    response = await apiFetch(`${API_BASE}/analyze`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query }),
      signal,
    });
  } catch (err) {
    // A cancelled request (component unmount / re-query) is not a failure.
    if ((err as Error).name === "AbortError") return;
    handlers.onError?.(`Cannot reach AlphaDesk API at ${API_BASE}. Is the backend running?`);
    return;
  }

  if (!response.ok || !response.body) {
    // FastAPI puts the reason in `detail` — pass it through instead of a bare code.
    let detail = "";
    try {
      detail = ((await response.json()) as { detail?: string }).detail ?? "";
    } catch {
      // non-JSON body (proxy error page); fall back to the status code
    }
    handlers.onError?.(detail || `Request failed (${response.status}).`, response.status);
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const dispatch = (event: string, data: string) => {
    let payload: unknown = {};
    try {
      payload = JSON.parse(data);
    } catch {
      return;
    }
    switch (event) {
      case "start":
        handlers.onStart?.(payload as { run_id: string; status: string });
        break;
      case "update":
        handlers.onUpdate?.(payload as AgentUpdate);
        break;
      case "complete":
        handlers.onComplete?.(payload as CompleteEvent);
        break;
      case "error":
        handlers.onError?.((payload as { error?: string }).error || "Run failed.");
        break;
    }
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let sep: number;
      while ((sep = buffer.indexOf("\n\n")) !== -1) {
        const block = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);

        let event = "message";
        const dataLines: string[] = [];
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) event = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
        }
        if (dataLines.length) dispatch(event, dataLines.join("\n"));
      }
    }
  } catch (err) {
    if ((err as Error).name !== "AbortError") {
      handlers.onError?.((err as Error).message);
    }
  }
}

export interface AuthStatus {
  authenticated: boolean;
  source?: string | null;
  expires_at?: number | null;
  expires_in_sec?: number | null;
  /** The source definitively rejected the stored credential — re-link required. */
  revoked?: boolean;
  /** A stored link the server can no longer decrypt (the encryption key moved). */
  undecryptable?: boolean;
  /**
   * Still linked, but the token could not be renewed just now (network error,
   * IND Money 5xx/429). Not a dead link: Disconnect stays, no Reconnect.
   */
  unverified?: boolean;
  /** Whose status this is, or null when the caller could not be identified. */
  user_id?: string | null;
}

/**
 * GET /auth/status — is **this caller** linked to IND Money?
 *
 * Per-user since F3, JWT-only since L1: the `withAuth` bearer is the credential.
 * The interim admin-secret header was removed with the rest of the F3 §5 path;
 * a caller with no session is answered for nobody, which is the point — this
 * endpoint used to tell the whole internet whether the operator was connected.
 */
export async function getAuthStatus(): Promise<AuthStatus> {
  const response = await apiFetch(`${API_BASE}/auth/status`);
  if (!response.ok) throw new Error(`Auth status failed (${response.status}).`);
  return response.json();
}

/**
 * POST /auth/login — begin OAuth for the signed-in user; returns the URL to open.
 *
 * **JWT-only since F3.** The admin secret is deliberately not sent: a link made
 * under a shared operator secret would have no owner, which is exactly the
 * process-wide credential this card deleted. Signed out, this 401s — and in
 * single-tenant dev (`ALPHADESK_SINGLE_TENANT=1`) the backend links as `local`
 * with no token at all, so the operator's own machine is unaffected.
 */
export async function startAuthLogin(): Promise<string> {
  const response = await apiFetch(`${API_BASE}/auth/login`, {
    method: "POST",
  });
  if (!response.ok) throw new Error(`Login start failed (${response.status}).`);
  const data = await response.json();
  return data.authorization_url as string;
}

/** POST /auth/logout — disconnect the backend from IND Money. */
export async function logoutAuth(): Promise<void> {
  const response = await apiFetch(`${API_BASE}/auth/logout`, { method: "POST" });
  if (!response.ok) throw new Error(`Logout failed (${response.status}).`);
}

/** The confirmation `POST /auth/unlink` returns. */
export interface UnlinkResult {
  /** `unlinked` if a link was removed; `not_linked` if there was none to remove. */
  status: "unlinked" | "not_linked";
  /** True only if the grant was also killed at IND Money's end. */
  upstream_revoked: boolean;
}

/**
 * POST /auth/unlink — disconnect **this caller's** IND Money link (issue #13).
 *
 * Revokes the grant upstream first, then deletes the stored link. JWT-only, like
 * the rest of `/auth/*`; idempotent, so a second press answers `not_linked`
 * rather than failing.
 */
export async function unlinkIndMoney(): Promise<UnlinkResult> {
  const response = await apiFetch(`${API_BASE}/auth/unlink`, { method: "POST" });
  if (!response.ok) throw new Error(`Unlink failed (${response.status}).`);
  return response.json();
}

/** The confirmation `DELETE /account` returns. */
export interface DeleteAccountResult {
  deleted: boolean;
  user_id: string;
  /** True if the broker grant was also killed upstream; false/null otherwise. */
  revoked_upstream: boolean | null;
  revocation_error?: string | null;
}

/**
 * DELETE /account — the DPDP "delete my data" action (card L1).
 *
 * Revokes the broker token upstream, then cascade-deletes the signed-in user
 * and every row they own. JWT-only (the `withAuth` bearer); a user can only
 * delete their **own** data. Irreversible — the caller confirms first.
 */
export async function deleteAccount(): Promise<DeleteAccountResult> {
  const response = await apiFetch(`${API_BASE}/account`, { method: "DELETE" });
  if (!response.ok) throw new Error(`Delete failed (${response.status}).`);
  return response.json();
}

export interface WatchlistItem {
  symbol: string;
  /** The decision, frozen at approval (card F4 — the watchlist persists these). */
  company?: string | null;
  thesis?: string | null;
  confidence?: number | null;
  action?: AnalystAction | null;
  risk_verdict?: RiskDecision | null;
  query?: string | null;
  /** Opaque reference to the originating Lab run; may no longer resolve. */
  run_id?: string | null;
  /** True while the originating run is still openable at /lab/a/<run_id>. */
  run_available?: boolean;
  added_at?: string;
}

/** GET /watchlist — cumulative paper watchlist across runs. */
export async function getWatchlist(): Promise<WatchlistItem[]> {
  const response = await apiFetch(`${API_BASE}/watchlist`);
  if (!response.ok) throw new Error(`Watchlist failed (${response.status}).`);
  const data = await response.json();
  return (data.items as WatchlistItem[]) || [];
}

/** DELETE /watchlist/{symbol} — remove a stock from the paper watchlist. */
export async function removeFromWatchlist(symbol: string): Promise<void> {
  const response = await apiFetch(`${API_BASE}/watchlist/${encodeURIComponent(symbol)}`, {
    method: "DELETE",
  });
  if (!response.ok) throw new Error(`Remove failed (${response.status}).`);
}

// --------------------------------------------------------------------------- //
// Portfolio dashboard (card D1) — read-only, per-user
// --------------------------------------------------------------------------- //
// The interim C0 admin secret was removed at card L1 along with its backend
// half (the F3 §5 checklist). With `NEXT_PUBLIC_AUTH_ENABLED` on, the Clerk
// session token (`withAuth`) is the only credential `/portfolio/*` ever needs.

/** Money arrives as a decimal string — see `backend/api/routes/portfolio.py`. */
export type Money = string | null;

export interface AllocationSlice {
  label: string;
  asset_type: string | null;
  asset_type_raw: string | null;
  invested_amount: Money;
  current_value: string;
  pnl: Money;
  pnl_pct: Money;
  weight_pct: Money;
  us_exposure: boolean;
  currency: string;
}

export interface PortfolioSummary {
  user_id: string;
  source: string;
  as_of: string;
  currency: string;
  net_worth: string;
  current_value: Money;
  invested_total: Money;
  liabilities_total: Money;
  pnl: Money;
  pnl_pct: Money;
  by_asset_type: AllocationSlice[];
  by_asset_class: AllocationSlice[];
  by_sector: AllocationSlice[];
  by_market_cap: AllocationSlice[];
  link_health: "linked" | "expiring" | "needs_relink" | "revoked";
  last_captured_at: string | null;
  /**
   * What the reader tracks here that the source does not report (card B10).
   *
   * Purely **additive**: every other field on this object is the source's own
   * figure, passed through untouched, and this block sits beside them so the
   * dashboard can state the combined number *and* the vendor one. Absent on a
   * backend that predates B10 or has no database — hence optional.
   */
  manual?: ManualTotals | null;
  /**
   * What the reader tracks by hand that is not a fixed deposit (issue #55):
   * gold, property, unlisted shares, EPF elsewhere. Same additive contract as
   * `manual`, kept as its own block so an FD figure can never quietly include a
   * house. Absent on a backend that predates it or has no database.
   */
  manual_investments?: ManualInvestmentTotals | null;
}

/** The manual side of the net worth: what it adds up to, and how many rows. */
export interface ManualTotals {
  total: string;
  fd_count: number;
}

/** The non-FD manual rows: stated values, summed. */
export interface ManualInvestmentTotals {
  total: string;
  count: number;
}

export interface PortfolioHolding {
  source: string;
  external_id: string;
  asset_type: string;
  asset_type_raw: string | null;
  symbol: string | null;
  name: string | null;
  isin: string | null;
  units: Money;
  avg_cost: Money;
  invested_amount: Money;
  current_price: Money;
  current_value: string;
  pnl: Money;
  pnl_pct: Money;
  us_exposure: boolean;
  currency: string;
  as_of: string;
  /** Backend caveat for rows the source misreports (issue #65: FD losses). */
  note: string | null;
}

export interface HoldingsResponse {
  asset_type: string;
  currency: string;
  holdings: PortfolioHolding[];
}

export interface AllocationResponse {
  source: string;
  asset_type: string;
  by: "assets" | "sector" | "market_cap";
  as_of: string;
  currency: string;
  slices: AllocationSlice[];
}

/** One point of captured history. Empty until card S1 starts capturing. */
export interface HistoryPoint {
  date: string;
  net_worth: string;
}

export interface HistoryResponse {
  points: HistoryPoint[];
  last_captured_at: string | null;
  days: number;
  currency: string;
  note?: string;
}

/**
 * A `/portfolio/*` failure the UI can branch on.
 *
 * The backend never returns a bare 500 for a source failure, so `code` is
 * always one the dashboard has a state for: `not_linked` (Connect gate),
 * `rate_limited` (quiet retry notice), `unverified_shape` (the IND_STOCK
 * boundary), `locked` (sign-in not compiled into this build).
 */
export class PortfolioError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryAfter: number | null;

  constructor(status: number, code: string, message: string, retryAfter: number | null = null) {
    super(message);
    this.name = "PortfolioError";
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

/** Everything `/portfolio/*` speaks. `PATCH`/`DELETE` arrived with card B10. */
type PortfolioMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

interface PortfolioRequest {
  method?: PortfolioMethod;
  /** Serialized as JSON when present. Omitted entirely for reads. */
  body?: unknown;
}

async function portfolioFetch<T>(
  path: string,
  signal?: AbortSignal,
  { method = "GET", body }: PortfolioRequest = {},
): Promise<T> {
  // Flag off there is no way to produce a credential, so the build is locked.
  // Flag on, a signed-out visitor is an ordinary state and the backend's 401 is
  // the honest answer — refusing to make the request would render "locked" at
  // somebody who just needs to sign in.
  if (!AUTH_ENABLED) {
    throw new PortfolioError(
      0,
      "locked",
      "Sign-in is not switched on in this build.",
    );
  }

  const init: RequestInit = { method, cache: "no-store", signal };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers = { "Content-Type": "application/json" };
  }

  let response: Response;
  try {
    response = await apiFetch(`${API_BASE}${path}`, init);
  } catch (err) {
    if ((err as Error).name === "AbortError") throw err;
    throw new PortfolioError(0, "unreachable", `Cannot reach AlphaDesk API at ${API_BASE}.`);
  }

  if (response.ok) {
    // 204 is the honest answer to a delete and has no body to parse; asking for
    // one would turn a success into a JSON syntax error.
    if (response.status === 204) return undefined as T;
    return response.json() as Promise<T>;
  }

  // FastAPI puts our structured body in `detail`; a proxy error page will not.
  type Detail = { code?: string; message?: string; retry_after?: number };
  /** FastAPI's own 422 shape: one entry per field that failed validation. */
  type Invalid = { loc?: unknown[]; msg?: string };
  let detail: Detail | Invalid[] | string = "";
  try {
    detail = ((await response.json()) as { detail?: Detail | Invalid[] | string }).detail ?? "";
  } catch {
    detail = "";
  }
  // A body-carrying write can fail FastAPI's own validation, which answers with
  // an *array* of field errors rather than this app's `{code, message}`. Naming
  // the field beats "Request failed (422)." for a reader who mistyped a date.
  if (Array.isArray(detail)) {
    const first = detail[0];
    const field = Array.isArray(first?.loc) ? String(first.loc[first.loc.length - 1]) : "";
    const message = first?.msg || `Request failed (${response.status}).`;
    throw new PortfolioError(
      response.status,
      "invalid",
      field ? `${field}: ${message}` : message,
    );
  }
  if (typeof detail === "string") {
    throw new PortfolioError(
      response.status,
      response.status === 401 ? "unauthorized" : "http_error",
      detail || `Request failed (${response.status}).`,
    );
  }
  throw new PortfolioError(
    response.status,
    detail.code || "http_error",
    detail.message || `Request failed (${response.status}).`,
    typeof detail.retry_after === "number" ? detail.retry_after : null,
  );
}

/**
 * `?fresh=1` — the backend's true cache bypass (issue #15).
 *
 * Only Refresh sends it. An ordinary page load may answer from the read-through
 * cache; a reader who pressed the button asked for the source itself.
 */
const freshParam = (fresh: boolean | undefined, separator: "?" | "&"): string =>
  fresh ? `${separator}fresh=1` : "";

/** GET /portfolio/summary — totals, the snapshot's breakdowns, link health. */
export function getPortfolioSummary(
  signal?: AbortSignal,
  fresh?: boolean,
): Promise<PortfolioSummary> {
  return portfolioFetch<PortfolioSummary>(
    `/portfolio/summary${freshParam(fresh, "?")}`,
    signal,
  );
}

/**
 * GET /portfolio/holdings — rows for **one** asset type.
 *
 * Singular on purpose: the source is queried per asset type and rate-limits per
 * tool, so callers ask for the buckets the summary actually reported instead of
 * walking the enum.
 */
export function getPortfolioHoldings(
  assetType: string,
  signal?: AbortSignal,
  fresh?: boolean,
): Promise<HoldingsResponse> {
  return portfolioFetch<HoldingsResponse>(
    `/portfolio/holdings?asset_type=${encodeURIComponent(assetType)}${freshParam(fresh, "&")}`,
    signal,
  );
}

/** One bucket of the batch walk (issue #72, phase 2). Same status vocabulary. */
export interface BatchBucket {
  asset_type: string;
  status: "ok" | "unsupported" | "unverified" | "rate_limited" | "error";
  holdings: PortfolioHolding[];
  retry_after: number | null;
}

export interface BatchHoldingsResponse {
  buckets: BatchBucket[];
}

/**
 * GET /portfolio/holdings/all — every reported bucket in one response.
 *
 * The dashboard's bucket walk used to be N sequential calls here; the backend
 * now fans them out concurrently (same calls, same per-bucket cache rows, same
 * statuses) and this is the one call that replaces the walk.
 */
export function getPortfolioHoldingsAll(
  signal?: AbortSignal,
  fresh?: boolean,
): Promise<BatchHoldingsResponse> {
  return portfolioFetch<BatchHoldingsResponse>(
    `/portfolio/holdings/all${freshParam(fresh, "?")}`,
    signal,
  );
}

/** GET /portfolio/allocation — one (asset_type, by) slice, fetched on demand. */
export function getPortfolioAllocation(
  assetType: string,
  by: "assets" | "sector" | "market_cap",
  signal?: AbortSignal,
  fresh?: boolean,
): Promise<AllocationResponse> {
  return portfolioFetch<AllocationResponse>(
    `/portfolio/allocation?asset_type=${encodeURIComponent(assetType)}&by=${by}` +
      freshParam(fresh, "&"),
    signal,
  );
}

/** GET /portfolio/history — one point per captured day, oldest first. */
export function getPortfolioHistory(days = 90, signal?: AbortSignal): Promise<HistoryResponse> {
  return portfolioFetch<HistoryResponse>(`/portfolio/history?days=${days}`, signal);
}

// --------------------------------------------------------------------------- #
// Projection (issue #57) — scenario arithmetic, not a forecast
// --------------------------------------------------------------------------- #

/** One year of the projection. `year: 0` is today, before anything moves. */
export interface ProjectionYear {
  year: number;
  /** Projected corpus at the end of that year. */
  value: string;
  /** Contributions made by then (the opening corpus is not counted here). */
  contributed: string;
  /** The part of `value` the assumed return produced. Negative is possible. */
  growth: string;
}

export interface ProjectionAssumptions {
  corpus: string;
  cagr_pct: string;
  monthly_contribution: string;
  years: number;
  compounding: "monthly";
  contribution_timing: "end_of_month";
}

export interface ProjectionResponse {
  currency: string;
  /**
   * Always `"arithmetic"`. The series is a deterministic computation on the
   * user's assumptions — never a model's guess at returns.
   */
  basis: "arithmetic";
  /** The mandatory framing sentence; surfaces render it verbatim. */
  label: string;
  assumptions: ProjectionAssumptions;
  series: ProjectionYear[];
  note: string;
}

export interface ProjectionInput {
  corpus: string;
  cagr_pct: string;
  monthly_contribution: string;
  years: number;
}

/**
 * POST /portfolio/projection — the year-by-year series for these assumptions.
 *
 * Money goes over as strings for the same reason it comes back as strings: the
 * backend computes in `Decimal`, and a float on the way in would round before
 * the first month. The response is labelled arithmetic; the UI must keep that
 * label visible.
 */
export function getProjection(
  input: ProjectionInput,
  signal?: AbortSignal,
): Promise<ProjectionResponse> {
  return portfolioFetch<ProjectionResponse>("/portfolio/projection", signal, {
    method: "POST",
    body: input,
  });
}

// --------------------------------------------------------------------------- #
// Goal (issue #58) — arithmetic toward a target, reusing the projection walk
// --------------------------------------------------------------------------- #

/**
 * The latest complete captured total the goal is measured against — excluded
 * holdings left out and manual FDs added, the same basis as the Projection
 * card — plus every caveat the history carries. `value` is `null` when no
 * complete snapshot exists — the card must say what is unknown rather than
 * plan from an invented zero.
 */
export interface GoalCorpus {
  value: string | null;
  /** The IST day of the snapshot used. Never implied to be today. */
  as_of: string | null;
  source: "latest_complete_snapshot";
  /** Captured days (not the span). */
  history_days: number;
  first_captured_on: string | null;
  /** Captured days are fewer than the calendar span they sit in. */
  has_gaps: boolean;
  /** Days between the latest capture and today. */
  age_days: number | null;
  /** The latest day had buckets it could not read, so it was skipped. */
  partial: boolean;
  /** The skipped day's failed buckets. */
  buckets_failed: Array<{ asset_type: string; reason: string }>;
  skipped_partial_on: string | null;
}

/** `reached` means the corpus covers it; `unknown` means there is no corpus. */
export type GoalStatus =
  | "reached"
  | "on_track"
  | "short"
  | "unreachable"
  | "unknown";

export interface GoalResponse {
  currency: string;
  /** Always `"arithmetic"`; never a model's guess at returns. */
  basis: "arithmetic";
  /** The mandatory framing sentence; surfaces render it verbatim. */
  label: string;
  /** `months`: whole months left before the target year ends — the walk's horizon. */
  goal: { target_amount: string; target_year: number; years: number; months: number };
  assumptions: {
    cagr_pct: string;
    monthly_contribution: string | null;
    compounding: "monthly";
    contribution_timing: "end_of_month";
  };
  corpus: GoalCorpus;
  /** Smallest monthly contribution whose own projection reaches the target. */
  required_monthly: string | null;
  /** Corpus as a share of the target. */
  progress_pct: string | null;
  /** The stated contribution as a share of the required run-rate. */
  run_rate_pct: string | null;
  /** Where the same walk lands with the stated contribution. */
  projected_value: string | null;
  status: GoalStatus;
  note: string | null;
}

export interface GoalInput {
  target_amount: string;
  target_year: number;
  monthly_contribution?: string;
  cagr_pct?: string;
}

/**
 * POST /portfolio/goal — the plan for one stated goal, measured against the
 * latest daily snapshot.
 *
 * Money goes over as strings for the same reason it comes back as strings: the
 * backend computes in `Decimal`. The response is labelled arithmetic and the
 * UI must keep that label visible.
 */
export function getGoal(
  input: GoalInput,
  signal?: AbortSignal,
): Promise<GoalResponse> {
  return portfolioFetch<GoalResponse>("/portfolio/goal", signal, {
    method: "POST",
    body: input,
  });
}

// --------------------------------------------------------------------------- #
// Top movers (card B8)
// --------------------------------------------------------------------------- #

/**
 * Why a row is in the list it is in — the honest-data core of the movers card.
 *
 * `price` rows carry units and a price at both ends, so their percentage is a
 * real market move and only they are ranked. `balance` rows (savings, FDs) have
 * no price: their delta is money moved, not a move. `opened`/`closed` existed at
 * only one endpoint and have no comparison at all — never a ±100%.
 */
export type MoverBasis = "price" | "balance" | "opened" | "closed";

export interface MoverRow {
  source: string;
  external_id: string;
  asset_type: string;
  name: string | null;
  symbol: string | null;
  basis: MoverBasis;
  start_price: Money;
  end_price: Money;
  start_value: Money;
  end_value: Money;
  change_abs: Money;
  change_pct: Money;
  currency: string;
}

/** A window's two ends. Either side is `null` when no day could be found. */
export interface MoversWindow {
  from: string | null;
  to: string | null;
}

/** A bucket that failed on one of the compared days, so its rows are unknown. */
export interface MoversExclusion {
  asset_type: string;
  reason: string;
}

export interface MoversResponse {
  requested: MoversWindow;
  compared: MoversWindow;
  note: string | null;
  gainers: MoverRow[];
  losers: MoverRow[];
  flows: MoverRow[];
  opened: MoverRow[];
  closed: MoverRow[];
  excluded: MoversExclusion[];
}

/**
 * GET /portfolio/movers — ranked gainers/losers between two captured days.
 *
 * Dates only: the presets (1D/1W/1M/3M/YTD) are a frontend concern, and the API
 * snaps whatever window it is given to the days it actually captured. Omitting
 * `to` means the latest captured day; omitting `from` means seven attributed
 * days before it.
 */
export function getMovers(
  from?: string,
  to?: string,
  limit?: number,
  signal?: AbortSignal,
): Promise<MoversResponse> {
  const params = new URLSearchParams();
  if (from) params.set("from", from);
  if (to) params.set("to", to);
  if (limit !== undefined) params.set("limit", String(limit));
  const query = params.toString();
  return portfolioFetch<MoversResponse>(`/portfolio/movers${query ? `?${query}` : ""}`, signal);
}

/** A stored reading of one day: what a capture kept or replaced. */
export interface CapturedReading {
  total_value: string;
  captured_at: string | null;
}

/** The outcome of a capture attempt. `in_flight` means one was already running. */
export interface CaptureResult {
  status: "captured" | "already_captured" | "recaptured" | "skipped" | "failed" | "in_flight";
  captured_on: string | null;
  holdings?: number;
  /** `partial_recapture` when a recapture was refused to protect a complete day. */
  reason?: string | null;
  /** The day's stored reading, when one was kept (`already_captured`, a refused recapture). */
  existing?: CapturedReading | null;
  /** The reading a `recaptured` call replaced. */
  replaced?: CapturedReading | null;
}

/**
 * POST /portfolio/capture — take today's snapshot now.
 *
 * Behind the same gate as the reads, because it acts on the same account.
 * Idempotent: a day that already has a row answers `already_captured` (with the
 * stored reading in `existing`) rather than taking a second one.
 *
 * `replace` is the reader's explicit "recapture now": today's reading is re-read
 * and replaced. IND Money serves a stale bank balance until it is refreshed in
 * their app, so the first reading of a day is not necessarily the true one. A
 * failed or partial read keeps the earlier reading.
 */
export function capturePortfolioSnapshot(
  signal?: AbortSignal,
  replace = false,
): Promise<CaptureResult> {
  return portfolioFetch<CaptureResult>(
    `/portfolio/capture${replace ? "?replace=1" : ""}`,
    signal,
    { method: "POST" },
  );
}

// --------------------------------------------------------------------------- #
// Manual fixed deposits (card B10)
// --------------------------------------------------------------------------- #

/** How the interest is added back. Indian bank FDs are quarterly by default. */
export type FdCompounding = "monthly" | "quarterly" | "half_yearly" | "yearly" | "simple";

/**
 * One manually-entered fixed deposit, with its accrual recomputed by the server.
 *
 * The terms (`principal`, `rate_pct`, `compounding`, the two dates) are what the
 * reader typed; everything from `current_value` down is derived from them on
 * **every read** — that recomputation is the whole of the "tracking". Money is a
 * decimal string here for the same reason it is everywhere else on this surface:
 * a float would round somebody's deposit.
 */
export interface ManualFd {
  id: string;
  label: string;
  principal: string;
  rate_pct: string;
  compounding: FdCompounding;
  start_date: string;
  maturity_date: string;
  current_value: string;
  accrued_interest: string;
  maturity_value: string;
  matured: boolean;
  days_to_maturity: number;
  created_at: string;
  updated_at: string;
}

export interface ManualFdList {
  fds: ManualFd[];
  /**
   * Why the list is empty when it is empty for a reason — a backend running
   * without `DATABASE_URL` answers 200 with this note rather than a 500, and the
   * card repeats it instead of claiming the reader owns no deposits.
   */
  note: string | null;
}

/** The terms a write sends. `compounding` defaults to quarterly server-side. */
export interface ManualFdInput {
  label: string;
  principal: string;
  rate_pct: string;
  compounding?: FdCompounding;
  start_date: string;
  maturity_date: string;
}

/** GET /portfolio/fds — every manual FD this caller owns, freshly accrued. */
export function listFds(signal?: AbortSignal): Promise<ManualFdList> {
  return portfolioFetch<ManualFdList>("/portfolio/fds", signal);
}

/** POST /portfolio/fds — record a deposit. 503 `no_database` when there is none. */
export function createFd(input: ManualFdInput, signal?: AbortSignal): Promise<ManualFd> {
  return portfolioFetch<ManualFd>("/portfolio/fds", signal, { method: "POST", body: input });
}

/** PATCH /portfolio/fds/{id} — change any term; the accrual follows. */
export function updateFd(
  id: string,
  patch: Partial<ManualFdInput>,
  signal?: AbortSignal,
): Promise<ManualFd> {
  return portfolioFetch<ManualFd>(`/portfolio/fds/${encodeURIComponent(id)}`, signal, {
    method: "PATCH",
    body: patch,
  });
}

/** DELETE /portfolio/fds/{id} — 204. Someone else's id is a 404, never a 403. */
export function deleteFd(id: string, signal?: AbortSignal): Promise<void> {
  return portfolioFetch<void>(`/portfolio/fds/${encodeURIComponent(id)}`, signal, {
    method: "DELETE",
  });
}

// --------------------------------------------------------------------------- #
// Manual investments (issue #55) — user-supplied holdings
// --------------------------------------------------------------------------- #

/**
 * The manual asset classes the card offers.
 *
 * Fixed deposits are deliberately absent: they have their own card and their
 * own terms-based valuation (`ManualFd`), and a second way to enter one would
 * be a second way to count it.
 */
export type ManualInvestmentKind =
  | "gold"
  | "unlisted_equity"
  | "real_estate"
  | "epf"
  | "ppf"
  | "nps"
  | "bond"
  | "other";

/**
 * One manually-entered holding whose value only the reader can state.
 *
 * `current_value` is theirs, not a market quote, and `valued_on` is the day it
 * was true. `pnl`/`pnl_pct` are the server's derivation from the optional cost
 * basis (`invested_amount`) and are null when it is unknown.
 */
export interface ManualInvestment {
  id: string;
  kind: ManualInvestmentKind;
  asset_type: string;
  asset_type_raw: string | null;
  label: string;
  invested_amount: string | null;
  current_value: string;
  pnl: string | null;
  pnl_pct: string | null;
  valued_on: string;
  created_at: string;
  updated_at: string;
}

export interface ManualInvestmentList {
  investments: ManualInvestment[];
  /** Why the list is empty when it is empty for a reason (no database). */
  note: string | null;
}

/** What a write sends. `invested_amount` omitted means "cost basis unknown". */
export interface ManualInvestmentInput {
  kind: ManualInvestmentKind;
  label: string;
  invested_amount?: string | null;
  current_value: string;
  valued_on: string;
}

/** GET /portfolio/manual-investments — every manual holding this caller owns. */
export function listInvestments(signal?: AbortSignal): Promise<ManualInvestmentList> {
  return portfolioFetch<ManualInvestmentList>("/portfolio/manual-investments", signal);
}

/** POST /portfolio/manual-investments — 503 `no_database` when there is none. */
export function createInvestment(
  input: ManualInvestmentInput,
  signal?: AbortSignal,
): Promise<ManualInvestment> {
  return portfolioFetch<ManualInvestment>("/portfolio/manual-investments", signal, {
    method: "POST",
    body: input,
  });
}

/** PATCH /portfolio/manual-investments/{id} — an explicit null clears cost basis. */
export function updateInvestment(
  id: string,
  patch: Partial<ManualInvestmentInput>,
  signal?: AbortSignal,
): Promise<ManualInvestment> {
  return portfolioFetch<ManualInvestment>(
    `/portfolio/manual-investments/${encodeURIComponent(id)}`,
    signal,
    { method: "PATCH", body: patch },
  );
}

/** DELETE /portfolio/manual-investments/{id} — 204. Someone else's id is 404. */
export function deleteInvestment(id: string, signal?: AbortSignal): Promise<void> {
  return portfolioFetch<void>(
    `/portfolio/manual-investments/${encodeURIComponent(id)}`,
    signal,
    { method: "DELETE" },
  );
}

// --------------------------------------------------------------------------- #
// Excluded holdings (#65 follow-up)
// --------------------------------------------------------------------------- #

/**
 * A source holding the reader has told AlphaDesk to leave out of every figure.
 *
 * Identity only — M1's `(source, external_id)` pair — plus display copies of
 * the type and name, so a row the source stops returning can still be named
 * and restored. The value is never stored: the dashboard subtracts whatever the
 * source reports for the row now, and the server does the same for history.
 */
export interface HoldingExclusion {
  id: string;
  source: string;
  external_id: string;
  asset_type: string;
  name: string | null;
  created_at: string;
}

export interface HoldingExclusionList {
  exclusions: HoldingExclusion[];
  /** Why the list is empty when there is no database behind it. */
  note: string | null;
}

/** GET /portfolio/exclusions — the caller's excluded holdings. */
export function listExclusions(signal?: AbortSignal): Promise<HoldingExclusionList> {
  return portfolioFetch<HoldingExclusionList>("/portfolio/exclusions", signal);
}

/** POST /portfolio/exclusions — idempotent; excluding twice returns the same row. */
export function excludeHolding(
  holding: Pick<PortfolioHolding, "source" | "external_id" | "asset_type" | "name">,
  signal?: AbortSignal,
): Promise<HoldingExclusion> {
  return portfolioFetch<HoldingExclusion>("/portfolio/exclusions", signal, {
    method: "POST",
    body: {
      source: holding.source,
      external_id: holding.external_id,
      asset_type: holding.asset_type,
      name: holding.name,
    },
  });
}

/** DELETE /portfolio/exclusions/{id} — put the holding back into the figures. */
export function restoreHolding(id: string, signal?: AbortSignal): Promise<void> {
  return portfolioFetch<void>(`/portfolio/exclusions/${encodeURIComponent(id)}`, signal, {
    method: "DELETE",
  });
}

// --------------------------------------------------------------------------- #
// Allocation targets and drift (issue #59)
// --------------------------------------------------------------------------- #

/**
 * One bucket's target share, as stored.
 *
 * `bucket_key` is the snapshot's own bucket vocabulary (an asset-type value).
 * `band_pct` is what the reader set and may be null; `effective_band_pct` is
 * the band actually used (5 when they set none), resolved server-side so the
 * card never re-implements the default.
 */
export interface AllocationTarget {
  bucket_key: string;
  target_pct: Money;
  band_pct: Money;
  effective_band_pct: Money;
  updated_at: string | null;
}

export interface AllocationTargetList {
  targets: AllocationTarget[];
  /** Why the list is empty when it is empty for a reason (no database). */
  note: string | null;
}

/** What one row of a PUT sends. `band_pct` omitted = the default band. */
export interface AllocationTargetInput {
  bucket_key: string;
  target_pct: string;
  band_pct?: string | null;
}

/**
 * A bucket's standing against its target.
 *
 * `status` is the only thing that decides an alert:
 * - `alert`    -- drift is strictly beyond the band;
 * - `within`   -- at or inside it;
 * - `unknown`  -- the latest day could not read this bucket (or there is no
 *                 snapshot). `current_pct` is null, never 0;
 * - `no_target` -- the bucket was read but the reader set no target for it.
 *
 * `cause` is always `"unattributed"` until flow-aware net worth (B1) exists:
 * a snapshot difference cannot tell a transfer apart from a market move.
 */
export type DriftStatus = "alert" | "within" | "unknown" | "no_target";

export interface DriftBucket {
  bucket_key: string;
  target_pct: Money;
  band_pct: string;
  current_pct: Money;
  current_value: Money;
  drift_pct: Money;
  status: DriftStatus;
  /** The recorded reason the reading is unknown (`throttled`, `no_snapshot`, …). */
  partial_reason: string | null;
  cause: "unattributed";
}

export interface DriftResponse {
  /** The captured day compared against, or null when none exists yet. */
  as_of: string | null;
  buckets: DriftBucket[];
  /** Buckets that day failed to read, straight off the snapshot's marker. */
  partial: Array<{ asset_type: string; reason: string }>;
  note: string | null;
  /** The one statement of when cause attribution will exist. Always present. */
  attribution_note: string;
}

/** GET /portfolio/targets -- the caller's target set. */
export function listAllocationTargets(signal?: AbortSignal): Promise<AllocationTargetList> {
  return portfolioFetch<AllocationTargetList>("/portfolio/targets", signal);
}

/** PUT /portfolio/targets -- replace the whole set atomically. */
export function putAllocationTargets(
  targets: AllocationTargetInput[],
  signal?: AbortSignal,
): Promise<AllocationTargetList> {
  return portfolioFetch<AllocationTargetList>("/portfolio/targets", signal, {
    method: "PUT",
    body: { targets },
  });
}

/** GET /portfolio/drift -- current vs target per bucket, latest captured day. */
export function getAllocationDrift(signal?: AbortSignal): Promise<DriftResponse> {
  return portfolioFetch<DriftResponse>("/portfolio/drift", signal);
}

// --------------------------------------------------------------------------- #
// AI overview (card A1)
// --------------------------------------------------------------------------- #

/** One computed metric — the number is always Python-computed, never the model's. */
export interface OverviewMetric {
  key: string;
  label: string;
  unit: "inr" | "pct" | "ratio" | "count" | "text";
  available: boolean;
  /** The canonical rendering the narrative chips also use, e.g. "₹10,07,655". */
  display: string;
  value: string | null;
  text: string | null;
  detail: string | null;
  signed: boolean;
}

/** A narrative segment: literal prose, or a chip referencing a computed metric. */
export type OverviewSegment =
  | { text: string }
  | { metric: string; display: string; label: string; detail: string | null; available: boolean };

export interface OverviewParagraph {
  segments: OverviewSegment[];
}

export interface OverviewComplete {
  status: "complete" | "degraded";
  degraded: boolean;
  /** Why the narrative is absent: "llm_unavailable" | "spend_cap" | "error" | null. */
  reason: string | null;
  narrative: OverviewParagraph[];
  scripted: boolean;
  metrics: OverviewMetric[];
  agents: { node: string; status: string }[];
  /** True when the backend replayed today's already-written narrative. */
  saved?: boolean;
}

export interface OverviewHandlers {
  onStart?: (data: { status: string; agents: string[] }) => void;
  onUpdate?: (data: { node: string; status: string }) => void;
  onComplete?: (data: OverviewComplete) => void;
  onError?: (message: string, status?: number) => void;
}

/**
 * POST /portfolio/overview — stream the AI narrative over Python-computed metrics.
 *
 * Same gate as the rest of `/portfolio/*` (Clerk JWT). The stream always ends
 * in a `complete` event carrying every
 * metric; when the model is unavailable that event is flagged `degraded` and the
 * narrative is empty — the panel then renders "AI overview unavailable" while
 * every number still shows. A source failure (unlinked, throttled) is a normal
 * HTTP error **before** the stream opens, surfaced through `onError`.
 *
 * The narrative is written once per IST day: without `force` the backend replays
 * whatever it already wrote today (same events, no `update`s, no spend). Pass
 * `force` — the Regenerate button, and only that — to re-run the agents and
 * overwrite the day's saved copy.
 */
export async function streamOverview(
  handlers: OverviewHandlers,
  signal?: AbortSignal,
  options?: { force?: boolean },
): Promise<void> {
  if (!AUTH_ENABLED) {
    handlers.onError?.("Sign-in is not switched on in this build.", 0);
    return;
  }

  const url = `${API_BASE}/portfolio/overview${options?.force ? "?force=1" : ""}`;
  let response: Response;
  try {
    response = await apiFetch(url, {
      method: "POST",
      cache: "no-store",
      signal,
    });
  } catch (err) {
    if ((err as Error).name === "AbortError") return;
    handlers.onError?.(`Cannot reach AlphaDesk API at ${API_BASE}.`);
    return;
  }

  if (!response.ok || !response.body) {
    type Detail = { code?: string; message?: string };
    let message = `Request failed (${response.status}).`;
    try {
      const detail = ((await response.json()) as { detail?: Detail | string }).detail;
      if (typeof detail === "string") message = detail || message;
      else if (detail?.message) message = detail.message;
    } catch {
      /* non-JSON error page */
    }
    handlers.onError?.(message, response.status);
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  const dispatch = (event: string, data: string) => {
    let payload: unknown = {};
    try {
      payload = JSON.parse(data);
    } catch {
      return;
    }
    switch (event) {
      case "start":
        handlers.onStart?.(payload as { status: string; agents: string[] });
        break;
      case "update":
        handlers.onUpdate?.(payload as { node: string; status: string });
        break;
      case "complete":
        handlers.onComplete?.(payload as OverviewComplete);
        break;
      case "error":
        handlers.onError?.((payload as { error?: string }).error || "Overview failed.");
        break;
    }
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let sep: number;
      while ((sep = buffer.indexOf("\n\n")) !== -1) {
        const block = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        let event = "message";
        const dataLines: string[] = [];
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) event = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
        }
        if (dataLines.length) dispatch(event, dataLines.join("\n"));
      }
    }
  } catch (err) {
    if ((err as Error).name !== "AbortError") handlers.onError?.((err as Error).message);
  }
}

/** POST /approve — approve or reject the staged batch for a run. */
export async function approve(
  actionId: string,
  approved: boolean,
): Promise<ApproveResult> {
  const response = await apiFetch(`${API_BASE}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action_id: actionId, approved }),
  });
  if (!response.ok) {
    throw new Error(`Approve failed (${response.status}).`);
  }
  return response.json();
}
