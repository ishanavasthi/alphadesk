/**
 * Client-side error reporting (issue #62) — no third-party SDK.
 *
 * The frontend adds no npm dependency for error tracking. Instead this module
 * is the whole client: an error boundary (`components/ErrorReporter.tsx`) plus
 * `window` `error` / `unhandledrejection` listeners call `reportError`, which
 * sanitizes what it was given and POSTs it once to the backend's
 * `/internal/client-error`, where the server re-scrubs it and forwards it to
 * Sentry (or logs it).
 *
 * **Privacy is the hard requirement, and the client is the first gate.** The
 * report carries only a message, a stack, the route *path*, and a source tag:
 *
 * - the route is `window.location.pathname` — never the query string or hash;
 * - free text is pattern-scrubbed for bearer/basic credentials, JWTs,
 *   `?token=`-style query pairs, cookie headers, `token = "..."` pairs, currency
 *   amounts, comma-grouped numbers and long opaque tokens;
 * - nothing else is read: no holdings, no cookies, no auth token, no request
 *   body. The POST itself uses `credentials: "omit"` so the browser cannot
 *   attach cookies even by accident.
 *
 * The server treats this as untrusted input and scrubs again; this layer exists
 * so that even the network request carries nothing private.
 *
 * **Off unless error tracking is configured.** `NEXT_PUBLIC_ERROR_REPORTING_ENABLED`
 * must be `"true"` — set it only on deployments whose backend has `SENTRY_DSN`.
 * With it unset nothing is reported and no listeners are installed, so a
 * deployment without Sentry sends no crash reports from the browser at all. Like
 * every `NEXT_PUBLIC_*` value it is inlined at build time (see `lib/auth.ts`).
 *
 * Reporting is best-effort by design: a failure to report must never become a
 * second error, so everything is caught, and identical errors are de-duplicated
 * (a render loop must not become a request loop) with a hard per-page cap.
 */

import { API_BASE } from "@/lib/api";

export type ErrorSource = "boundary" | "error" | "unhandledrejection";

/** The exact shape the backend schema accepts (`api/routes/client_errors.py`). */
export interface ClientErrorReport {
  message: string;
  stack?: string;
  route?: string;
  source: ErrorSource;
}

export interface ReportInput {
  message: string;
  stack?: string | null;
  route?: string | null;
  source: ErrorSource;
}

const REDACTED = "[redacted]";

/** Field caps, chosen to stay well under the server's 16 KB body cap. */
export const MAX_MESSAGE_CHARS = 1000;
export const MAX_STACK_CHARS = 4000;
export const MAX_ROUTE_CHARS = 300;

/** Never send more than this many reports from one page load. */
export const MAX_REPORTS_PER_PAGE = 5;

/** Server-side cap (`MAX_CLIENT_ERROR_BYTES`); mirrored so we never trip it. */
export const MAX_BODY_BYTES = 16_000;

/**
 * Scrub one free-text string, then truncate it.
 *
 * Ordered from most specific to most generic: header-shaped credentials first
 * (they can contain a URL), then query pairs, then URL/path query strings, then
 * standalone tokens, then money-looking numbers. Over-redaction is acceptable;
 * a leaked token is not.
 */
export function sanitizeText(value: string, limit: number): string {
  if (!value) return "";
  const clean = value
    // Authorization / API-key headers: "Authorization: Bearer ..." up to space.
    .replace(
      /\b(authorization|x-api-key|x-cron-secret)\s*[:=]\s*(?:bearer\s+|basic\s+)?[^\s,;"']+/gi,
      `$1: ${REDACTED}`,
    )
    // `token = "..."`, `secret: ...` pairs (before cookie headers, which would
    // otherwise swallow the rest of the line up to a quote).
    .replace(/\b(token|secret|password|api[_-]?key|session)\s*[:=]\s*["']?[^\s"',;)]+/gi, `$1=${REDACTED}`)
    // Cookie headers run to end of line.
    .replace(/\b((?:set-)?cookie)\s*[:=]\s*[^\n"']+/gi, `$1: ${REDACTED}`)
    // Credential-bearing query pairs in any URL or path.
    .replace(
      /([?&](?:access_token|refresh_token|id_token|token|code|state|secret|key|api_key|apikey|authorization|password|session|cookie)=)[^&\s#"']*/gi,
      `$1${REDACTED}`,
    )
    // Any remaining query string on a URL, then on a bare path.
    .replace(/(https?:\/\/[^\s?#"']+)\?[^\s#"']*/gi, `$1?${REDACTED}`)
    .replace(/(\/[\w\-./{}%:]+)\?[^\s#"']*/g, `$1?${REDACTED}`)
    // Bearer/basic credentials anywhere else.
    .replace(/\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}/gi, `$1 ${REDACTED}`)
    // JWTs.
    .replace(/\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b/g, REDACTED)
    // Money: ₹ amounts and comma-grouped numbers (holdings values).
    .replace(/₹\s?-?[\d,]+(?:\.\d+)?/g, `₹${REDACTED}`)
    .replace(/\b\d{1,3}(?:,\d{2,3}){2,}(?:\.\d+)?\b/g, REDACTED)
    // Long opaque tokens (hex/base64 ids).
    .replace(/\b[A-Za-z0-9_-]{40,}\b/g, REDACTED);
  return clean.slice(0, limit);
}

/**
 * Reduce a route to its pathname: `"/portfolio?token=x"` → `"/portfolio"`.
 *
 * Accepts an absolute URL too, so a caller that passes `location.href` by
 * mistake still cannot leak its query string.
 */
export function toRoute(value?: string | null): string | undefined {
  if (!value) return undefined;
  try {
    const url = new URL(value, "http://placeholder.invalid");
    return sanitizeText(url.pathname || "/", MAX_ROUTE_CHARS);
  } catch {
    return sanitizeText(value, MAX_ROUTE_CHARS) || undefined;
  }
}

/**
 * Build the sanitized report, dropping fields until it fits the byte budget.
 *
 * With the caps above it always fits in ASCII; the byte check is what keeps a
 * stack full of multi-byte characters from being rejected by the server.
 */
export function buildReport(input: ReportInput): ClientErrorReport {
  const report: ClientErrorReport = {
    message: sanitizeText(input.message || "Unknown error", MAX_MESSAGE_CHARS),
    source: input.source,
  };
  const route = toRoute(input.route);
  if (route) report.route = route;

  const stack = input.stack ? sanitizeText(input.stack, MAX_STACK_CHARS) : "";
  if (stack) report.stack = stack;

  const byteLength = (r: ClientErrorReport) =>
    new TextEncoder().encode(JSON.stringify(r)).length;

  if (byteLength(report) > MAX_BODY_BYTES) delete report.stack;
  if (byteLength(report) > MAX_BODY_BYTES) {
    report.message = report.message.slice(0, 200);
  }
  return report;
}

/**
 * Is browser error reporting switched on for this build?
 *
 * Read per call rather than captured in a module constant: Next still inlines
 * the literal `process.env.NEXT_PUBLIC_…` reference at build time, and tests can
 * flip it with `vi.stubEnv` without re-importing the module.
 */
export function errorReportingEnabled(): boolean {
  return process.env.NEXT_PUBLIC_ERROR_REPORTING_ENABLED === "true";
}

/** Fingerprints already sent this page load, so a render loop sends one POST. */
const sent = new Set<string>();

/** Test-only: forget the de-duplication state between cases. */
export function resetErrorReporterForTests(): void {
  sent.clear();
}

function fingerprint(report: ClientErrorReport): string {
  const frames = (report.stack ?? "").split("\n").slice(0, 2).join("\n");
  return `${report.source}|${report.message}|${frames}`;
}

/**
 * Sanitize, de-duplicate and POST one report. Resolves true when a request was
 * actually made. Never throws and never rejects.
 */
export async function reportError(input: ReportInput): Promise<boolean> {
  if (typeof window === "undefined" || !errorReportingEnabled()) return false;
  const report = buildReport(input);
  const key = fingerprint(report);
  if (sent.has(key) || sent.size >= MAX_REPORTS_PER_PAGE) return false;
  sent.add(key);

  try {
    await fetch(`${API_BASE}/internal/client-error`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(report),
      // The intake needs no identity, so it must not carry one: no cookies,
      // no Clerk token. (The reporter never calls `withAuth`.)
      credentials: "omit",
      cache: "no-store",
      keepalive: true,
    });
    return true;
  } catch {
    // Reporting is best-effort; failing to report is not a second error.
    return false;
  }
}

/** Set while the window listeners are installed; the teardown clears it. */
let teardown: (() => void) | null = null;

/**
 * Install the `error` / `unhandledrejection` listeners once, returning their
 * teardown. Idempotent: a second call returns the same teardown instead of
 * stacking a second pair of listeners (which would double every report).
 */
export function installGlobalErrorReporting(): () => void {
  if (typeof window === "undefined" || !errorReportingEnabled()) return () => {};
  if (teardown) return teardown;

  const onError = (event: ErrorEvent) => {
    const error = event.error;
    const message = event.message || (error instanceof Error ? error.message : "");
    // Resource-load errors (a broken <img>) carry nothing actionable.
    if (!message && !error) return;
    void reportError({
      message: message || "Unknown error",
      stack: error instanceof Error ? error.stack : undefined,
      route: window.location.pathname,
      source: "error",
    });
  };

  const onRejection = (event: PromiseRejectionEvent) => {
    const reason: unknown = event.reason;
    const message =
      reason instanceof Error
        ? reason.message
        : typeof reason === "string" && reason
          ? reason
          : "Unhandled promise rejection";
    void reportError({
      message,
      stack: reason instanceof Error ? reason.stack : undefined,
      route: window.location.pathname,
      source: "unhandledrejection",
    });
  };

  window.addEventListener("error", onError);
  window.addEventListener("unhandledrejection", onRejection);
  teardown = () => {
    window.removeEventListener("error", onError);
    window.removeEventListener("unhandledrejection", onRejection);
    teardown = null;
  };
  return teardown;
}
