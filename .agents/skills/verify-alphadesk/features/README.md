# AlphaDesk verification map

This directory is the maintained source for verifying the user-facing behaviour of AlphaDesk. Read this index, then the matching feature file, then run the driver.

## Baseline preconditions

- `alphadesk-verify launch` is done and `alphadesk-verify doctor` is green.
- The backend serves the invented stub portfolio as user `local`; net worth is 1007655, with a vendor FD row `DEMO-FD-0001` worth 250000.
- The frontend runs with sign-in disabled. `/portfolio` shows its locked state.
- Never drive an instance this run did not start.

## Driving conventions

- Call the API the way the frontend does (`frontend/lib/api.ts`): same routes, same bodies.
- Prefer visible text and ARIA names on pages over CSS selectors.
- A mutation restores what it changed before the feature ends.
- Commands: `$V drive <feature>`; `$V drive all` for the full map.

## Proof and skip reporting

- Every call is saved as JSON with request and response; every check lands in `result.json`.
- A mutation needs a second read that shows the effect, and a read after restore.
- Report an unreachable path with the attempted command and the unmet precondition; never report it verified through another path.

## Feature entry contract

Each feature file starts with an H1 and one paragraph, then exactly four H2 sections: `Sub-features`, `How to get to it (user POV)`, `Driving it with alphadesk-verify`, `Gotchas`.

## Features

- [Portfolio summary](./portfolio-summary.md) covers net worth, holdings and the `/demo` page that mirrors them.
- [Daily snapshot](./daily-snapshot.md) covers capture, history, first-capture-wins and the nightly cron route.
- [Manual fixed deposits](./manual-fds.md) covers terms-based valuation and the additive merge into holdings and summary.
- [Holding exclusions](./holding-exclusions.md) covers leaving a vendor row out of the trend and putting it back.
- [Public surfaces](./public-surfaces.md) covers the landing page, `/demo`, the Lab gate and the locked `/portfolio`.
