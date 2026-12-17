# Manual fixed deposits

Because the vendor's FD figures can be wrong, a user enters fixed deposits by their terms. The app computes the value on every read and merges it beside vendor rows without changing vendor totals.

## Sub-features

- `fd-create` saves terms and returns a computed value.
- `fd-valuation` keeps the value between principal and maturity value.
- `fd-merge` shows the deposit among FD holdings and in the summary's `manual` block.
- `fd-validate` refuses a deposit that starts on or after its maturity date.
- `fd-delete` removes it and restores the totals.

## How to get to it (user POV)

- The Manual fixed deposits card on the dashboard (`/portfolio/fds`).
- The FD rows of the Holdings table.

## Driving it with alphadesk-verify

Preconditions: stack launched, doctor green.

- **Create.** Run `$V drive manual-fds`. `POST /portfolio/fds` with label, principal 100000, rate 7, start 180 days ago and maturity in 365 days returns 201 and a value above 100000 and below `maturity_value`.
- **Merge.** `GET /portfolio/holdings?asset_type=FD` lists the `manual` row beside the stub row `DEMO-FD-0001`. `GET /portfolio/summary?fresh=1` shows `manual.fd_count` 1 and an unchanged vendor `net_worth`.
- **Validate.** A body whose `start_date` equals `maturity_date` answers 422.
- **Delete.** `DELETE /portfolio/fds/<id>` answers 204; the list and the manual block return to empty.

## Gotchas

- Use `?fresh=1` on the summary, otherwise a cached reading hides the new deposit.
- Terms are validated strictly: unknown fields are a 422, not ignored.
- With no database configured, writes answer 503; this stack always has one.
