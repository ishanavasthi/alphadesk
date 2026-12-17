"""NSE bhavcopy MCP: parser, date resolution, cache and query tools.

Runs fully offline -- the network fetch is injected, and the CSV is the
recorded fixture in ``tests/fixtures/nse_bhavcopy_sample.csv`` (real header,
real rows).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from mcp_servers.nse_bhavcopy.bhavcopy import (
    MISS_TTL_SECONDS,
    RECENT_MISS_DAYS,
    BhavcopyService,
    BhavcopyUnavailable,
    SymbolNotFound,
    parse_bhavcopy,
)

FIXTURE = Path(__file__).parent / "fixtures" / "nse_bhavcopy_sample.csv"
TRADING_DAY = date(2026, 12, 15)


def sample_text() -> str:
    return FIXTURE.read_text()


def service(
    *,
    today: date = TRADING_DAY,
    text: str | None = None,
    missing: set[date] | None = None,
) -> tuple[BhavcopyService, list[date]]:
    """A service over the fixture, recording every day it asks for."""
    calls: list[date] = []
    missing = missing or set()
    payload = sample_text() if text is None else text

    async def fetch(day: date) -> str | None:
        calls.append(day)
        return None if day in missing else payload

    return BhavcopyService(fetch=fetch, today=lambda: today), calls


# --- parsing ---------------------------------------------------------------


def test_parse_strips_padded_headers_and_reads_numbers():
    rows = parse_bhavcopy(sample_text(), series="EQ")
    infy = next(row for row in rows if row.symbol == "INFY")
    assert infy.series == "EQ"
    assert infy.traded_on == TRADING_DAY
    assert infy.prev_close == 1500.00
    assert infy.close == 1504.00
    assert infy.volume == 120000
    assert infy.turnover_lacs == 1800.60
    assert infy.delivery_qty == 60000
    assert infy.delivery_pct == 50.00
    assert infy.change_pct == pytest.approx(0.27, abs=0.01)


def test_parse_series_filter_and_missing_delivery():
    everything = parse_bhavcopy(sample_text())
    assert {row.series for row in everything} == {"EQ", "BE"}
    only_be = parse_bhavcopy(sample_text(), series="be")
    assert [row.symbol for row in only_be] == ["21STCENMGM"]
    assert only_be[0].delivery_qty is None
    assert only_be[0].delivery_pct is None


def test_parse_rejects_an_html_error_page():
    with pytest.raises(BhavcopyUnavailable):
        parse_bhavcopy("<html><body>Access denied</body></html>")


def test_parse_skips_a_malformed_row_instead_of_failing_the_file(caplog):
    bad = (
        "BADDATE, EQ, 2026-12-15, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 5, 0.1, 1, -, -\n"
        "BADQTY, EQ, 15-Dec-2026, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, inf, 0.1, 1, -, -\n"
    )
    with caplog.at_level("WARNING"):
        rows = parse_bhavcopy(sample_text() + bad)
    symbols = {row.symbol for row in rows}
    assert "BADDATE" not in symbols and "BADQTY" not in symbols
    assert len(rows) == len(parse_bhavcopy(sample_text()))
    assert "skipped 2 malformed row(s)" in caplog.text


def test_change_pct_is_none_without_a_prev_close():
    row = parse_bhavcopy(sample_text(), series="EQ")[0]
    assert row.change_pct is not None
    zero = type(row)(**{**row.__dict__, "prev_close": 0.0})
    assert zero.change_pct is None


# --- date resolution and cache --------------------------------------------


async def test_weekend_and_holidays_fall_back_to_last_trading_day():
    monday = date(2026, 12, 14)
    friday_text = sample_text().replace("15-Dec-2026", "11-Dec-2026")
    svc, calls = service(
        today=monday,
        text=friday_text,
        missing={date(2026, 12, 14), date(2026, 12, 13), date(2026, 12, 12)},
    )
    resolved, rows = await svc._day_rows()
    assert resolved == date(2026, 12, 11)
    assert rows  # parsed from the fixture served for the 11th
    assert calls == [date(2026, 12, 14), date(2026, 12, 13), date(2026, 12, 12), date(2026, 12, 11)]


async def test_a_stale_file_is_skipped_not_stored_under_the_requested_date(caplog):
    # NSE has answered a Sunday URL with Friday's file (DATE1 = 11-Dec).
    # It must not be cached as the 13th; the walk continues to the real 11th.
    sunday = date(2026, 12, 13)
    friday_text = sample_text().replace("15-Dec-2026", "11-Dec-2026")
    svc, calls = service(today=date(2026, 12, 14), text=friday_text)
    with caplog.at_level("WARNING", logger="mcp_servers.nse_bhavcopy.bhavcopy"):
        resolved, rows = await svc._day_rows(sunday)
    assert resolved == date(2026, 12, 11)
    assert {row.traded_on for row in rows} == {date(2026, 12, 11)}
    assert calls == [sunday, date(2026, 12, 12), date(2026, 12, 11)]
    assert sorted(svc._cache) == [date(2026, 12, 11)]  # nothing under the 13th or 12th
    assert "served the 2026-12-11 session's file at the 2026-12-13 URL" in caplog.text


async def test_todays_url_serving_yesterdays_file_does_not_become_today():
    # Today's file is not out yet and the URL answers with yesterday's.
    yesterday_text = sample_text().replace("15-Dec-2026", "14-Dec-2026")
    served: dict[date, str] = {
        TRADING_DAY: yesterday_text,  # stale: DATE1 is the 14th
        date(2026, 12, 14): yesterday_text,  # genuine
    }

    async def fetch(day: date) -> str | None:
        return served.get(day)

    svc = BhavcopyService(fetch=fetch, today=lambda: TRADING_DAY)
    quote = await svc.get_quote("INFY")
    assert quote["date"] == "2026-12-14"
    assert TRADING_DAY not in svc._cache


async def test_only_stale_files_in_the_window_raises():
    # Every URL re-serves one old session: nothing matches the day it was
    # asked for except that session itself, which is outside the window.
    old_text = sample_text().replace("15-Dec-2026", "01-Dec-2026")
    svc, _ = service(text=old_text)
    with pytest.raises(BhavcopyUnavailable):
        await svc.page()
    assert svc._cache == {}


async def test_one_download_per_day_per_process():
    svc, calls = service()
    await svc.get_quote("INFY")
    await svc.search("bank")
    await svc.movers()
    await svc.page()
    assert calls == [TRADING_DAY]


async def test_missing_days_are_not_refetched():
    calls: list[date] = []

    async def fetch(day: date) -> str | None:
        calls.append(day)
        return None

    svc = BhavcopyService(fetch=fetch, today=lambda: TRADING_DAY)
    with pytest.raises(BhavcopyUnavailable):
        await svc.get_quote("INFY")
    first = len(calls)
    assert first == 11  # the whole lookback window was tried once
    with pytest.raises(BhavcopyUnavailable):
        await svc.get_quote("INFY")
    assert len(calls) == first  # every day was remembered as missing


async def test_a_recent_miss_is_retried_after_the_ttl():
    # Today's file is not up yet at 3pm; it is by evening. The miss must not
    # stick for the rest of the process.
    published: set[date] = set()
    calls: list[date] = []
    now = [0.0]
    yesterday = sample_text().replace("15-Dec-2026", "14-Dec-2026")

    async def fetch(day: date) -> str | None:
        calls.append(day)
        if day == date(2026, 12, 14):
            return yesterday
        return sample_text() if day in published else None

    svc = BhavcopyService(fetch=fetch, today=lambda: TRADING_DAY, clock=lambda: now[0])
    resolved, _ = await svc._day_rows()
    assert resolved == date(2026, 12, 14)
    assert calls == [TRADING_DAY, date(2026, 12, 14)]

    # Within the TTL the miss is still trusted.
    published.add(TRADING_DAY)
    now[0] = MISS_TTL_SECONDS - 1
    resolved, _ = await svc._day_rows()
    assert resolved == date(2026, 12, 14)
    assert calls.count(TRADING_DAY) == 1

    # After it, today is asked for again and picked up.
    now[0] = MISS_TTL_SECONDS + 1
    resolved, _ = await svc._day_rows()
    assert resolved == TRADING_DAY
    assert calls.count(TRADING_DAY) == 2


async def test_old_misses_stay_cached_past_the_ttl():
    calls: list[date] = []
    now = [0.0]

    async def fetch(day: date) -> str | None:
        calls.append(day)
        return None

    svc = BhavcopyService(fetch=fetch, today=lambda: TRADING_DAY, clock=lambda: now[0])
    with pytest.raises(BhavcopyUnavailable):
        await svc.page()
    now[0] = MISS_TTL_SECONDS * 10
    calls.clear()
    with pytest.raises(BhavcopyUnavailable):
        await svc.page()
    # Only the recent days (today .. today - RECENT_MISS_DAYS) are re-asked.
    assert len(calls) == RECENT_MISS_DAYS + 1
    assert min(calls) == date(2026, 12, 15 - RECENT_MISS_DAYS)


async def test_future_date_is_rejected():
    svc, calls = service()
    with pytest.raises(BhavcopyUnavailable):
        await svc.get_quote("INFY", date(2026, 12, 16))
    assert calls == []


async def test_no_file_anywhere_in_the_window_raises():
    async def fetch(day: date) -> str | None:
        return None

    svc = BhavcopyService(fetch=fetch, today=lambda: TRADING_DAY)
    with pytest.raises(BhavcopyUnavailable):
        await svc.page()


# --- query tools -----------------------------------------------------------


async def test_get_quote_prefers_eq_and_is_case_insensitive():
    svc, _ = service()
    quote = await svc.get_quote("infy")
    assert quote["symbol"] == "INFY"
    assert quote["series"] == "EQ"
    assert quote["date"] == TRADING_DAY.isoformat()
    with pytest.raises(SymbolNotFound):
        await svc.get_quote("NOPE")


async def test_get_quote_prefers_eq_over_another_series():
    text = sample_text() + "INFY, BE, 15-Dec-2026, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 5, 0.1, 1, -, -\n"
    svc, _ = service(text=text)
    quote = await svc.get_quote("INFY")
    assert quote["series"] == "EQ"
    assert quote["other_series"] == ["BE"]


async def test_search_matches_substrings_and_respects_limit():
    svc, _ = service()
    result = await svc.search("zy")
    assert result["total_matches"] == 1
    assert result["rows"][0]["symbol"] == "ZYDUSWELL"
    limited = await svc.search("e", limit=1)
    assert limited["returned"] == 1
    with pytest.raises(ValueError):
        await svc.search("  ")


async def test_movers_orders_gainers_losers_and_active():
    svc, _ = service()
    result = await svc.movers(top=3)
    assert result["date"] == TRADING_DAY.isoformat()
    assert result["advances"] + result["declines"] + result["unchanged"] == 6
    changes = [row["change_pct"] for row in result["gainers"]]
    assert changes == sorted(changes, reverse=True)
    losses = [row["change_pct"] for row in result["losers"]]
    assert losses == sorted(losses)
    turnover = [row["turnover_lacs"] for row in result["most_active"]]
    assert turnover == sorted(turnover, reverse=True)


async def test_page_filters_and_paginates():
    svc, _ = service()
    first = await svc.page(limit=2)
    assert first["total"] == 6
    assert len(first["rows"]) == 2
    second = await svc.page(limit=2, offset=2)
    assert second["rows"][0]["symbol"] != first["rows"][0]["symbol"]
    only = await svc.page(symbols=["tcs", "infy"])
    assert {row["symbol"] for row in only["rows"]} == {"TCS", "INFY"}


# --- server surface --------------------------------------------------------


async def test_server_registers_the_four_tools():
    from mcp_servers.nse_bhavcopy import server

    tools = {tool.name for tool in await server.mcp.list_tools()}
    assert tools == {"get_quote", "search_symbols", "market_movers", "get_bhavcopy"}
