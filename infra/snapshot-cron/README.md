# snapshot-cron — on-time nightly snapshot trigger

A cron-only Cloudflare Worker that calls the backend's `POST /internal/snapshot`
at **23:45 IST** (retry **01:00 IST**) and, on the 01:00 run only, `POST
/internal/amfi-ingest` (#43) and then `POST /internal/prune?days=90` after the
snapshot. It is the **primary** trigger.
`.github/workflows/snapshot.yml` is the backup.

**Why not just GitHub Actions (#94):** GitHub's `schedule` event is best-effort.
By Nov 2026 the 23:45 run was starting a median 5 h 24 m late. Past 06:00 IST
the backend files a capture under the next day, so a late night lost its
snapshot and mislabelled the next. Cloudflare cron triggers fire on the minute.
The backup workflow now skips any scheduled capture that starts after 06:00 IST.

| File | What |
|---|---|
| `src/run.js` | All logic: wake the Space, trigger, retry only what a retry can fix, AMFI ingest and prune after the 01:00 capture, fail loudly. Side effects are injected. |
| `src/index.js` | The `scheduled()` entrypoint. No `fetch` handler, no public URL. |
| `test/run.test.js` | `node --test` on a virtual clock, including the 15-minute wall-time budget. |
| `wrangler.jsonc` | Cron expressions (UTC), `BACKEND_URL`, observability. |

## Operate

```bash
cd infra/snapshot-cron
npm ci
npm test
npx wrangler deploy                    # needs CLOUDFLARE_API_TOKEN (Edit Cloudflare Workers)
npx wrangler secret put CRON_SECRET    # must equal the Space's CRON_SECRET
```

- **Logs:** Cloudflare dashboard → Workers & Pages → `alphadesk-snapshot-cron`
  → Logs. A broken night shows up as a failed invocation, because the error is
  thrown, not swallowed.
- **Two crons (#96):** `15 18 * * *` captures and never prunes; `30 19 * * *`
  retries the capture, then prunes raw payloads older than 90 days. The cleanup
  runs only if at least 150 s of the 15-minute invocation remain (120 s prune
  timeout + 30 s margin); otherwise it logs the skip and the next night catches
  up. A failed cleanup fails the run with a message naming the cleanup, so it
  cannot be read as a failed snapshot.
- **AMFI fund ingest (#43):** the 01:00 run also calls `POST
  /internal/amfi-ingest`, after AMFI publishes `NAVAll.txt` (~23:00 IST), in the
  same invocation rather than a third cron. It runs after the snapshot step even
  if the snapshot failed (a skipped night is a missing NAV day), and before the
  prune. It needs 210 s of budget left (180 s timeout + 30 s margin) or it logs
  a skip. The backend answers 502 (`amfi_fetch_failed` / `amfi_file_rejected`)
  and writes nothing for an error page, a cut-off or headerless file, or too few
  schemes; the run then fails with a message naming the AMFI ingest. The GitHub
  workflow's `amfi` job is its backup on the same 01:00 schedule.
- **Changing a time:** edit `triggers.crons` **and** `CAPTURE_CRONS`
  in `src/run.js`. Any cron missing from the code is refused as unknown. Keep the
  GitHub workflow's crons in step.
- **Free plan:** this uses 2 of the account's 5 cron triggers. Each invocation
  gets a 15-minute wall-time cap; the worst case here is 815 s, pinned by a test.
- **Rotating `CRON_SECRET`:** set it in three places, the Space, the GitHub
  secret and this Worker.
