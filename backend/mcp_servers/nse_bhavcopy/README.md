# NSE bhavcopy MCP server

A local, read-only [MCP](https://modelcontextprotocol.io) server over NSE's
**official end-of-day bhavcopy** -- every listed symbol's OHLC, close, volume,
turnover, trades and delivery data. No API key, no vendor, no scraping of HTML.

It exists so the Lab (and any MCP host) can ground NSE questions in the
exchange's own file instead of in a simulation's memory. It is the market-data
complement to the remote IND Money MCP the app already consumes: that one knows
a user's portfolio, this one knows the whole market's closing prices.

**End of day only.** It is not a live quote feed and never claims to be.

## Run it

From `backend/`:

```bash
python -m mcp_servers.nse_bhavcopy.server
```

stdio transport, one process per client. Client config:

```json
{
  "mcpServers": {
    "nse-bhavcopy": {
      "command": "/path/to/.venv/bin/python",
      "args": ["-m", "mcp_servers.nse_bhavcopy.server"],
      "cwd": "/path/to/alphadesk/backend"
    }
  }
}
```

## Tools

| Tool | Answers |
| --- | --- |
| `get_quote(symbol, date?)` | One symbol's row: OHLC, close, change %, volume, turnover, delivery. EQ is preferred when several series list the symbol. |
| `search_symbols(query, date?, limit?)` | Substring search over symbols in one day's file. |
| `market_movers(date?, top?)` | Advances/declines and the top gainers, losers and most-active EQ symbols. |
| `get_bhavcopy(date?, series?, symbols?, limit?, offset?)` | A paginated slice of the whole file -- the escape hatch for bulk reads. |

Dates are `YYYY-MM-DD`; omit for the latest trading day.

## Data source and behaviour

- Source: `https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_DDMMYYYY.csv`
  (the URL NSE's own site links to; `www.nseindia.com` redirects here).
- **A date is resolved, never assumed.** Weekends and exchange holidays have no
  file (404), so a request walks back up to 10 calendar days to the last
  published one and the response says which day it settled on. Any other
  non-200 is an error, not a silent holiday.
- **One download per day per process** (~400 KB), then every query reads the
  parsed rows from memory. A missing file within 3 days of today may just not
  be published yet, so that miss is retried after 15 minutes; older misses
  (weekends, holidays) are remembered for the life of the process.
- Every row's own `DATE1` column is authoritative -- the file name is only a
  request. A file whose trade date is not the day it was requested for (NSE
  re-serving the previous session at a weekend, holiday or not-yet-published
  URL) is skipped with a warning and never stored under the requested date; the
  walk back continues to the file's real day. A malformed row is skipped and
  logged, never fails the whole file.
- The archive likes a browser `User-Agent`; the server sends one.

## Tests

```bash
cd backend
pytest tests/test_nse_bhavcopy.py
```

Fully offline: the fetch is injected and the CSV is the recorded fixture at
`tests/fixtures/nse_bhavcopy_sample.csv`.
