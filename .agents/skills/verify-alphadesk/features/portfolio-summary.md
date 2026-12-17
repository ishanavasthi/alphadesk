# Portfolio summary

A signed-in user sees their net worth, invested amount, return and holdings by asset type. The sample dashboard at `/demo` renders the same invented portfolio the stub source serves.

## Sub-features

- `summary-totals` returns net worth, current value, P&L and link health.
- `holdings-by-type` lists holdings for one asset type.
- `holdings-bad-type` refuses an unknown asset type.
- `demo-mirror` shows the same net worth on `/demo`.

## How to get to it (user POV)

- Open the portfolio dashboard (`/portfolio`), which calls `GET /portfolio/summary` and `GET /portfolio/holdings`.
- Open `/demo` without an account.

## Driving it with alphadesk-verify

Preconditions: stack launched, doctor green.

- **Totals.** Run `$V drive portfolio-summary`. `GET /portfolio/summary` returns 200 with `source` `stub`, `link_health` `linked` and `net_worth` 1007655.
- **Holdings.** `GET /portfolio/holdings?asset_type=IND_STOCK` lists `DEMO-INDSTK-0001`.
- **Bad type.** `GET /portfolio/holdings?asset_type=STOCK` answers 400, not an empty list.
- **Demo mirror.** A headless browser opens `/demo`; the page text contains `₹10,07,655` and `Sample data`, with a screenshot and ARIA snapshot saved.

## Gotchas

- Asset types are the API's names (`IND_STOCK`, `FD`, `MF`), not `STOCK`.
- The first request on a fresh database can log a `portfolio cache write failed` foreign-key error until the `local` user row exists; launch seeds it.
- Opening the summary also starts a background capture of today; drive `daily-snapshot` after a short wait or let it poll.
