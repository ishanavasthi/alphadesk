# Daily snapshot

AlphaDesk keeps one reading of net worth per IST day, so the history trend can be drawn. The first reading of a day wins; only a person can replace it.

## Sub-features

- `capture-replace` stores today's reading when a person asks for it.
- `history-point` shows the day on the trend with its capture time.
- `first-capture-wins` keeps the stored reading when an ordinary capture repeats.
- `cron-guard` refuses the nightly route without the shared secret and does not overwrite with it.
- `one-row-per-day` keeps a single database row per user and day.

## How to get to it (user POV)

- Press the capture button on the dashboard top bar (`POST /portfolio/capture`, `?replace=1` after the confirm dialog).
- View the net-worth trend (`GET /portfolio/history`).
- The nightly job calls `POST /internal/snapshot` with `x-cron-secret`.

## Driving it with alphadesk-verify

Preconditions: stack launched, doctor green.

- **Replace.** Run `$V drive daily-snapshot`. `POST /portfolio/capture?replace=1` returns `captured` or `recaptured` with 8 holdings.
- **History.** `GET /portfolio/history` has a point for today and a `last_captured_at`.
- **First wins.** `POST /portfolio/capture` returns `already_captured`.
- **Cron.** `POST /internal/snapshot` with no header is 401; with the run's secret it is 200, `errors` 0 and `users_captured` 0 because today exists.
- **Database view.** `snapshot_days` has no duplicate `(user, day)`; the count is saved in evidence.

## Gotchas

- A capture started by opening the summary may still be running; the driver retries while the status is `in_flight`.
- The day is the IST calendar day, with runs before 06:00 IST filed under the previous day; compare dates through `attributed_day`, not the server clock.
- The stub's net worth is fixed, so a replace shows the same total as before.
