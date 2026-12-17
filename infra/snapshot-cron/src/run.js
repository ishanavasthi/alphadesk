// The nightly snapshot trigger, as a pure function of (cron, env, deps).
//
// **Why this exists (#94).** GitHub's `schedule` event is best-effort, and by
// November 2026 it was starting the 23:45 IST run a median 5 h 24 m late. Past
// 06:00 IST the backend (correctly) files a capture under the *next* day, so a
// late night lost its snapshot and mislabelled the following one. Cloudflare
// cron triggers fire on the minute; this Worker is now the primary trigger and
// `.github/workflows/snapshot.yml` is the backup.
//
// It calls the same endpoints, with the same retry discipline, as that
// workflow: retry only what a retry can fix, and fail loudly otherwise, because
// a missed snapshot cannot be backfilled.
//
// **Two crons, not three (#96).** The 01:00 retry also does the nightly prune,
// after the snapshot, so the Worker needs 2 of the account's 5 free cron
// triggers instead of 3. The 23:45 primary never prunes.
//
// **The AMFI fund ingest rides on the same 01:00 run (#43).** AMFI publishes
// NAVAll.txt around 23:00 IST; 01:00 is safely after it, and folding it in
// keeps the Worker at 2 crons. It runs after the snapshot step **whether or not
// the snapshot succeeded** (the daily file is a point-in-time snapshot too, so
// a skipped night is a missing NAV day), and before the prune, because
// unrecoverable data comes before housekeeping. A failed ingest fails the run
// with an AMFI-specific message.
//
// Everything with a side effect (fetch, sleep, the clock, logging) is injected,
// so test/run.test.js can drive it on a virtual clock.

const PRIMARY_CRON = "15 18 * * *"; // 23:45 IST
const RETRY_CRON = "30 19 * * *"; // 01:00 IST, same attributed day
/** Both capture crons; only the retry also cleans up. */
export const CAPTURE_CRONS = [PRIMARY_CRON, RETRY_CRON];

// Budgets. Cloudflare kills a scheduled invocation at 15 minutes of wall time,
// so the worst case is computed, not guessed (and pinned by a test):
//   wake 240 s + one 20 s overrun + 3 x 170 s + 15 + 30 s backoff = 815 s.
// The retry's prune only starts when PRUNE_TIMEOUT_SECONDS + PRUNE_MARGIN_SECONDS
// of that budget remain, so a capture that expensive skips it instead of
// crossing the limit.
export const CRON_WALL_BUDGET_SECONDS = 15 * 60;
export const WAKE_BUDGET_SECONDS = 240;
export const WAKE_FETCH_TIMEOUT_SECONDS = 20;
export const WAKE_SLEEP_SECONDS = 10;
export const TRIGGER_ATTEMPTS = 3;
export const TRIGGER_TIMEOUT_SECONDS = 170;
export const TRIGGER_BACKOFF_SECONDS = [15, 30];
export const PRUNE_TIMEOUT_SECONDS = 120;
export const PRUNE_MARGIN_SECONDS = 30;
// The ingest downloads ~2 MB from AMFI (60 s backend timeout) and upserts
// ~14k schemes; 180 s is generous. Same skip-if-short rule as the prune.
export const AMFI_TIMEOUT_SECONDS = 180;
export const AMFI_MARGIN_SECONDS = 30;

const defaultDeps = {
  fetch: (...args) => fetch(...args),
  sleep: (s) => new Promise((resolve) => setTimeout(resolve, s * 1000)),
  now: () => Date.now(),
  log: (...args) => console.log(...args),
};

/** Run the job for the cron expression that fired. Resolves with a summary, throws on failure. */
export async function runScheduled(cron, env, deps = {}) {
  const d = { ...defaultDeps, ...deps };
  const startedAt = d.now();
  const root = (env.BACKEND_URL || "").replace(/\/+$/, "");
  const secret = env.CRON_SECRET || "";

  if (!CAPTURE_CRONS.includes(cron)) {
    throw new Error(`Unknown cron "${cron}" — nothing was run.`);
  }
  const missing = [!root && "BACKEND_URL", !secret && "CRON_SECRET"].filter(Boolean);
  if (missing.length) {
    throw new Error(`Not configured: ${missing.join(", ")}. Nothing was run.`);
  }

  const awake = await wake(root, d);
  if (!awake) {
    throw new Error(
      `Backend never answered 200 within ${WAKE_BUDGET_SECONDS}s (${root}/). ` +
        "Nothing was captured; tonight's data depends on the retry.",
    );
  }
  // The 23:45 primary only captures; the 01:00 retry also ingests AMFI and prunes.
  if (cron !== RETRY_CRON) return capture(root, secret, d);

  let summary;
  let captureError = null;
  try {
    summary = await capture(root, secret, d);
  } catch (err) {
    captureError = err;
  }
  const amfi = await amfiIngest(root, secret, d, startedAt);
  if (captureError) {
    if (amfi.error) d.log(`AMFI fund ingest also failed: ${amfi.error}`);
    throw captureError;
  }
  const result = { ...summary, amfi, cleanup: await cleanup(root, secret, d, startedAt) };
  if (amfi.error) {
    throw new Error(`AMFI fund ingest failed (the snapshot succeeded): ${amfi.error}`);
  }
  return result;
}

/**
 * POST /internal/amfi-ingest once, budget permitting. Never throws: returns
 * `{ skipped }`, `{ skipped: false, result }` or `{ skipped: false, error }`, so
 * the caller can still report the snapshot's own outcome first.
 *
 * The backend answers 502 (`amfi_fetch_failed` / `amfi_file_rejected`) and
 * writes nothing when AMFI's file is missing, an error page, cut off or nearly
 * empty, so a non-200 here is a night with no NAVs stored.
 */
async function amfiIngest(root, secret, d, startedAt) {
  const remaining = CRON_WALL_BUDGET_SECONDS - (d.now() - startedAt) / 1000;
  const needed = AMFI_TIMEOUT_SECONDS + AMFI_MARGIN_SECONDS;
  if (remaining < needed) {
    d.log(
      `AMFI ingest skipped: ${Math.floor(remaining)}s left of the ${CRON_WALL_BUDGET_SECONDS}s cron ` +
        `budget, need ${needed}s (${AMFI_TIMEOUT_SECONDS}s ingest + ${AMFI_MARGIN_SECONDS}s margin)`,
    );
    return { skipped: true, remaining_seconds: Math.floor(remaining) };
  }
  const url = `${root}/internal/amfi-ingest`;
  let status = 0;
  let body = null;
  try {
    const res = await d.fetch(url, {
      method: "POST",
      headers: { "x-cron-secret": secret },
      signal: AbortSignal.timeout(AMFI_TIMEOUT_SECONDS * 1000),
    });
    status = res.status;
    body = await jsonOrNull(res);
  } catch (err) {
    d.log(`AMFI ingest: ${err?.message || err}`);
  }
  d.log(`AMFI ingest: HTTP ${status}`, JSON.stringify(body));
  if (status === 200) return { skipped: false, result: body };
  const detail = typeof body?.detail === "object" ? body.detail : null;
  const reason = detail?.code ? ` ${detail.code}${detail.message ? `: ${detail.message}` : ""}` : "";
  return { skipped: false, error: `HTTP ${status}${reason}` };
}

async function wake(root, d) {
  // Deadline-based, like the workflow: the budget is a wall clock, so the error
  // message's number is the real one.
  const deadline = d.now() + WAKE_BUDGET_SECONDS * 1000;
  let attempt = 0;
  while (d.now() < deadline) {
    attempt += 1;
    const status = await statusOf(d, `${root}/`, { method: "GET" }, WAKE_FETCH_TIMEOUT_SECONDS);
    d.log(`wake attempt ${attempt}: HTTP ${status}`);
    if (status === 200) return true;
    await d.sleep(WAKE_SLEEP_SECONDS);
  }
  return false;
}

async function capture(root, secret, d) {
  const url = `${root}/internal/snapshot`;
  for (let attempt = 1; attempt <= TRIGGER_ATTEMPTS; attempt += 1) {
    let status = 0;
    let body = null;
    try {
      const res = await d.fetch(url, {
        method: "POST",
        headers: { "x-cron-secret": secret },
        signal: AbortSignal.timeout(TRIGGER_TIMEOUT_SECONDS * 1000),
      });
      status = res.status;
      body = await jsonOrNull(res);
    } catch (err) {
      d.log(`trigger attempt ${attempt}: ${err?.message || err}`);
    }
    if (status) d.log(`trigger attempt ${attempt}: HTTP ${status}`);

    if (status === 200) {
      const errors = Number(body?.errors ?? 0);
      const captured = Number(body?.users_captured ?? 0);
      const day = body?.captured_on ?? "";
      d.log(`snapshot ${day}: captured=${captured} errors=${errors}`, JSON.stringify(body));
      if (errors !== 0) {
        throw new Error(`${errors} user(s) failed to capture for ${day}. Those days cannot be backfilled.`);
      }
      return { kind: "capture", day, captured, errors };
    }
    if (status === 401 || status === 403) {
      throw new Error(`Rejected (${status}): CRON_SECRET does not match the backend's.`);
    }
    if (status === 404 || status === 422) {
      throw new Error(`The backend rejected the request (${status}); check BACKEND_URL is the Space root.`);
    }
    if (status === 503) {
      const code = typeof body?.detail === "object" ? body.detail?.code : undefined;
      if (code === "cron_not_configured" || code === "no_database") {
        throw new Error(`The backend is misconfigured (503 ${code}); retrying would not help.`);
      }
      // An unlabelled 503 is the platform's (a waking Space, an edge hiccup).
    }
    if (attempt < TRIGGER_ATTEMPTS) await d.sleep(TRIGGER_BACKOFF_SECONDS[attempt - 1]);
  }
  throw new Error(`Snapshot trigger failed after ${TRIGGER_ATTEMPTS} attempts (${url}).`);
}

/**
 * The cleanup that rides on the 01:00 retry (#96): prune raw payloads > 90 days.
 *
 * It runs only after the snapshot step finished, and only if the invocation has
 * PRUNE_TIMEOUT_SECONDS + PRUNE_MARGIN_SECONDS left; otherwise it logs the skip
 * and the next night catches up (retention is idempotent housekeeping). A
 * failed prune fails the run with a message that names the cleanup, so it can
 * never be read as a snapshot failure.
 */
async function cleanup(root, secret, d, startedAt) {
  const remaining = CRON_WALL_BUDGET_SECONDS - (d.now() - startedAt) / 1000;
  const needed = PRUNE_TIMEOUT_SECONDS + PRUNE_MARGIN_SECONDS;
  if (remaining < needed) {
    d.log(
      `prune skipped: ${Math.floor(remaining)}s left of the ${CRON_WALL_BUDGET_SECONDS}s cron ` +
        `budget, need ${needed}s (${PRUNE_TIMEOUT_SECONDS}s prune + ${PRUNE_MARGIN_SECONDS}s margin)`,
    );
    return { skipped: true, remaining_seconds: Math.floor(remaining) };
  }
  try {
    return { skipped: false, result: await prune(root, secret, d) };
  } catch (err) {
    throw new Error(`Cleanup (prune) failed after the snapshot succeeded: ${err?.message || err}`);
  }
}

async function prune(root, secret, d) {
  const url = `${root}/internal/prune?days=90`;
  let status = 0;
  let body = null;
  try {
    const res = await d.fetch(url, {
      method: "POST",
      headers: { "x-cron-secret": secret },
      signal: AbortSignal.timeout(PRUNE_TIMEOUT_SECONDS * 1000),
    });
    status = res.status;
    body = await jsonOrNull(res);
  } catch (err) {
    d.log(`prune: ${err?.message || err}`);
  }
  d.log(`prune: HTTP ${status}`, JSON.stringify(body));
  if (status !== 200) throw new Error(`Prune failed (${status}).`);
  return body;
}

async function statusOf(d, url, init, timeoutSeconds) {
  try {
    const res = await d.fetch(url, { ...init, signal: AbortSignal.timeout(timeoutSeconds * 1000) });
    return res.status;
  } catch {
    return 0;
  }
}

async function jsonOrNull(res) {
  try {
    return JSON.parse(await res.text());
  } catch {
    return null;
  }
}
