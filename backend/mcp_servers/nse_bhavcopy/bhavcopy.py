"""Fetch, parse and query NSE's official end-of-day bhavcopy.

NSE publishes one CSV per trading day at
``https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_DDMMYYYY.csv``:
every listed symbol with OHLC, close, volume, turnover, trades and delivery
data. It is free, needs no key, and is the ground truth for "what did the
market do that day" -- which is exactly what the Lab needs to stop treating a
simulation's candidates as if they were prices.

Design rules this module keeps:

- **One download per trading day per process.** The file is ~400 KB and every
  query (quote, search, movers) reads from the same parsed rows.
- **A date is resolved, never assumed.** Weekends and exchange holidays have no
  file (NSE answers 404), so asking for "today" walks back to the last trading
  day and says which day it settled on.
- **Every row's own ``DATE1`` is authoritative**, like AMFI's per-row date: the
  file name is a request, the row is the record. A file whose trade date is not
  the day it was requested for (NSE re-serving the previous session at a
  weekend, holiday or not-yet-published URL) is skipped with a warning, never
  cached under the requested date.
- **End of day only.** This server never pretends to be a live quote feed.

The network call is injectable (``fetch``) so tests run offline against the
recorded fixture in ``tests/fixtures/nse_bhavcopy_sample.csv``.
"""

from __future__ import annotations

import csv
import io
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

BHAVCOPY_URL = (
    "https://nsearchives.nseindia.com/products/content/"
    "sec_bhavdata_full_{ddmmyyyy}.csv"
)

# NSE's archive serves the file to a browser UA; some edges answer 403 to the
# default httpx/python UA. Identify as a normal browser, not as a scraper.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# How many calendar days back to look for the last published file. Covers a
# long weekend plus exchange holidays (the longest NSE closure is ~4 days).
MAX_LOOKBACK_DAYS = 10

# A 404 for a recent day may only mean "not published yet" (NSE posts the file
# in the evening), so a miss within this many days of today is remembered for
# MISS_TTL_SECONDS only. Older misses are weekends/holidays and stay cached.
RECENT_MISS_DAYS = 3
MISS_TTL_SECONDS = 15 * 60

Fetch = Callable[[date], Awaitable["str | None"]]


class BhavcopyUnavailable(RuntimeError):
    """No bhavcopy could be fetched for the requested window."""


class SymbolNotFound(LookupError):
    """The symbol is not in that day's file."""


@dataclass(frozen=True)
class BhavRow:
    """One symbol/series line from the bhavcopy, numbers already parsed."""

    symbol: str
    series: str
    traded_on: date
    prev_close: float | None
    open: float | None
    high: float | None
    low: float | None
    last: float | None
    close: float | None
    avg: float | None
    volume: int | None
    turnover_lacs: float | None
    trades: int | None
    delivery_qty: int | None
    delivery_pct: float | None

    @property
    def change_pct(self) -> float | None:
        """Close vs previous close, in percent. None when either is missing."""
        if self.close is None or not self.prev_close:
            return None
        return round((self.close - self.prev_close) / self.prev_close * 100, 2)

    def as_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "series": self.series,
            "date": self.traded_on.isoformat(),
            "prev_close": self.prev_close,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "last": self.last,
            "close": self.close,
            "avg": self.avg,
            "change_pct": self.change_pct,
            "volume": self.volume,
            "turnover_lacs": self.turnover_lacs,
            "trades": self.trades,
            "delivery_qty": self.delivery_qty,
            "delivery_pct": self.delivery_pct,
        }


def _number(raw: str) -> float | None:
    raw = raw.strip()
    if not raw or raw == "-":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _integer(raw: str) -> int | None:
    value = _number(raw)
    return None if value is None else int(value)


def _row_date(raw: str) -> date:
    return datetime.strptime(raw.strip(), "%d-%b-%Y").date()


def parse_bhavcopy(text: str, series: str | None = None) -> list[BhavRow]:
    """Parse one bhavcopy CSV.

    ``series=None`` keeps every series; a name (``"EQ"``) filters to it,
    case-insensitively. Header cells arrive padded (``" SYMBOL"``), so they are
    stripped before being indexed by name -- never by position.
    """
    reader = csv.reader(io.StringIO(text))
    try:
        header = [cell.strip().upper() for cell in next(reader)]
    except StopIteration:
        return []
    if "SYMBOL" not in header or "SERIES" not in header:
        # An HTML error page served with a 200 is not a bhavcopy.
        raise BhavcopyUnavailable("response is not a bhavcopy CSV (no SYMBOL/SERIES header)")
    index = {name: position for position, name in enumerate(header)}

    def cell(row: list[str], name: str) -> str:
        position = index.get(name)
        if position is None or position >= len(row):
            return ""
        return row[position]

    wanted = series.strip().upper() if series else None
    rows: list[BhavRow] = []
    skipped = 0
    for line_no, raw_row in enumerate(reader, start=2):
        if not raw_row or not any(part.strip() for part in raw_row):
            continue
        symbol = cell(raw_row, "SYMBOL").strip()
        row_series = cell(raw_row, "SERIES").strip().upper()
        if not symbol or not row_series:
            continue
        if wanted is not None and row_series != wanted:
            continue
        try:
            row = BhavRow(
                symbol=symbol,
                series=row_series,
                traded_on=_row_date(cell(raw_row, "DATE1")),
                prev_close=_number(cell(raw_row, "PREV_CLOSE")),
                open=_number(cell(raw_row, "OPEN_PRICE")),
                high=_number(cell(raw_row, "HIGH_PRICE")),
                low=_number(cell(raw_row, "LOW_PRICE")),
                last=_number(cell(raw_row, "LAST_PRICE")),
                close=_number(cell(raw_row, "CLOSE_PRICE")),
                avg=_number(cell(raw_row, "AVG_PRICE")),
                volume=_integer(cell(raw_row, "TTL_TRD_QNTY")),
                turnover_lacs=_number(cell(raw_row, "TURNOVER_LACS")),
                trades=_integer(cell(raw_row, "NO_OF_TRADES")),
                delivery_qty=_integer(cell(raw_row, "DELIV_QTY")),
                delivery_pct=_number(cell(raw_row, "DELIV_PER")),
            )
        except (ValueError, OverflowError) as exc:
            # One malformed line (bad DATE1, say) must not sink the whole file.
            skipped += 1
            logger.warning("bhavcopy: skipping line %d (%s): %s", line_no, symbol, exc)
            continue
        rows.append(row)
    if skipped:
        logger.warning("bhavcopy: skipped %d malformed row(s), kept %d", skipped, len(rows))
    return rows


async def fetch_bhavcopy(day: date, *, timeout: float = 20.0) -> str | None:
    """Download one day's file. Returns None when NSE has no file (404).

    Any other non-200 is an error: a 403 or a 5xx must not silently read as
    "market holiday".
    """
    url = BHAVCOPY_URL.format(ddmmyyyy=day.strftime("%d%m%Y"))
    async with httpx.AsyncClient(
        timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    ) as client:
        response = await client.get(url)
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise BhavcopyUnavailable(f"NSE answered {response.status_code} for {url}")
    return response.text


def ist_today() -> date:
    return datetime.now(IST).date()


class BhavcopyService:
    """Query facade over one process's cached bhavcopy downloads.

    ``fetch`` is injectable for tests; ``today`` is injectable so date
    resolution (weekend/holiday fallback) is testable without waiting for a
    Monday.
    """

    def __init__(
        self,
        *,
        fetch: Fetch | None = None,
        today: Callable[[], date] = ist_today,
        max_lookback: int = MAX_LOOKBACK_DAYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch or fetch_bhavcopy
        self._today = today
        self._max_lookback = max_lookback
        self._cache: dict[date, list[BhavRow]] = {}
        self._clock = clock
        # day -> monotonic time the miss was seen
        self._missing: dict[date, float] = {}

    def _known_missing(self, day: date) -> bool:
        seen = self._missing.get(day)
        if seen is None:
            return False
        if (self._today() - day).days > RECENT_MISS_DAYS:
            return True
        if self._clock() - seen < MISS_TTL_SECONDS:
            return True
        del self._missing[day]
        return False

    def _mark_missing(self, day: date) -> None:
        self._missing[day] = self._clock()

    async def _day_rows(self, requested: date | None = None) -> tuple[date, list[BhavRow]]:
        """Resolve ``requested`` (default: latest) to a day that has a file."""
        target = requested or self._today()
        if target > self._today():
            raise BhavcopyUnavailable(
                f"{target.isoformat()} is in the future; the bhavcopy is end-of-day only"
            )
        for offset in range(self._max_lookback + 1):
            candidate = target - timedelta(days=offset)
            if candidate in self._cache:
                return candidate, self._cache[candidate]
            if self._known_missing(candidate):
                continue
            text = await self._fetch(candidate)
            if text is None:
                self._mark_missing(candidate)
                continue
            rows = parse_bhavcopy(text)
            if not rows:
                self._mark_missing(candidate)
                continue
            # The rows' own DATE1 is authoritative: NSE has answered a
            # non-trading day's URL (and a not-yet-published today) with the
            # previous session's file, so the date we asked for is only a
            # request. A file whose trade date is not the requested day is
            # never stored under that day -- it would make yesterday's prices
            # read as today's. Skip it and keep walking back; the walk reaches
            # the file's real day on its own and stores it there.
            file_date = max(row.traded_on for row in rows)
            if file_date != candidate:
                logger.warning(
                    "bhavcopy: NSE served the %s session's file at the %s URL; "
                    "skipping it for %s (not stored under the requested date)",
                    file_date.isoformat(),
                    candidate.isoformat(),
                    candidate.isoformat(),
                )
                self._mark_missing(candidate)
                continue
            self._cache[candidate] = rows
            return candidate, rows
        raise BhavcopyUnavailable(
            f"no bhavcopy published between {target.isoformat()} and "
            f"{(target - timedelta(days=self._max_lookback)).isoformat()}"
        )

    async def get_quote(self, symbol: str, day: date | None = None) -> dict:
        """One symbol's row (EQ preferred, else the first series)."""
        resolved, rows = await self._day_rows(day)
        wanted = symbol.strip().upper()
        matches = [row for row in rows if row.symbol.upper() == wanted]
        if not matches:
            raise SymbolNotFound(f"{wanted} is not in the {resolved.isoformat()} bhavcopy")
        matches.sort(key=lambda row: row.series != "EQ")
        result = matches[0].as_dict()
        if len(matches) > 1:
            result["other_series"] = [row.series for row in matches[1:]]
        return result

    async def search(self, query: str, day: date | None = None, limit: int = 20) -> dict:
        """Substring search over symbols for one day's file."""
        resolved, rows = await self._day_rows(day)
        needle = query.strip().upper()
        if not needle:
            raise ValueError("query must not be empty")
        hits = [row for row in rows if needle in row.symbol.upper()]
        hits.sort(key=lambda row: (row.series != "EQ", row.symbol))
        limit = max(1, min(limit, 200))
        return {
            "date": resolved.isoformat(),
            "query": needle,
            "total_matches": len(hits),
            "returned": min(limit, len(hits)),
            "rows": [row.as_dict() for row in hits[:limit]],
        }

    async def movers(self, day: date | None = None, top: int = 10) -> dict:
        """Advances/declines plus top gainers, losers and most active (EQ)."""
        resolved, rows = await self._day_rows(day)
        top = max(1, min(top, 50))
        eq = [row for row in rows if row.series == "EQ" and row.close is not None]
        moved = [row for row in eq if row.change_pct is not None and row.prev_close]
        gainers = sorted(moved, key=lambda row: row.change_pct, reverse=True)[:top]
        losers = sorted(moved, key=lambda row: row.change_pct)[:top]
        active = sorted(
            (row for row in eq if row.turnover_lacs is not None),
            key=lambda row: row.turnover_lacs,
            reverse=True,
        )[:top]
        return {
            "date": resolved.isoformat(),
            "symbols": len(eq),
            "advances": sum(1 for row in moved if row.change_pct > 0),
            "declines": sum(1 for row in moved if row.change_pct < 0),
            "unchanged": sum(1 for row in moved if row.change_pct == 0),
            "gainers": [row.as_dict() for row in gainers],
            "losers": [row.as_dict() for row in losers],
            "most_active": [row.as_dict() for row in active],
        }

    async def page(
        self,
        day: date | None = None,
        *,
        series: str = "EQ",
        symbols: list[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        """A paginated slice of the file -- the escape hatch for bulk reads."""
        resolved, rows = await self._day_rows(day)
        wanted_series = series.strip().upper()
        selected = [row for row in rows if row.series == wanted_series]
        if symbols:
            wanted = {symbol.strip().upper() for symbol in symbols}
            selected = [row for row in selected if row.symbol.upper() in wanted]
        limit = max(1, min(limit, 5000))
        offset = max(0, offset)
        return {
            "date": resolved.isoformat(),
            "series": wanted_series,
            "total": len(selected),
            "offset": offset,
            "limit": limit,
            "rows": [row.as_dict() for row in selected[offset : offset + limit]],
        }
