"""NSE bhavcopy MCP server (stdio).

Run it from ``backend/``::

    python -m mcp_servers.nse_bhavcopy.server

Client config (Claude Desktop / Cursor / any MCP host)::

    {
      "mcpServers": {
        "nse-bhavcopy": {
          "command": "/path/to/.venv/bin/python",
          "args": ["-m", "mcp_servers.nse_bhavcopy.server"],
          "cwd": "/path/to/alphadesk/backend"
        }
      }
    }

Every tool is read-only and answers from NSE's official end-of-day file
(see ``bhavcopy.py``); nothing here touches a user's holdings.
"""

from __future__ import annotations

from datetime import date

from mcp.server.fastmcp import FastMCP

from .bhavcopy import BhavcopyService

mcp = FastMCP(
    "nse-bhavcopy",
    instructions=(
        "Official NSE end-of-day bhavcopy: OHLC, close, volume, turnover and "
        "delivery data for every listed symbol. Dates are YYYY-MM-DD; omit the "
        "date for the latest trading day. The date is resolved to the last "
        "published file, so a weekend or holiday quietly falls back and the "
        "response says which day it settled on. End-of-day only -- never a "
        "live quote."
    ),
)

_service = BhavcopyService()


def _day(raw: str | None) -> date | None:
    if raw is None or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as error:
        raise ValueError(f"date must be YYYY-MM-DD, got {raw!r}") from error


@mcp.tool()
async def get_quote(symbol: str, date: str | None = None) -> dict:
    """One symbol's OHLC, close, change %, volume, turnover and delivery data.

    Args:
        symbol: NSE symbol, e.g. "INFY" (case-insensitive).
        date: Trading day YYYY-MM-DD. Omit for the latest published day.
    """
    return await _service.get_quote(symbol, _day(date))


@mcp.tool()
async def search_symbols(query: str, date: str | None = None, limit: int = 20) -> dict:
    """Find symbols whose name contains ``query`` in one day's bhavcopy.

    Args:
        query: Substring of the symbol, e.g. "BANK" (case-insensitive).
        date: Trading day YYYY-MM-DD. Omit for the latest published day.
        limit: Maximum rows to return (1-200).
    """
    return await _service.search(query, _day(date), limit)


@mcp.tool()
async def market_movers(date: str | None = None, top: int = 10) -> dict:
    """Advances/declines plus the top gainers, losers and most active EQ symbols.

    Args:
        date: Trading day YYYY-MM-DD. Omit for the latest published day.
        top: How many rows per list (1-50).
    """
    return await _service.movers(_day(date), top)


@mcp.tool()
async def get_bhavcopy(
    date: str | None = None,
    series: str = "EQ",
    symbols: list[str] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """A paginated slice of the full file, for bulk reads.

    Args:
        date: Trading day YYYY-MM-DD. Omit for the latest published day.
        series: NSE series to keep, e.g. "EQ", "BE", "SM" (default EQ).
        symbols: Optional list of symbols to keep.
        limit: Page size (1-5000).
        offset: Rows to skip.
    """
    return await _service.page(
        _day(date),
        series=series,
        symbols=symbols,
        limit=limit,
        offset=offset,
    )


def main() -> None:
    mcp.run()  # stdio by default


if __name__ == "__main__":
    main()
