# Holding exclusions

A user can leave any vendor row out of their figures, for example a misreported FD that they re-entered by hand. Snapshots are never rewritten; the trend is re-priced on read.

## Sub-features

- `exclude` records a holding by source and id.
- `trend-reprice` lowers the history line by that holding's captured value.
- `exclude-idempotent` answers 200 when excluding twice.
- `exclude-manual-refused` refuses a manual deposit (delete it instead).
- `restore` removes the exclusion and restores the line.

## How to get to it (user POV)

- Exclude a row from the Holdings table (dimmed, badged); restore it from the Excluded from totals list (`/portfolio/exclusions`).

## Driving it with alphadesk-verify

Preconditions: stack launched, doctor green.

- **Exclude.** Run `$V drive holding-exclusions`. After a capture, `POST /portfolio/exclusions` for source `stub`, id `DEMO-FD-0001`, type `FD` returns 201.
- **Re-price.** `GET /portfolio/history`: the last point falls by exactly the holding's value, 250000.
- **Idempotent and guarded.** The same POST again is 200; source `manual` is 422.
- **Restore.** `DELETE /portfolio/exclusions/<id>` is 204 and the last history point returns to its first value.

## Gotchas

- The history must contain today's capture with holdings stored, which is why the driver replaces today's capture first.
- Leftover exclusions from an earlier run are cleared at the start; the stack's database is disposable anyway.
- The dashboard figure is computed in `frontend/components/portfolio/exclusions.ts`, a second implementation of the same rule; this stack cannot open it.
