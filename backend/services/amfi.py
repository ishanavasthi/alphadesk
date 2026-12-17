"""Mutual-fund reference data from AMFI's daily NAV file (issue #43, card B4).

**What this owns.** `fund_reference` (one row per AMFI scheme: ISINs, name, AMC,
raw + normalized category, plan, option) and `fund_nav` (the dated NAV history
per scheme). Both are **cross-user market data**, not a person's rows: no
`user_id`, no FK into `users`, and deliberately absent from `DELETE /account`'s
cascade.

**Source.** The AMFI daily file at :data:`AMFI_NAV_URL` (the
`www.amfiindia.com` path 302s there). It is a full snapshot: category section
headers, AMC headers and semicolon rows interleaved. The file currently carries
eight columns
(`Scheme Code;ISIN ... Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date`)
but the six-column shape the card documented is still accepted — the column
positions come from the file's own header line, not from an assumed layout.
Lines are CRLF and the file is UTF-8 (curly apostrophes in headers), so every
line is stripped of both before it is interpreted.

**Every row's own `Date` is authoritative.** Dead schemes stay in the file for
years with a stale date (scheme 128954 carried `05-May-2020`), so the ingest
stores the row's date and never the file's date or "today". A run that filed a
five-year-old NAV under today would render it as a current price.

**Category vocabulary is dirty and is normalized through a maintained map.**
AMFI writes the same SEBI category several ways
(`Equity Scheme - Contra Fund` / `Equity Schemes - Contra Fund`;
`Sectoral/ Thematic` / `Sectoral Fund` / `Thematic Fund`;
`ELSS` / `ELSS- Tax Saver Fund`), and grouping on the raw string splits one
category average in half. :data:`CATEGORY_MAP` maps every known raw header onto
one canonical SEBI-shaped bucket. An unknown header is **loud**: it is logged at
ERROR, counted in the ingest report, and its rows keep `category_normalized =
NULL` rather than being folded into a wrong bucket. Adding a new AMFI header is
a one-line map entry, made deliberately.

**Join strategy: a holdings row -> a scheme** (documented here; the holdings
UI does not consume it yet).

1. **Exact match first.** A holdings row that carries an ISIN matches
   `fund_reference.isin_growth` / `isin_reinvestment` exactly; one that carries
   an AMFI scheme code matches `scheme_code` exactly. Per #35's spike a
   holdings row carries its own fund identifier (`investment_code` echoes back
   as `fund_id`), so whatever identifier the row has is matched exactly before
   anything fuzzy runs. These are confidence 1.0 and the only matches that may
   ever be presented as certain.
2. **Then a scored name match, never a heuristic join on its own.** Plan and
   option are parsed out of both names first (a Direct-Growth row must not match
   a Regular-IDCW scheme), the AMC must agree, and the remaining name tokens are
   compared. The score is a confidence, not a verdict.
3. **No badge and no group when the match is uncertain.** A row below the
   confidence bar renders without a plan badge and is left out of the AMC /
   category group-by entirely. An unmatched row is an honest row; a mis-join
   silently attaches the wrong category, AMC and NAV to someone's real holding,
   which is worse than showing nothing.

**`mfapi.in` is a one-time backfill, not a runtime dependency.** It is an
unofficial, free, no-SLA AMFI wrapper. `scripts/backfill_fund_nav.py` seeds
history from it once; after that our own history grows by appending the daily
AMFI file, and nothing in this module imports or calls it.

**Privacy.** This is market data, ingested into our own DB. Nothing here ever
sends a user's positions anywhere; the only external call is a plain GET of the
public NAV file.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import FundNav, FundReference, utcnow

log = logging.getLogger(__name__)

#: AMFI's daily NAV file. The `www.amfiindia.com` path 302s to this host.
AMFI_NAV_URL = "https://portal.amfiindia.com/spages/NAVAll.txt"

#: `fund_nav.source` values. `amfi` is the source of record; `mfapi` only ever
#: appears on rows written by the one-time backfill script.
SOURCE_AMFI = "amfi"
SOURCE_MFAPI = "mfapi"

#: Rows per INSERT. asyncpg's parameter limit is 32,767 and a reference row is
#: ~11 columns, so 500 rows is comfortably inside it while still being far
#: fewer round trips than one row at a time.
_REFERENCE_BATCH = 500
_NAV_BATCH = 1000

#: The fewest schemes a genuine NAVAll.txt can carry. The live file lists
#: ~14,000+; a body with fewer than this is a cut-off download or a stub page,
#: and ingesting it would report a "successful" night that stored next to
#: nothing. Read at call time so a test with the 37-row fixture can lower it.
MIN_SCHEMES = 1000

_CATEGORY_HEADER_RE = re.compile(r"^(?:(Open|Close) Ended Schemes)\((.*)\)\s*$")
_PLAN_RE = re.compile(r"\b(direct|regular)\s+plan\b", re.IGNORECASE)

#: Month abbreviations, matched ourselves rather than with `%b`: `strptime`'s
#: `%b` is locale-dependent, and a server with a non-English locale would fail
#: to parse a date that is perfectly valid.
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

#: Values AMFI uses for "no value" in the ISIN / NAV columns.
_BLANKS = frozenset({"", "-", "na", "n.a.", "n/a"})

#: The six-column layout the card documented, used only when the file has no
#: header line to read positions from.
_SIX_COLUMN_MAP: dict[str, int] = {
    "scheme_code": 0,
    "isin_growth": 1,
    "isin_reinvestment": 2,
    "scheme_name": 3,
    "nav": 4,
    "date": 5,
}


# --------------------------------------------------------------------------- #
# The maintained category map
# --------------------------------------------------------------------------- #
#: Raw AMFI section header (the text inside `Open Ended Schemes(...)`) ->
#: canonical SEBI-shaped bucket. Grouped by scheme family; every key on the left
#: was observed in the live file, and several spellings collapsing onto one
#: value on the right is the entire point (see the module docstring).
#:
#: An unknown key is NOT silently passed through: `normalize_category` returns
#: None, the ingest logs it at ERROR and reports it, and the row keeps only the
#: raw header. Extend this map when AMFI invents a header.
CATEGORY_MAP: dict[str, str] = {
    # --- equity ---------------------------------------------------------- #
    "Equity Scheme - Large Cap Fund": "Equity Scheme - Large Cap Fund",
    "Equity Schemes - Large Cap Fund": "Equity Scheme - Large Cap Fund",
    "Equity Scheme - Large & Mid Cap Fund": "Equity Scheme - Large & Mid Cap Fund",
    "Equity Schemes - Large & Mid Cap Fund": "Equity Scheme - Large & Mid Cap Fund",
    "Equity Scheme - Mid Cap Fund": "Equity Scheme - Mid Cap Fund",
    "Equity Schemes - Mid Cap Fund": "Equity Scheme - Mid Cap Fund",
    "Equity Scheme - Small Cap Fund": "Equity Scheme - Small Cap Fund",
    "Equity Schemes - Small Cap Fund": "Equity Scheme - Small Cap Fund",
    "Equity Scheme - Multi Cap Fund": "Equity Scheme - Multi Cap Fund",
    "Equity Schemes - Multi Cap Fund": "Equity Scheme - Multi Cap Fund",
    "Equity Scheme - Flexi Cap Fund": "Equity Scheme - Flexi Cap Fund",
    "Equity Schemes - Flexi Cap Fund": "Equity Scheme - Flexi Cap Fund",
    "Equity Scheme - Focused Fund": "Equity Scheme - Focused Fund",
    "Equity Schemes - Focused Fund": "Equity Scheme - Focused Fund",
    "Equity Scheme - Value Fund": "Equity Scheme - Value Fund",
    "Equity Schemes - Value Fund": "Equity Scheme - Value Fund",
    "Equity Scheme - Dividend Yield Fund": "Equity Scheme - Dividend Yield Fund",
    "Equity Schemes - Dividend Yield Fund": "Equity Scheme - Dividend Yield Fund",
    # The documented singular/plural split.
    "Equity Scheme - Contra Fund": "Equity Scheme - Contra Fund",
    "Equity Schemes - Contra Fund": "Equity Scheme - Contra Fund",
    # The documented three-way split: one SEBI bucket, "Sectoral/Thematic".
    "Equity Scheme - Sectoral/ Thematic": "Equity Scheme - Sectoral/Thematic Fund",
    "Equity Schemes - Sectoral Fund": "Equity Scheme - Sectoral/Thematic Fund",
    "Equity Schemes - Thematic Fund": "Equity Scheme - Sectoral/Thematic Fund",
    # The documented ELSS split (the close-ended ELSS section is the third).
    "ELSS": "Equity Scheme - ELSS",
    "Equity Scheme - ELSS": "Equity Scheme - ELSS",
    "Equity Schemes - ELSS- Tax Saver Fund": "Equity Scheme - ELSS",
    # --- debt ------------------------------------------------------------- #
    "Debt Scheme - Overnight Fund": "Debt Scheme - Overnight Fund",
    "Income/Debt Oriented Schemes - Overnight Fund": "Debt Scheme - Overnight Fund",
    "Debt Scheme - Liquid Fund": "Debt Scheme - Liquid Fund",
    "Income/Debt Oriented Schemes - Liquid Fund": "Debt Scheme - Liquid Fund",
    "Debt Scheme - Ultra Short Duration Fund": "Debt Scheme - Ultra Short Duration Fund",
    "Income/Debt Oriented Schemes - Ultra Short Term Fund": (
        "Debt Scheme - Ultra Short Duration Fund"
    ),
    # A legacy duration band that straddles two SEBI buckets; grouped with the
    # nearest one rather than left as a one-member category of its own.
    "Income/Debt Oriented Schemes - Ultra Short to Short Term Fund": (
        "Debt Scheme - Ultra Short Duration Fund"
    ),
    "Debt Scheme - Low Duration Fund": "Debt Scheme - Low Duration Fund",
    "Debt Scheme - Money Market Fund": "Debt Scheme - Money Market Fund",
    "Income/Debt Oriented Schemes - Money Market Fund": "Debt Scheme - Money Market Fund",
    "Debt Scheme - Short Duration Fund": "Debt Scheme - Short Duration Fund",
    "Income/Debt Oriented Schemes - Short Term Fund": "Debt Scheme - Short Duration Fund",
    "Debt Scheme - Medium Duration Fund": "Debt Scheme - Medium Duration Fund",
    "Income/Debt Oriented Schemes - Medium Term Fund": "Debt Scheme - Medium Duration Fund",
    "Debt Scheme - Medium to Long Duration Fund": "Debt Scheme - Medium to Long Duration Fund",
    "Income/Debt Oriented Schemes - Medium to Long Term Fund": (
        "Debt Scheme - Medium to Long Duration Fund"
    ),
    "Debt Scheme - Long Duration Fund": "Debt Scheme - Long Duration Fund",
    "Income/Debt Oriented Schemes - Long Term Fund": "Debt Scheme - Long Duration Fund",
    "Debt Scheme - Dynamic Bond": "Debt Scheme - Dynamic Bond",
    "Income/Debt Oriented Schemes - Dynamic Term Fund": "Debt Scheme - Dynamic Bond",
    "Debt Scheme - Corporate Bond Fund": "Debt Scheme - Corporate Bond Fund",
    "Income/Debt Oriented Schemes - Corporate Bond Fund": "Debt Scheme - Corporate Bond Fund",
    "Debt Scheme - Credit Risk Fund": "Debt Scheme - Credit Risk Fund",
    "Income/Debt Oriented Schemes - Credit Risk Fund": "Debt Scheme - Credit Risk Fund",
    "Debt Scheme - Banking and PSU Fund": "Debt Scheme - Banking and PSU Fund",
    "Income/Debt Oriented Schemes - Banking and PSU Debt Fund": (
        "Debt Scheme - Banking and PSU Fund"
    ),
    "Debt Scheme - Gilt Fund": "Debt Scheme - Gilt Fund",
    "Income/Debt Oriented Schemes - Gilt Fund": "Debt Scheme - Gilt Fund",
    # The legacy bare "Gilt" section.
    "Gilt": "Debt Scheme - Gilt Fund",
    "Income/Debt Oriented Schemes - 10-year Constant Maturity Gilt Fund": (
        "Debt Scheme - Gilt Fund with 10-year Constant Duration"
    ),
    "Income/Debt Oriented Schemes - Floating Interest Rates Fund": "Debt Scheme - Floater Fund",
    "Income/Debt Oriented Schemes - Fixed Term Plan": "Debt Scheme - Fixed Term Plan",
    "Income/Debt Oriented Schemes - Other Debt Scheme": "Debt Scheme - Other Debt Scheme",
    # A *debt* sectoral section, kept apart from the equity Sectoral/Thematic.
    "Income/Debt Oriented Schemes - Sectoral Fund": "Debt Scheme - Sectoral Fund",
    # Legacy bare sections: no SEBI category, kept honestly labelled.
    "Income": "Debt Scheme - Income (Legacy)",
    # --- hybrid ----------------------------------------------------------- #
    "Hybrid Scheme - Conservative Hybrid Fund": "Hybrid Scheme - Conservative Hybrid Fund",
    "Hybrid Schemes - Conservative Hybrid Fund": "Hybrid Scheme - Conservative Hybrid Fund",
    "Hybrid Scheme - Balanced Hybrid Fund": "Hybrid Scheme - Balanced Hybrid Fund",
    "Hybrid Schemes - Balanced Hybrid Fund": "Hybrid Scheme - Balanced Hybrid Fund",
    "Hybrid Scheme - Aggressive Hybrid Fund": "Hybrid Scheme - Aggressive Hybrid Fund",
    "Hybrid Schemes - Aggressive Hybrid Fund": "Hybrid Scheme - Aggressive Hybrid Fund",
    "Hybrid Scheme - Dynamic Asset Allocation or Balanced Advantage": (
        "Hybrid Scheme - Dynamic Asset Allocation/Balanced Advantage"
    ),
    "Hybrid Schemes - Balanced Advantage Fund/ Dynamic Asset Allocation": (
        "Hybrid Scheme - Dynamic Asset Allocation/Balanced Advantage"
    ),
    "Hybrid Scheme - Multi Asset Allocation": "Hybrid Scheme - Multi Asset Allocation Fund",
    "Hybrid Schemes - Multi Asset Allocation Fund": "Hybrid Scheme - Multi Asset Allocation Fund",
    "Hybrid Scheme - Arbitrage Fund": "Hybrid Scheme - Arbitrage Fund",
    "Hybrid Schemes - Arbitrage Fund": "Hybrid Scheme - Arbitrage Fund",
    "Hybrid Scheme - Equity Savings": "Hybrid Scheme - Equity Savings Fund",
    "Hybrid Schemes - Equity Savings Fund": "Hybrid Scheme - Equity Savings Fund",
    # --- solution oriented ------------------------------------------------ #
    "Solution Oriented Scheme - Retirement Fund": "Solution Oriented Scheme - Retirement Fund",
    "Solution Oriented Schemes ** - Retirement Fund": "Solution Oriented Scheme - Retirement Fund",
    "Solution Oriented Scheme - Children's Fund": "Solution Oriented Scheme - Children's Fund",
    "Children's Fund - Childrens' Fund": "Solution Oriented Scheme - Children's Fund",
    "Life Cycle Funds - Life Cycle Fund with Maturity of 5 Years": (
        "Solution Oriented Scheme - Life Cycle Fund"
    ),
    "Life Cycle Funds - Life Cycle Fund with Maturity of 10 Years": (
        "Solution Oriented Scheme - Life Cycle Fund"
    ),
    "Life Cycle Funds - Life Cycle Fund with Maturity of 15 Years": (
        "Solution Oriented Scheme - Life Cycle Fund"
    ),
    "Life Cycle Funds - Life Cycle Fund with Maturity of 30 Years": (
        "Solution Oriented Scheme - Life Cycle Fund"
    ),
    # --- index / ETF / FoF / other ---------------------------------------- #
    "Index Funds - Equity Funds": "Other Scheme - Index Fund (Equity)",
    "Index Funds - Debt Funds": "Other Scheme - Index Fund (Debt)",
    "Index Funds - Hybrid Fund": "Other Scheme - Index Fund (Hybrid)",
    "Other Scheme - Index Funds": "Other Scheme - Index Fund (Other)",
    "Exchange Traded Funds (ETFs) - Equity ETF": "Other Scheme - ETF (Equity)",
    "Exchange Traded Funds (ETFs) - Debt ETF": "Other Scheme - ETF (Debt)",
    "Exchange Traded Funds (ETFs) - Hybrid ETF": "Other Scheme - ETF (Hybrid)",
    "Exchange Traded Funds (ETFs) - Gold ETF": "Other Scheme - ETF (Gold)",
    "Exchange Traded Funds (ETFs) - Silver ETF": "Other Scheme - ETF (Silver)",
    "Exchange Traded Funds (ETFs) - ETFs investing overseas": "Other Scheme - ETF (Overseas)",
    "Exchange Traded Funds (ETFs) - Other ETF": "Other Scheme - ETF (Other)",
    "Other Scheme - Gold ETF": "Other Scheme - ETF (Gold)",
    "Other Scheme - Other ETFs": "Other Scheme - ETF (Other)",
    "Fund of Funds Scheme (Domestic) - Fund of Funds Scheme (Domestic)": (
        "Other Scheme - Fund of Funds (Domestic)"
    ),
    "Other Scheme - FoF Domestic": "Other Scheme - Fund of Funds (Domestic)",
    "Overseas Fund of Funds - Fund of Funds investing overseas": (
        "Other Scheme - Fund of Funds (Overseas)"
    ),
    "Other Scheme - FoF Overseas": "Other Scheme - Fund of Funds (Overseas)",
    # A legacy section whose header is an option name, not a category.
    "Growth": "Other Scheme - Legacy (Growth)",
}


def _clean_header(raw: str) -> str:
    """Collapse whitespace and unify apostrophes before a map lookup."""
    return " ".join(raw.replace("\u2019", "'").split())


def normalize_category(raw: Optional[str]) -> Optional[str]:
    """The SEBI-shaped bucket for an AMFI header, or None when unmapped.

    None is the loud path: callers must report it (the ingest logs at ERROR and
    counts it), never substitute a guess. A row in the wrong bucket quietly
    corrupts every category average that includes it.
    """
    if raw is None:
        return None
    return CATEGORY_MAP.get(_clean_header(raw))


# --------------------------------------------------------------------------- #
# Value cleaning
# --------------------------------------------------------------------------- #
def _blank_to_none(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    return None if value.casefold() in _BLANKS else value


def parse_amfi_date(value: Optional[str]) -> Optional[date]:
    """Parse AMFI's `dd-Mon-yyyy` (e.g. `15-Dec-2026`), or None if malformed.

    The year must be four digits: a line cut off mid-date (`15-Dec-20`) must not
    parse as the year 20.
    """
    if not value:
        return None
    parts = value.strip().split("-")
    if len(parts) != 3:
        return None
    day, month, year = parts
    if len(year.strip()) != 4:
        return None
    try:
        return date(int(year), _MONTHS[month.strip().lower()], int(day))
    except (KeyError, ValueError):
        return None


def valid_nav(value: Any) -> Optional[Decimal]:
    """A usable NAV as Decimal, or None.

    `Decimal` happily parses `NaN`, `Infinity` and `sNaN`, and Postgres
    `numeric` stores NaN, so without this a placeholder would land in history as
    a price. A NAV is a positive unit price: zero (AMFI writes `0` for some dead
    schemes) and negatives are placeholders too.
    """
    if value is None:
        return None
    try:
        nav = value if isinstance(value, Decimal) else Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    if not nav.is_finite() or nav <= 0:
        return None
    return nav


def _parse_nav(value: Optional[str]) -> Optional[Decimal]:
    """A NAV as Decimal, or None for AMFI's blanks / non-numeric placeholders."""
    cleaned = _blank_to_none(value)
    if cleaned is None:
        return None
    return valid_nav(cleaned)


def _normalize_plan(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    lowered = value.casefold()
    if "direct" in lowered:
        return "Direct"
    if "regular" in lowered:
        return "Regular"
    return None


def _normalize_option(value: Optional[str]) -> Optional[str]:
    """Collapse AMFI's option vocabulary onto the badge families.

    IDCW is the current name for what used to be Dividend, and AMFI still uses
    both plus the long form ("Income Distribution cum capital withdrawal");
    Growth and Bonus are stable. Anything else is kept verbatim so an unusual
    option is visible rather than dropped.
    """
    if not value:
        return None
    lowered = value.casefold()
    if "idcw" in lowered or "dividend" in lowered or "income distribution" in lowered:
        return "IDCW"
    if "bonus" in lowered:
        return "Bonus"
    if "growth" in lowered:
        return "Growth"
    return value.strip() or None


def _option_from_name(name: str) -> Optional[str]:
    lowered = name.casefold()
    if "idcw" in lowered or "dividend" in lowered or "income distribution" in lowered:
        return "IDCW"
    if "bonus" in lowered:
        return "Bonus"
    if re.search(r"\bgrowth\b", lowered):
        return "Growth"
    return None


def derive_plan_option(
    scheme_name: str, plan: Optional[str] = None, option: Optional[str] = None
) -> tuple[Optional[str], Optional[str]]:
    """Plan and option for a scheme, from AMFI's columns or else its name.

    The name fallback is what makes the six-column legacy layout usable, and it
    fills a blank cell in the eight-column one. It matches "Direct Plan" /
    "Regular Plan" as a phrase, not the bare word: "UTI - Regular Saving Fund"
    is a fund whose *name* contains "Regular", not a regular plan.
    """
    resolved_plan = _normalize_plan(plan)
    if resolved_plan is None:
        match = _PLAN_RE.search(scheme_name)
        if match:
            resolved_plan = match.group(1).title()
    resolved_option = _normalize_option(option) or _option_from_name(scheme_name)
    return resolved_plan, resolved_option


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class NavRow:
    """One scheme row, cleaned, with its own section context attached."""

    scheme_code: str
    scheme_name: str
    isin_growth: Optional[str]
    isin_reinvestment: Optional[str]
    amc: str
    category_raw: str
    category_normalized: Optional[str]
    plan: Optional[str]
    option: Optional[str]
    #: The row's own NAV and date. Either can be None when the file's cell was
    #: unparseable; the reference row is still worth keeping.
    nav: Optional[Decimal]
    nav_date: Optional[date]


@dataclass
class ParsedNavFile:
    rows: list[NavRow] = field(default_factory=list)
    #: Distinct AMC headers, first-seen order.
    amcs: list[str] = field(default_factory=list)
    #: Raw category header -> how many scheme rows it covered.
    category_row_counts: Counter = field(default_factory=Counter)
    malformed_rows: int = 0
    nav_missing: int = 0
    date_missing: int = 0
    #: Whether AMFI's own `Scheme Code;...` header line was seen.
    has_header: bool = False
    #: The last `;` line could not be a complete row (fewer fields than the
    #: header, or a non-blank date that does not parse): the download was cut.
    truncated: bool = False


def _column_map(header_line: str) -> dict[str, int]:
    """Column positions from AMFI's own header line.

    Header-driven on purpose: the live file grew `Plan`/`Option` columns that
    the card's six-column documentation did not have, and a positional parser
    would have read the NAV as the plan. Labels, not positions, are the stable
    part.
    """
    columns: dict[str, int] = {}
    for index, label in enumerate(header_line.split(";")):
        lowered = label.strip().casefold()
        if lowered.startswith("scheme code"):
            columns["scheme_code"] = index
        elif "isin" in lowered and "reinvest" in lowered:
            columns["isin_reinvestment"] = index
        elif "isin" in lowered:
            columns.setdefault("isin_growth", index)
        elif lowered.startswith("scheme name"):
            columns["scheme_name"] = index
        elif lowered == "plan":
            columns["plan"] = index
        elif lowered == "option":
            columns["option"] = index
        elif "net asset value" in lowered or lowered == "nav":
            columns["nav"] = index
        elif lowered == "date":
            columns["date"] = index
    return columns


def _fallback_columns(field_count: int) -> dict[str, int]:
    """Positions when the file has no header: the documented six-column shape."""
    if field_count >= 8:
        # Same order the live eight-column file uses.
        return {
            "scheme_code": 0,
            "isin_growth": 1,
            "isin_reinvestment": 2,
            "scheme_name": 3,
            "plan": 4,
            "option": 5,
            "nav": 6,
            "date": 7,
        }
    return dict(_SIX_COLUMN_MAP)


def parse_nav_all(text: str) -> ParsedNavFile:
    """Parse AMFI's NAVAll.txt into cleaned scheme rows plus section context.

    Pure and offline: no network, no database. Section headers set the AMC and
    category that following rows inherit; each row's own Date is kept as-is.
    """
    parsed = ParsedNavFile()
    seen_amcs: set[str] = set()
    current_amc: Optional[str] = None
    current_category: Optional[str] = None
    columns: Optional[dict[str, int]] = None
    header_fields = 0
    last_row_fields: Optional[list[str]] = None

    for raw_line in text.splitlines():
        line = raw_line.replace("\r", "").lstrip("\ufeff").strip()
        if not line:
            continue

        if ";" not in line:
            category_match = _CATEGORY_HEADER_RE.match(line)
            if category_match:
                current_category = category_match.group(2).strip()
            else:
                current_amc = line
                if line not in seen_amcs:
                    seen_amcs.add(line)
                    parsed.amcs.append(line)
            continue

        if line.casefold().startswith("scheme code"):
            columns = _column_map(line)
            header_fields = len(line.split(";"))
            parsed.has_header = True
            continue

        fields = [field.strip() for field in line.split(";")]
        last_row_fields = fields
        mapping = columns or _fallback_columns(len(fields))

        def cell(name: str) -> Optional[str]:
            index = mapping.get(name)
            if index is None or index >= len(fields):
                return None
            return fields[index] or None

        scheme_code = cell("scheme_code")
        scheme_name = cell("scheme_name")
        if not scheme_code or not scheme_name:
            parsed.malformed_rows += 1
            continue

        category_raw = current_category or "UNKNOWN"
        category_normalized = normalize_category(category_raw)
        plan, option = derive_plan_option(
            scheme_name, cell("plan"), cell("option")
        )
        nav = _parse_nav(cell("nav"))
        nav_date = parse_amfi_date(cell("date"))

        if nav is None:
            parsed.nav_missing += 1
        elif nav_date is None:
            parsed.date_missing += 1

        parsed.category_row_counts[category_raw] += 1
        parsed.rows.append(
            NavRow(
                scheme_code=scheme_code,
                scheme_name=scheme_name,
                isin_growth=_blank_to_none(cell("isin_growth")),
                isin_reinvestment=_blank_to_none(cell("isin_reinvestment")),
                amc=current_amc or "UNKNOWN",
                category_raw=category_raw,
                category_normalized=category_normalized,
                plan=plan,
                option=option,
                nav=nav,
                nav_date=nav_date,
            )
        )

    if last_row_fields is not None and columns is not None:
        parsed.truncated = _last_row_is_incomplete(last_row_fields, columns, header_fields)

    return parsed


def _last_row_is_incomplete(
    fields: list[str], columns: dict[str, int], header_fields: int
) -> bool:
    """Whether the file's last data row is a stub of a row rather than a row.

    Judged on the row's *structure*, never on how the line ends. A trailing
    `;` after a complete row is only an extra empty field and says nothing
    about the download (a legitimate file may carry one), so it is ignored. A
    cut shows up as one of three things:

    - fewer fields than the header declares (the cut fell before the last
      separator);
    - a NAV but no date (the cut fell right after the separator that precedes
      the date, which leaves a full field count and an empty date);
    - a date that is there but does not parse (the cut fell inside it, so
      `25-May-201` must not read as a year).

    A blank date next to no NAV (`N.A.`) is not flagged: that is a scheme with
    nothing to date, not a cut.
    """
    if len(fields) < header_fields:
        return True

    def cell(name: str) -> Optional[str]:
        index = columns.get(name)
        if index is None or index >= len(fields):
            return None
        return _blank_to_none(fields[index])

    if "date" not in columns:
        return False
    date_cell = cell("date")
    if date_cell is not None:
        return parse_amfi_date(date_cell) is None
    return _parse_nav(cell("nav")) is not None


class NavFileRejected(ValueError):
    """The fetched body is not a complete NAVAll.txt; nothing was written."""


_HTML_RE = re.compile(r"<\s*(?:!doctype|html|head|body)\b", re.IGNORECASE)


def validate_nav_file(
    text: str, parsed: ParsedNavFile, *, min_schemes: Optional[int] = None
) -> None:
    """Refuse a body that is not a whole AMFI file, before anything is written.

    An error page, a cut-off download or an empty body would otherwise be
    upserted and answered with a 200, and the night would read as ingested.
    """
    floor = MIN_SCHEMES if min_schemes is None else min_schemes
    if _HTML_RE.search(text[:4096]):
        raise NavFileRejected("the body is an HTML page, not NAVAll.txt")
    if not parsed.has_header:
        raise NavFileRejected("no `Scheme Code;...` header line in the body")
    if parsed.truncated:
        raise NavFileRejected("the last row is incomplete; the download was cut off")
    schemes = len({row.scheme_code for row in parsed.rows})
    if schemes < floor:
        raise NavFileRejected(
            f"only {schemes} scheme(s) in the file, below the floor of {floor}"
        )


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
async def fetch_nav_all(client: Optional[httpx.AsyncClient] = None) -> str:
    """Download the AMFI NAV file as text.

    The only external call in this module, and it sends nothing but a GET for a
    public file. `www.amfiindia.com` 302s to the portal host, so redirects are
    followed. Decoded as UTF-8 with replacement rather than trusting a charset
    the server may not send: a stray byte must not fail the nightly ingest.
    """
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=60.0, follow_redirects=True)
    try:
        response = await http.get(
            AMFI_NAV_URL, headers={"User-Agent": "AlphaDesk fund-reference ingest"}
        )
        response.raise_for_status()
        return response.content.decode("utf-8", errors="replace")
    finally:
        if own_client:
            await http.aclose()


# --------------------------------------------------------------------------- #
# Ingest
# --------------------------------------------------------------------------- #
@dataclass
class IngestReport:
    """What one ingest run did, in the shape the endpoint returns."""

    rows: int = 0
    schemes: int = 0
    nav_points: int = 0
    amcs: int = 0
    categories_raw: int = 0
    categories_normalized: int = 0
    unmapped_categories: dict[str, int] = field(default_factory=dict)
    malformed_rows: int = 0
    nav_missing: int = 0
    date_missing: int = 0
    oldest_nav_date: Optional[date] = None
    newest_nav_date: Optional[date] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "schemes": self.schemes,
            "nav_points": self.nav_points,
            "amcs": self.amcs,
            "categories_raw": self.categories_raw,
            "categories_normalized": self.categories_normalized,
            "unmapped_categories": dict(self.unmapped_categories),
            "malformed_rows": self.malformed_rows,
            "nav_missing": self.nav_missing,
            "date_missing": self.date_missing,
            "oldest_nav_date": (
                self.oldest_nav_date.isoformat() if self.oldest_nav_date else None
            ),
            "newest_nav_date": (
                self.newest_nav_date.isoformat() if self.newest_nav_date else None
            ),
        }


def _chunks(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def upsert_nav_points(
    session: AsyncSession,
    points: Iterable[tuple[str, date, Decimal]],
    *,
    source: str = SOURCE_AMFI,
    now: Optional[datetime] = None,
) -> int:
    """Upsert `(scheme_code, nav_date, nav)` points; returns points written.

    One statement per batch, `ON CONFLICT (scheme_code, nav_date) DO UPDATE`:
    re-running the same input writes nothing new, and a corrected NAV replaces
    the old one instead of piling a second row beside it. The backfill script
    calls this with ``source=mfapi``; the daily ingest with ``source=amfi``.

    **AMFI is the source of record.** An ``mfapi`` write only ever updates a row
    that is itself ``mfapi``; it never replaces an AMFI value, so re-running the
    backfill after the daily ingest has started is harmless. An AMFI write
    replaces either. Non-finite and non-positive NAVs are dropped.
    """
    stamp = now or utcnow()
    deduped: dict[tuple[str, date], Decimal] = {}
    for scheme_code, nav_date, nav in points:
        checked = valid_nav(nav)
        if checked is not None:
            deduped[(scheme_code, nav_date)] = checked

    for chunk in _chunks(list(deduped.items()), _NAV_BATCH):
        statement = pg_insert(FundNav).values(
            [
                {
                    "scheme_code": scheme_code,
                    "nav_date": nav_date,
                    "nav": nav,
                    "source": source,
                    "updated_at": stamp,
                }
                for (scheme_code, nav_date), nav in chunk
            ]
        )
        statement = statement.on_conflict_do_update(
            constraint="uq_fund_nav_scheme_date",
            set_={
                "nav": statement.excluded.nav,
                "source": statement.excluded.source,
                "updated_at": statement.excluded.updated_at,
            },
            where=(FundNav.source == SOURCE_MFAPI) if source == SOURCE_MFAPI else None,
        )
        await session.execute(statement)
    return len(deduped)


async def ingest_nav_all(
    text: str,
    session: AsyncSession,
    *,
    source: str = SOURCE_AMFI,
    now: Optional[datetime] = None,
    min_schemes: Optional[int] = None,
) -> IngestReport:
    """Parse one AMFI file and upsert it into `fund_reference` + `fund_nav`.

    Idempotent: both writes are upserts keyed on the natural identity
    (`scheme_code`, and `(scheme_code, nav_date)`), so the same file twice
    leaves the same rows. Commits once at the end; the caller owns the session.

    Raises :class:`NavFileRejected`, writing nothing, when the body is not a
    whole file (see :func:`validate_nav_file`).
    """
    stamp = now or utcnow()
    parsed = parse_nav_all(text)
    validate_nav_file(text, parsed, min_schemes=min_schemes)
    report = IngestReport(
        rows=len(parsed.rows),
        malformed_rows=parsed.malformed_rows,
        nav_missing=parsed.nav_missing,
        date_missing=parsed.date_missing,
    )

    # One row per scheme: the file is a snapshot and a scheme code appears once.
    # Last-wins keeps that true even if AMFI ever repeats one.
    references: dict[str, NavRow] = {}
    navs: dict[tuple[str, date], Decimal] = {}
    for row in parsed.rows:
        references[row.scheme_code] = row
        if row.nav is not None and row.nav_date is not None:
            navs[(row.scheme_code, row.nav_date)] = row.nav

    for chunk in _chunks(list(references.values()), _REFERENCE_BATCH):
        statement = pg_insert(FundReference).values(
            [
                {
                    "scheme_code": row.scheme_code,
                    "isin_growth": row.isin_growth,
                    "isin_reinvestment": row.isin_reinvestment,
                    "scheme_name": row.scheme_name,
                    "amc": row.amc,
                    "category_raw": row.category_raw,
                    "category_normalized": row.category_normalized,
                    "plan": row.plan,
                    "option": row.option,
                    "updated_at": stamp,
                }
                for row in chunk
            ]
        )
        statement = statement.on_conflict_do_update(
            index_elements=[FundReference.scheme_code],
            set_={
                "isin_growth": statement.excluded.isin_growth,
                "isin_reinvestment": statement.excluded.isin_reinvestment,
                "scheme_name": statement.excluded.scheme_name,
                "amc": statement.excluded.amc,
                "category_raw": statement.excluded.category_raw,
                "category_normalized": statement.excluded.category_normalized,
                "plan": statement.excluded.plan,
                "option": statement.excluded.option,
                "updated_at": statement.excluded.updated_at,
            },
        )
        await session.execute(statement)

    report.nav_points = await upsert_nav_points(
        session, [(code, day, nav) for (code, day), nav in navs.items()],
        source=source, now=stamp,
    )
    await session.commit()

    # The loud unmapped path: an AMFI header we have never seen must never be
    # folded into a bucket by guesswork. It keeps its raw value, is counted in
    # the report, and is logged once per distinct header.
    unmapped: Counter = Counter()
    normalized: set[str] = set()
    for row in parsed.rows:
        if row.category_normalized is None:
            unmapped[row.category_raw] += 1
        else:
            normalized.add(row.category_normalized)
    for raw, count in sorted(unmapped.items()):
        log.error(
            "unmapped AMFI category header %r (%d scheme rows): add it to "
            "services.amfi.CATEGORY_MAP; rows keep their raw category and get "
            "no normalized one",
            raw,
            count,
        )

    report.schemes = len(references)
    report.amcs = len(parsed.amcs)
    report.categories_raw = len(parsed.category_row_counts)
    report.categories_normalized = len(normalized)
    report.unmapped_categories = dict(unmapped)
    if navs:
        report.oldest_nav_date = min(day for _, day in navs)
        report.newest_nav_date = max(day for _, day in navs)
    return report


__all__ = [
    "AMFI_NAV_URL",
    "CATEGORY_MAP",
    "IngestReport",
    "MIN_SCHEMES",
    "NavFileRejected",
    "NavRow",
    "ParsedNavFile",
    "SOURCE_AMFI",
    "SOURCE_MFAPI",
    "derive_plan_option",
    "fetch_nav_all",
    "ingest_nav_all",
    "normalize_category",
    "parse_amfi_date",
    "parse_nav_all",
    "upsert_nav_points",
    "valid_nav",
    "validate_nav_file",
]
