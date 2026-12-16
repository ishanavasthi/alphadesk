---
name: verify-alphadesk
description: Prove an AlphaDesk change by running the real FastAPI backend (stub portfolio source, throwaway Postgres) and the Next.js frontend, driving a mapped user feature over HTTP and a headless browser, and saving evidence. Use after changing backend routes, services, snapshots, manual FDs, exclusions, or public pages.
---

# Verify AlphaDesk

One driver, `scripts/alphadesk-verify`, runs a disposable stack on free ports and a throwaway Postgres container it names after the run. It never reads `backend/.env`, never calls IND Money or an LLM, and never touches another container or process. Run every command from the repo root.

```bash
V=.agents/skills/verify-alphadesk/scripts/alphadesk-verify
```

## Launch

```bash
$V launch [--run-id mine]
```

It starts `postgres:16` (own container, free port), runs `alembic upgrade head`, seeds the `local` user, starts uvicorn and `next dev` on free ports, and returns when `/portfolio/summary` answers 200 and `/demo` renders. The backend runs with `ALPHADESK_SINGLE_TENANT=1` (the caller is `local`), `ALPHADESK_PORTFOLIO_SOURCE=stub` (invented holdings, no network), `ALPHADESK_TESTING=1` (skips `load_dotenv`, so real keys in `backend/.env` stay out) and a random `CRON_SECRET`. The frontend is built with `NEXT_PUBLIC_AUTH_ENABLED=false`.

Needs: Docker, a Python with the backend deps (the driver tries `$ALPHADESK_VERIFY_PYTHON`, `./.venv`, the main checkout's `.venv`), and `npm ci` done in `frontend/`. State and evidence live in `/tmp/alphadesk-verify/<run-id>/` (override with `ALPHADESK_VERIFY_DIR`). Later commands act on the latest run; set `ALPHADESK_VERIFY_RUN=<id>` to pick another.

## Doctor

```bash
$V doctor
```

Read-only. Confirms both ports belong to this run's processes, the portfolio source is `stub`, the schema is migrated, `/demo` renders, and the checkout is still the commit the stack was launched from. Run it first whenever a drive fails oddly; relaunch if it reports a stale commit.

## Drive

```bash
$V drive <feature>     # portfolio-summary | daily-snapshot | manual-fds | holding-exclusions | public-surfaces | all
```

Each feature's recipe and expected end state is in `features/`; read the matching file, then run the driver. The driver exits non-zero if any check fails. Pick the features your change can affect; run `all` before handing work back.

The dashboard at `/portfolio` needs a Clerk session, so it cannot be opened in this stack. Its backend is driven over HTTP, and `/demo` renders the same fixture the stub serves, so a figure on `/demo` is compared with the API's figure.

## Evidence

```bash
$V evidence            # lists every artifact
```

Under `/tmp/alphadesk-verify/<run-id>/evidence/<feature>/`: one JSON per HTTP call (request, status, body), `result.json` with every check, plus a screenshot and ARIA snapshot per browser page. Proof standards: exercise the route a user's client calls, not a service function; check the resulting state with a second read (history, list, database row); a mutation test restores what it changed.

## Cleanup

```bash
$V cleanup
```

Stops the processes it started (by process group) and the Postgres container it named. Evidence stays. Run it after a failed launch or drive too. Never kill by process name or stop containers you did not start; `alphadesk-pg` and `alphadesk-pg-baseline` belong to other work.

## Not covered

Real IND Money linking, Clerk sign-in, the signed-in dashboard UI and the Lab pipeline (it needs a linked account and a model) are not reachable here. Checks for them belong in the vitest suite or a staging run with real credentials.
