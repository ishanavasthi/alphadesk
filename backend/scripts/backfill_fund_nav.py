"""One-time NAV history backfill from mfapi.in into `fund_nav`.

**This is not a runtime dependency.** mfapi.in is an unofficial, free AMFI
wrapper with no SLA; the daily AMFI file (`services.amfi`) is the source of
record and the only thing that runs on a schedule. This script exists to seed
history once, after which `fund_nav` grows by appending the daily file.

Usage (from `backend/`, with `DATABASE_URL` set)::

    # one scheme
    python -m scripts.backfill_fund_nav --scheme 120389

    # every scheme already in fund_reference (run the AMFI ingest first)
    python -m scripts.backfill_fund_nav --all

    # see what it would do, touch nothing
    python -m scripts.backfill_fund_nav --all --dry-run

Rows are written with ``source='mfapi'`` through the same upsert the daily
ingest uses, so re-running is idempotent and a later AMFI row for the same
(scheme, date) simply wins. The reverse never happens: an mfapi write leaves an
existing AMFI row alone, so re-running the backfill cannot replace the source
of record. Non-finite and non-positive NAVs are skipped. Dates from mfapi are
`dd-mm-yyyy`.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import date
from decimal import Decimal

import httpx
from sqlalchemy import select

from db.models import FundReference
from db.session import dispose_engine, get_sessionmaker
from services.amfi import SOURCE_MFAPI, upsert_nav_points, valid_nav

log = logging.getLogger("backfill_fund_nav")

MFAPI_SCHEME_URL = "https://api.mfapi.in/mf/{scheme_code}"


def _parse_mfapi_date(value: str) -> date | None:
    """mfapi dates are `dd-mm-yyyy`."""
    parts = value.strip().split("-")
    if len(parts) != 3:
        return None
    day, month, year = parts
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def _parse_mfapi_points(payload: dict) -> list[tuple[date, Decimal]]:
    points: list[tuple[date, Decimal]] = []
    for entry in payload.get("data") or []:
        nav_date = _parse_mfapi_date(str(entry.get("date", "")))
        nav = valid_nav(entry.get("nav"))
        if nav is None:
            continue
        if nav_date is not None:
            points.append((nav_date, nav))
    return points


async def backfill_scheme(
    client: httpx.AsyncClient,
    session,
    scheme_code: str,
    *,
    dry_run: bool = False,
) -> int:
    """Fetch one scheme's whole NAV series and upsert it. Returns points."""
    response = await client.get(MFAPI_SCHEME_URL.format(scheme_code=scheme_code))
    response.raise_for_status()
    payload = response.json()
    points = [
        (scheme_code, nav_date, nav)
        for nav_date, nav in _parse_mfapi_points(payload)
    ]
    if dry_run or not points:
        return len(points)
    return await upsert_nav_points(session, points, source=SOURCE_MFAPI)


async def _scheme_codes(session, requested: list[str], all_schemes: bool) -> list[str]:
    if all_schemes:
        result = await session.execute(
            select(FundReference.scheme_code).order_by(FundReference.scheme_code)
        )
        return list(result.scalars().all())
    return requested


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scheme", action="append", default=[], metavar="CODE",
                        help="AMFI scheme code to backfill (repeatable)")
    parser.add_argument("--all", action="store_true",
                        help="backfill every scheme already in fund_reference")
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and report, write nothing")
    parser.add_argument("--limit", type=int, default=None,
                        help="stop after N schemes (a cheap sample of --all)")
    parser.add_argument("--delay", type=float, default=0.5,
                        help="seconds between requests (default 0.5)")
    args = parser.parse_args(argv)

    if not args.scheme and not args.all:
        parser.error("give --scheme CODE (repeatable) or --all")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sessionmaker = get_sessionmaker()
    total = 0
    try:
        async with sessionmaker() as session:
            codes = await _scheme_codes(session, args.scheme, args.all)
            if args.limit is not None:
                codes = codes[: args.limit]
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                for index, code in enumerate(codes):
                    try:
                        written = await backfill_scheme(
                            client, session, code, dry_run=args.dry_run
                        )
                        await session.commit()
                        total += written
                        log.info("%s: %d NAV points%s", code, written,
                                 " (dry run)" if args.dry_run else "")
                    except Exception as exc:  # noqa: BLE001 - one bad scheme must not stop the run
                        await session.rollback()
                        log.warning("%s: skipped (%s: %s)", code, type(exc).__name__, exc)
                    if index + 1 < len(codes) and args.delay:
                        await asyncio.sleep(args.delay)
    finally:
        await dispose_engine()
    log.info("done: %d NAV points%s", total, " (dry run)" if args.dry_run else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
