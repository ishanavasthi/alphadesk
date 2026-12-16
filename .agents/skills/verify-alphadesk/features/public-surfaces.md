# Public surfaces

What a visitor reaches without an account: the landing page, the sample dashboard, the legal pages, the Lab's gate and the locked portfolio.

## Sub-features

- `landing` shows the headline and the live-demo link.
- `demo` renders the sample dashboard with its banner.
- `lab-gate` shows the simulation band and refuses a run without a linked account.
- `portfolio-locked` explains that sign-in is off in this build.
- `legal` serves `/privacy` and `/terms`.

## How to get to it (user POV)

- Open `/`, `/demo`, `/lab`, `/portfolio`, `/privacy`, `/terms`.
- Press Run on the Lab (`POST /analyze`).

## Driving it with alphadesk-verify

Preconditions: stack launched, doctor green.

- **Routes.** Run `$V drive public-surfaces`. Each of the six routes answers 200.
- **Pages.** A headless browser captures text, a screenshot and an ARIA snapshot: `/` contains `Verified, then narrated`; `/lab` contains `Lab · simulation`; `/portfolio` contains `Portfolio is locked on this deployment`.
- **Lab gate.** `POST /analyze` with a query answers 409 because the local user has no IND Money link; the request ends before the pipeline and no model is called.

## Gotchas

- `next dev` compiles each route on first visit; the driver allows up to two minutes.
- A linked Lab run needs real IND Money and model credentials; it is out of scope here.
- If the browser reports a missing executable, set `PLAYWRIGHT_BROWSERS_PATH` to the folder holding the Chromium that `npx playwright install chromium` fetched; the driver tries `~/.cache/ms-playwright` on its own.
