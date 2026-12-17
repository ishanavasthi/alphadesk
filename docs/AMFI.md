# AMFI mutual-fund reference data (B4, issue #43)

Our own MF reference database, so sub-category / AMC / plan / ISIN / dated NAV
stop depending on a vendor that does not publish them. Cross-user market data:
no `user_id`, and deliberately outside `DELETE /account`'s cascade.

## Tables (migration `0012_fund_reference_and_nav`)

| Table | Key | What it holds |
| --- | --- | --- |
| `fund_reference` | `scheme_code` (PK) | ISINs, name, AMC, raw AMFI category + normalized SEBI bucket, plan, option, `updated_at` |
| `fund_nav` | `id`, `UNIQUE (scheme_code, nav_date)` | dated NAV per scheme, `source` = `amfi` (daily file) or `mfapi` (one-time backfill) |

`fund_nav` has **no FK to `fund_reference`** on purpose: it is append-only
history that cannot be re-acquired, and a cascade from a rebuildable reference
table would be able to erase it. Join the two on `scheme_code`.

## Daily ingest

`POST /internal/amfi-ingest` with `x-cron-secret: $CRON_SECRET` (same gate as
`/internal/snapshot`; 503 `cron_not_configured` when the secret is unset, 503
`no_database` when there is no DB, 401 otherwise). It downloads
`https://portal.amfiindia.com/spages/NAVAll.txt` itself and returns counts
including `unmapped_categories`.

**Scheduled** on the Cloudflare Worker's 01:00 IST run (`infra/snapshot-cron`,
after the snapshot retry and before the prune, in the same invocation rather
than a third cron), with the `amfi` job in `.github/workflows/snapshot.yml` as
the backup on the same schedule. AMFI publishes NAVs around 23:00 IST, so 01:00
sees the day's file. Re-running is harmless: both writes are upserts.

**A bad file is a failure, not a day.** Nothing is written and the route
answers **502** when the download fails or is non-2xx (`amfi_fetch_failed`), or
the body is an HTML page, has no `Scheme Code;...` header, ends on a cut-off row
(short field count, a NAV with no date, or a date that does not parse with a
four-digit year; a trailing `;` after a complete row is **not** a cut), or lists fewer than `services.amfi.MIN_SCHEMES` (1000)
schemes (`amfi_file_rejected`). The Worker run then fails naming the AMFI
ingest. A header-less six-column body is parsed in tests but refused by the
route.

**NAV values** that are NaN, infinite, zero or negative are skipped (the
reference row is still kept); AMFI writes `0` for some dead schemes.

## One-time history backfill (mfapi.in)

mfapi.in is an unofficial, free, no-SLA wrapper. It is **not** a runtime
dependency; it seeds history once and then the daily AMFI file appends to it.

```bash
cd backend
export DATABASE_URL=postgresql+asyncpg://...
python -m scripts.backfill_fund_nav --scheme 120389   # one scheme
python -m scripts.backfill_fund_nav --all              # every scheme already in fund_reference
python -m scripts.backfill_fund_nav --all --dry-run    # fetch and report, write nothing
```

Run the AMFI ingest once first if you want `--all` to have schemes to iterate.
The backfill never overwrites an AMFI-sourced row: an `mfapi` write only updates
a row whose `source` is `mfapi`, so re-running it is safe after the daily
ingest has started.

## Category normalization

AMFI writes one SEBI category several ways (`Contra Fund` / `Contra Fund`,
`Sectoral/ Thematic` / `Sectoral Fund` / `Thematic Fund`, `ELSS` / `ELSS- Tax
Saver Fund`). `services.amfi.CATEGORY_MAP` maps every observed raw header to one
canonical bucket. An unknown header is **loud**: ERROR log, counted in
`unmapped_categories`, and `category_normalized` stays NULL for its rows. Never
guess a bucket; add a map entry.

## Row-date authority

Each row's own `Date` is stored. Dead schemes stay in the file for years
(scheme 128954 carried `05-May-2020`), so the file date or "today" is never
substituted. `fund_nav.nav_date` therefore has gaps and old dates by design.

## Join strategy: holdings row -> scheme

Implemented? Not yet in the UI. Documented contract for whoever wires it:

1. **Exact first.** ISIN on the holdings row -> `fund_reference.isin_growth` /
   `isin_reinvestment`, or AMFI scheme code -> `scheme_code`. #35 established
   that a holdings row carries its own fund identifier (`investment_code`
   echoes as `fund_id`); whatever identifier it has is matched exactly before
   anything fuzzy. Confidence 1.0, the only certain match.
2. **Then a scored name match.** Parse plan and option out of both names (a
   Direct-Growth row must not match a Regular-IDCW scheme), require the AMC to
   agree, compare the remaining tokens. The result is a confidence, not a
   verdict.
3. **Uncertain -> no badge, no group.** Below the bar the row renders without a
   plan badge and is left out of the AMC/category group-by. An unmatched row is
   honest; a mis-join attaches the wrong category, AMC and NAV to a real
   holding.

## Privacy and terms

Market data, not user data. The only external call is a plain GET of AMFI's
public file; no request ever carries a user's positions. AMFI's terms should be
checked before redistributing the data beyond in-app display. MF only.
