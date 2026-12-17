// Run with `node --test` from infra/snapshot-cron/.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  AMFI_MARGIN_SECONDS,
  AMFI_TIMEOUT_SECONDS,
  CAPTURE_CRONS,
  CRON_WALL_BUDGET_SECONDS,
  PRUNE_MARGIN_SECONDS,
  PRUNE_TIMEOUT_SECONDS,
  TRIGGER_ATTEMPTS,
  TRIGGER_BACKOFF_SECONDS,
  TRIGGER_TIMEOUT_SECONDS,
  WAKE_BUDGET_SECONDS,
  WAKE_FETCH_TIMEOUT_SECONDS,
  runScheduled,
} from "../src/run.js";

const ENV = { BACKEND_URL: "https://backend.example/", CRON_SECRET: "s3cret" };
const [PRIMARY, RETRY] = CAPTURE_CRONS;
const PRUNE_URL = "https://backend.example/internal/prune?days=90";
const isPrune = (c) => c.url.includes("/internal/prune");
const AMFI_URL = "https://backend.example/internal/amfi-ingest";
const isAmfi = (c) => c.url.includes("/internal/amfi-ingest");
const amfiOk = { rows: 14000, schemes: 14000, nav_points: 13000, unmapped_categories: {} };

/** A fake world: virtual clock, recorded sleeps, logs and requests, scripted replies. */
function world(script) {
  let now = 0;
  const calls = [];
  const sleeps = [];
  const logs = [];
  return {
    calls,
    sleeps,
    logs,
    deps: {
      now: () => now,
      sleep: async (s) => {
        sleeps.push(s);
        now += s * 1000;
      },
      log: (...args) => logs.push(args.join(" ")),
      fetch: async (url, init = {}) => {
        const call = { url, method: init.method ?? "GET", headers: init.headers ?? {}, signal: init.signal };
        calls.push(call);
        const step = script(call, calls);
        if (step.advance) now += step.advance * 1000;
        if (step.throws) throw new Error(step.throws);
        return new Response(step.body === undefined ? "" : JSON.stringify(step.body), { status: step.status });
      },
    },
  };
}

const isWake = (c) => c.method === "GET";
const ok = { captured_on: "2026-11-21", users_captured: 1, skipped: 4, errors: 0 };

test("primary capture: wakes the backend, then POSTs with the secret", async () => {
  const w = world((c) => (isWake(c) ? { status: 200 } : { status: 200, body: ok }));
  const result = await runScheduled(PRIMARY, ENV, w.deps);

  assert.deepEqual(result, { kind: "capture", day: "2026-11-21", captured: 1, errors: 0 });
  assert.equal(w.calls[0].url, "https://backend.example/");
  assert.equal(w.calls[1].url, "https://backend.example/internal/snapshot");
  assert.equal(w.calls[1].method, "POST");
  assert.equal(w.calls[1].headers["x-cron-secret"], "s3cret");
  assert.ok(w.calls[1].signal, "every request carries a timeout signal");
});

test("the primary cron never prunes", async () => {
  const w = world((c) => (isWake(c) ? { status: 200 } : { status: 200, body: ok }));
  const result = await runScheduled(PRIMARY, ENV, w.deps);
  assert.equal(result.cleanup, undefined);
  assert.ok(!w.calls.some(isPrune), "the 23:45 run leaves retention to the 01:00 run");
  assert.ok(!w.calls.some(isAmfi), "the 23:45 run leaves the AMFI ingest to the 01:00 run");
});

test("the retry cron captures too", async () => {
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    if (isPrune(c)) return { status: 200, body: { deleted: 0, days: 90 } };
    return { status: 200, body: ok };
  });
  assert.equal((await runScheduled(RETRY, ENV, w.deps)).kind, "capture");
});

test("the retry runs the cleanup after a successful capture", async () => {
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    if (isPrune(c)) return { status: 200, body: { deleted: 12, days: 90 } };
    return { status: 200, body: ok };
  });
  const result = await runScheduled(RETRY, ENV, w.deps);

  assert.equal(result.cleanup.skipped, false);
  assert.equal(result.cleanup.result.deleted, 12);
  assert.deepEqual(
    w.calls.map((c) => c.url),
    ["https://backend.example/", "https://backend.example/internal/snapshot", AMFI_URL, PRUNE_URL],
    "snapshot first, then the AMFI ingest, then the prune",
  );
  for (const call of w.calls.slice(2)) {
    assert.equal(call.method, "POST");
    assert.equal(call.headers["x-cron-secret"], "s3cret");
    assert.ok(call.signal, "every request carries a timeout signal");
  }
});

test("the retry ingests AMFI and reports it", async () => {
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    if (isPrune(c)) return { status: 200, body: { deleted: 0, days: 90 } };
    if (isAmfi(c)) return { status: 200, body: amfiOk };
    return { status: 200, body: ok };
  });
  const result = await runScheduled(RETRY, ENV, w.deps);
  assert.deepEqual(result.amfi, { skipped: false, result: amfiOk });
  assert.equal(w.calls.filter(isAmfi).length, 1);
});

test("a rejected AMFI file fails the run with an AMFI message, after the prune", async () => {
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    if (isPrune(c)) return { status: 200, body: { deleted: 0, days: 90 } };
    if (isAmfi(c)) {
      return {
        status: 502,
        body: { detail: { code: "amfi_file_rejected", message: "the body is an HTML page" } },
      };
    }
    return { status: 200, body: ok };
  });
  await assert.rejects(
    runScheduled(RETRY, ENV, w.deps),
    /AMFI fund ingest failed \(the snapshot succeeded\): HTTP 502 amfi_file_rejected: the body is an HTML page/,
  );
  assert.ok(w.calls.some(isPrune), "housekeeping still ran");
});

test("a failed capture still ingests AMFI, then reports the snapshot failure", async () => {
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    if (isAmfi(c)) return { status: 200, body: amfiOk };
    return { status: 401 };
  });
  await assert.rejects(runScheduled(RETRY, ENV, w.deps), /Rejected \(401\)/);
  assert.ok(w.calls.some(isAmfi), "a lost snapshot must not also lose the NAV day");
  assert.ok(!w.calls.some(isPrune), "the cleanup never runs after a failed capture");
});

test("the AMFI ingest is skipped and logged when the budget is short", async () => {
  const w = world((c) => {
    if (isWake(c)) return { status: 200, advance: 800 };
    return { status: 200, body: ok };
  });
  const result = await runScheduled(RETRY, ENV, w.deps);
  assert.equal(result.amfi.skipped, true);
  assert.ok(!w.calls.some(isAmfi));
  assert.ok(w.logs.some((line) => /AMFI ingest skipped/.test(line)));
});

test("a slow AMFI ingest leaves the prune to skip rather than cross the limit", async () => {
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    if (isAmfi(c)) return { status: 200, body: amfiOk, advance: 800 };
    return { status: 200, body: ok };
  });
  const result = await runScheduled(RETRY, ENV, w.deps);
  assert.equal(result.cleanup.skipped, true);
  assert.ok(!w.calls.some(isPrune));
});

test("the cleanup also runs after a no-op capture", async () => {
  const noop = { ...ok, users_captured: 0, skipped: 5 };
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    if (isPrune(c)) return { status: 200, body: { deleted: 0, days: 90 } };
    return { status: 200, body: noop };
  });
  const result = await runScheduled(RETRY, ENV, w.deps);

  assert.equal(result.captured, 0);
  assert.equal(result.cleanup.skipped, false);
  assert.ok(w.calls.some(isPrune), "a no-op capture still cleans up");
});

test("the cleanup is skipped and logged when the 15-minute budget is short", async () => {
  // 800 s of the 900 s invocation are gone by the time the capture finishes;
  // the prune (120 s + margin) no longer fits.
  const w = world((c) => {
    if (isWake(c)) return { status: 200, advance: 800 };
    return { status: 200, body: ok };
  });
  const result = await runScheduled(RETRY, ENV, w.deps);

  assert.equal(result.cleanup.skipped, true);
  assert.ok(!w.calls.some(isPrune), "no prune is attempted");
  assert.ok(w.logs.some((line) => /prune skipped/.test(line)), "the skip is logged");
});

test("a failed cleanup fails the run with a cleanup-specific message", async () => {
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    if (isPrune(c)) return { status: 500 };
    return { status: 200, body: ok };
  });
  await assert.rejects(
    runScheduled(RETRY, ENV, w.deps),
    /Cleanup \(prune\) failed after the snapshot succeeded: Prune failed \(500\)/,
  );
});

test("a failed capture is reported as a snapshot failure, not a cleanup one", async () => {
  const w = world((c) => (isWake(c) ? { status: 200 } : { status: 401 }));
  await assert.rejects(runScheduled(RETRY, ENV, w.deps), /Rejected \(401\)/);
  assert.ok(!w.calls.some(isPrune), "the cleanup never runs after a failed capture");
});

test("a sleeping Space is polled until it answers 200", async () => {
  let wakes = 0;
  const w = world((c) => {
    if (isWake(c)) return { status: ++wakes < 3 ? 503 : 200 };
    if (isPrune(c)) return { status: 200, body: { deleted: 0 } };
    return { status: 200, body: ok };
  });
  await runScheduled(PRIMARY, ENV, w.deps);
  assert.equal(wakes, 3);
});

test("a Space that never wakes fails loudly within the wake budget", async () => {
  const w = world((c) => ({ status: 503, advance: 1 }));
  await assert.rejects(runScheduled(PRIMARY, ENV, w.deps), /never answered 200/);
  assert.ok(w.calls.every(isWake), "no capture is attempted against a dead backend");
  const elapsed = w.sleeps.reduce((a, b) => a + b, 0) + w.calls.length;
  assert.ok(elapsed <= WAKE_BUDGET_SECONDS + 10 + 1, `stayed inside the budget (${elapsed}s)`);
});

test("an unlabelled 503 is transient: retried with backoff, then succeeds", async () => {
  let triggers = 0;
  const w = world((c) => {
    if (isWake(c)) return { status: 200 };
    return ++triggers === 1 ? { status: 503, body: { detail: "edge" } } : { status: 200, body: ok };
  });
  await runScheduled(PRIMARY, ENV, w.deps);
  assert.equal(triggers, 2);
  assert.deepEqual(w.sleeps, [TRIGGER_BACKOFF_SECONDS[0]]);
});

for (const status of [401, 403, 404, 422]) {
  test(`HTTP ${status} is not retried — a retry would be just as wrong`, async () => {
    let triggers = 0;
    const w = world((c) => (isWake(c) ? { status: 200 } : (triggers++, { status })));
    await assert.rejects(runScheduled(PRIMARY, ENV, w.deps), new RegExp(String(status)));
    assert.equal(triggers, 1);
  });
}

for (const code of ["cron_not_configured", "no_database"]) {
  test(`our own 503 (${code}) is a misconfiguration, not retried`, async () => {
    let triggers = 0;
    const w = world((c) =>
      isWake(c) ? { status: 200 } : (triggers++, { status: 503, body: { detail: { code } } }),
    );
    await assert.rejects(runScheduled(PRIMARY, ENV, w.deps), new RegExp(code));
    assert.equal(triggers, 1);
  });
}

test("a 200 that reports per-user errors still fails the run", async () => {
  const w = world((c) => (isWake(c) ? { status: 200 } : { status: 200, body: { ...ok, errors: 2 } }));
  await assert.rejects(runScheduled(PRIMARY, ENV, w.deps), /2 user\(s\) failed/);
});

test("network errors are retried, then the run fails after the last attempt", async () => {
  let triggers = 0;
  const w = world((c) => (isWake(c) ? { status: 200 } : (triggers++, { throws: "connection reset" })));
  await assert.rejects(runScheduled(PRIMARY, ENV, w.deps), /failed after 3 attempts/);
  assert.equal(triggers, TRIGGER_ATTEMPTS);
  assert.deepEqual(w.sleeps, TRIGGER_BACKOFF_SECONDS);
});

test("an unknown cron does nothing and says so", async () => {
  const w = world(() => ({ status: 200 }));
  await assert.rejects(runScheduled("0 0 * * *", ENV, w.deps), /Unknown cron/);
  assert.equal(w.calls.length, 0);
});

test("missing configuration fails before any request", async () => {
  for (const env of [{ CRON_SECRET: "x" }, { BACKEND_URL: "https://b/" }]) {
    const w = world(() => ({ status: 200 }));
    await assert.rejects(runScheduled(PRIMARY, env, w.deps), /Not configured/);
    assert.equal(w.calls.length, 0);
  }
});

test("worst case fits Cloudflare's 15-minute cron wall-time limit", () => {
  const worstCapture =
    WAKE_BUDGET_SECONDS +
    WAKE_FETCH_TIMEOUT_SECONDS + // one wake request may overrun the deadline
    TRIGGER_ATTEMPTS * TRIGGER_TIMEOUT_SECONDS +
    TRIGGER_BACKOFF_SECONDS.reduce((a, b) => a + b, 0);
  assert.ok(
    worstCapture < CRON_WALL_BUDGET_SECONDS - 30,
    `worst case ${worstCapture}s leaves under 30 s of headroom`,
  );
  // A worst-case capture leaves too little for the prune, so the budget check
  // is what keeps retry + cleanup inside the limit: it must skip there.
  assert.ok(worstCapture + PRUNE_TIMEOUT_SECONDS + PRUNE_MARGIN_SECONDS > CRON_WALL_BUDGET_SECONDS);
  // Likewise for the AMFI ingest; each step's own check bounds the total.
  assert.ok(worstCapture + AMFI_TIMEOUT_SECONDS + AMFI_MARGIN_SECONDS > CRON_WALL_BUDGET_SECONDS);
  assert.ok(AMFI_TIMEOUT_SECONDS + AMFI_MARGIN_SECONDS < CRON_WALL_BUDGET_SECONDS);
});

test("wrangler.jsonc schedules exactly the crons the code handles", async () => {
  const { readFile } = await import("node:fs/promises");
  const raw = await readFile(new URL("../wrangler.jsonc", import.meta.url), "utf8");
  // Strip // comments that are not inside a string.
  const json = raw.replace(/("(?:[^"\\]|\\.)*")|\/\/[^\n]*/g, (m, str) => str ?? "");
  const crons = JSON.parse(json).triggers.crons;
  assert.deepEqual([...crons].sort(), [...CAPTURE_CRONS].sort());
  for (const c of crons) {
    assert.doesNotMatch(c.split(" ")[4], /^0$/, "Cloudflare rejects weekday 0 (1 = Sunday)");
  }
});
