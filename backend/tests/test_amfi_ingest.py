"""AMFI fund reference ingest (issue #43, card B4).

Three groups:

- **parsing**, pure and offline against a real-format fixture captured from the
  live NAVAll.txt (CRLF, curly apostrophes, eight columns, stale dead-scheme
  dates) — no network after that capture;
- **normalization**, the documented dirty category vocabulary;
- **ingest**, against the real migrated test database: idempotent upsert, a
  corrected NAV replacing rather than duplicating, and the tables surviving a
  user deletion because they are cross-user market data.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text

from db.models import FundNav, FundReference, User
from services.amfi import (
    CATEGORY_MAP,
    ingest_nav_all,
    normalize_category,
    parse_amfi_date,
    parse_nav_all,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "amfi" / "NAVAll_sample.txt"


def fixture_text() -> str:
    return FIXTURE.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# Parsing a real-format file
# --------------------------------------------------------------------------- #
def test_fixture_is_the_real_format_not_a_hand_typed_ideal() -> None:
    """Guards the fixture itself: CRLF, UTF-8, AMFI's own header."""
    raw = FIXTURE.read_bytes()
    assert b"\r\n" in raw
    assert "Scheme Code;".encode() in raw
    assert "\u2019".encode() in raw  # the curly apostrophe in a section header


def test_parses_real_format_rows() -> None:
    parsed = parse_nav_all(fixture_text())

    assert len(parsed.rows) == 37
    assert parsed.malformed_rows == 0
    assert "Axis Mutual Fund" in parsed.amcs
    assert "ICICI Prudential Mutual Fund" in parsed.amcs

    row = next(r for r in parsed.rows if r.scheme_code == "120389")
    assert row.scheme_name == "Axis Liquid Fund"
    assert row.amc == "Axis Mutual Fund"
    assert row.category_raw == "Debt Scheme - Liquid Fund"
    assert row.category_normalized == "Debt Scheme - Liquid Fund"
    assert row.isin_growth == "INF846K01CX4"
    assert row.isin_reinvestment is None  # AMFI's "-"
    assert row.plan == "Direct"
    assert row.option == "Growth"
    assert row.nav == Decimal("3212.5860")


def test_rows_keep_their_own_date_never_the_file_date() -> None:
    """A dead scheme's stale date must survive: 128954 is from May 2020.

    Every other row in the same captured file is 15-Dec-2026. If the ingest
    ever dated rows from the run/file instead, the dead scheme's five-year-old
    NAV would render as today's.
    """
    parsed = parse_nav_all(fixture_text())
    dead = next(r for r in parsed.rows if r.scheme_code == "128954")
    live = next(r for r in parsed.rows if r.scheme_code == "120389")

    assert dead.scheme_name == "Axis Liquid Fund"
    assert dead.option == "Bonus"
    assert dead.nav_date == date(2020, 5, 5)
    assert live.nav_date == date(2026, 12, 15)
    assert dead.nav_date != live.nav_date


def test_a_blank_plan_cell_is_not_invented_from_a_word_in_the_fund_name() -> None:
    """'UTI - Regular Saving Fund' is a name, not a Regular plan.

    The captured rows with empty Plan/Option cells are legacy schemes; the name
    fallback matches the phrase "Regular Plan", not the bare word "Regular".
    """
    parsed = parse_nav_all(fixture_text())
    legacy = next(r for r in parsed.rows if r.scheme_code == "130947")
    assert legacy.scheme_name == "ICICI Prudential Corporate Bond Fund"
    assert legacy.plan is None
    assert legacy.option is None


def test_six_column_legacy_layout_still_parses() -> None:
    """The card documented six columns; the live file grew Plan/Option.

    The parser reads positions from the header, so the old layout must keep
    working (plan/option then come from the scheme name).
    """
    legacy = (
        "Scheme Code;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;"
        "Scheme Name;Net Asset Value;Date\n"
        "Open Ended Schemes(Debt Scheme - Liquid Fund)\n"
        "Axis Mutual Fund\n"
        "120389;INF846K01CX4;-;Axis Liquid Fund - Direct Plan - Growth;3212.5860;15-Dec-2026\n"
    )
    parsed = parse_nav_all(legacy)
    assert len(parsed.rows) == 1
    row = parsed.rows[0]
    assert row.plan == "Direct"
    assert row.option == "Growth"
    assert row.nav == Decimal("3212.5860")
    assert row.nav_date == date(2026, 12, 15)


def test_amfi_date_parsing_is_locale_independent_and_strict() -> None:
    assert parse_amfi_date("15-Dec-2026") == date(2026, 12, 15)
    assert parse_amfi_date(" 05-May-2020 ") == date(2020, 5, 5)
    assert parse_amfi_date("31-Feb-2026") is None
    assert parse_amfi_date("not-a-date") is None
    assert parse_amfi_date("") is None


# --------------------------------------------------------------------------- #
# The dirty category vocabulary
# --------------------------------------------------------------------------- #
def test_the_documented_duplicates_collapse_onto_one_bucket() -> None:
    assert {
        normalize_category("Equity Scheme - Contra Fund"),
        normalize_category("Equity Schemes - Contra Fund"),
    } == {"Equity Scheme - Contra Fund"}

    assert {
        normalize_category("Equity Scheme - Sectoral/ Thematic"),
        normalize_category("Equity Schemes - Sectoral Fund"),
        normalize_category("Equity Schemes - Thematic Fund"),
    } == {"Equity Scheme - Sectoral/Thematic Fund"}

    assert {
        normalize_category("ELSS"),
        normalize_category("Equity Scheme - ELSS"),
        normalize_category("Equity Schemes - ELSS- Tax Saver Fund"),
    } == {"Equity Scheme - ELSS"}


def test_fixture_rows_from_split_headers_share_one_bucket() -> None:
    """The same claim, on rows that really came from the file."""
    parsed = parse_nav_all(fixture_text())
    normalized_by_raw: dict[str, set[str | None]] = {}
    for row in parsed.rows:
        normalized_by_raw.setdefault(row.category_raw, set()).add(
            row.category_normalized
        )
    contra = {
        frozenset(v)
        for raw, v in normalized_by_raw.items()
        if raw in ("Equity Scheme - Contra Fund", "Equity Schemes - Contra Fund")
    }
    assert contra == {frozenset({"Equity Scheme - Contra Fund"})}

    elss = {
        frozenset(v)
        for raw, v in normalized_by_raw.items()
        if raw in ("Equity Scheme - ELSS", "Equity Schemes - ELSS- Tax Saver Fund")
    }
    assert elss == {frozenset({"Equity Scheme - ELSS"})}


def test_map_keys_are_in_lookup_form() -> None:
    """Keys must be exactly what `normalize_category` looks up.

    It collapses whitespace and straightens curly apostrophes before the
    lookup, so a key with a double space or a curly apostrophe could never
    match and would turn a mapped header into a false "unmapped" ERROR.
    """
    for raw in CATEGORY_MAP:
        assert raw == " ".join(raw.split()), repr(raw)
        assert "\u2019" not in raw, repr(raw)


def test_unknown_header_is_never_guessed() -> None:
    assert normalize_category("Equity Scheme - Brand New Fund Type") is None
    assert normalize_category(None) is None


# --------------------------------------------------------------------------- #
# Ingest against the real migrated database
# --------------------------------------------------------------------------- #
async def _counts(session: Any) -> dict[str, int]:
    return {
        "fund_reference": int(
            (await session.execute(select(func.count()).select_from(FundReference))).scalar_one()
        ),
        "fund_nav": int(
            (await session.execute(select(func.count()).select_from(FundNav))).scalar_one()
        ),
    }


async def test_ingest_is_idempotent_upsert_no_duplicates(db_session: Any) -> None:
    text_body = fixture_text()

    first = await ingest_nav_all(text_body, db_session)
    after_first = await _counts(db_session)
    assert first.schemes == len({r.scheme_code for r in parse_nav_all(text_body).rows})
    assert first.nav_points > 0
    assert after_first == {"fund_reference": first.schemes, "fund_nav": first.nav_points}

    second = await ingest_nav_all(text_body, db_session)
    after_second = await _counts(db_session)

    assert after_second == after_first  # no new rows...
    assert second.schemes == first.schemes  # ...but the same work is reported
    # ...and no scheme has two NAV rows for one date.
    duplicates = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM ("
                " SELECT scheme_code, nav_date FROM fund_nav"
                " GROUP BY scheme_code, nav_date HAVING count(*) > 1"
                ") AS d"
            )
        )
    ).scalar_one()
    assert duplicates == 0


async def test_reingest_updates_a_corrected_nav_in_place(db_session: Any) -> None:
    text_body = fixture_text()
    await ingest_nav_all(text_body, db_session)

    corrected = text_body.replace("3212.5860", "3212.9999")
    await ingest_nav_all(corrected, db_session)

    rows = (
        await db_session.execute(
            select(FundNav).where(
                FundNav.scheme_code == "120389",
                FundNav.nav_date == date(2026, 12, 15),
            )
        )
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].nav == Decimal("3212.9999")
    assert rows[0].source == "amfi"


async def test_unmapped_category_is_loud_and_keeps_the_raw_header(
    db_session: Any, caplog: pytest.LogCaptureFixture
) -> None:
    body = (
        "Scheme Code;ISIN Div Payout/ISIN Growth;ISIN Div Reinvestment;"
        "Scheme Name;Plan;Option;Net Asset Value;Date\n"
        "Open Ended Schemes(Equity Scheme - Brand New Fund Type)\n"
        "Axis Mutual Fund\n"
        "999001;INF000000001;-;Axis New Fund;Direct Plan;Growth;10.0000;15-Dec-2026\n"
    )
    with caplog.at_level(logging.ERROR, logger="services.amfi"):
        report = await ingest_nav_all(body, db_session)

    assert report.unmapped_categories == {"Equity Scheme - Brand New Fund Type": 1}
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("Brand New Fund Type" in r.getMessage() for r in errors)

    row = (
        await db_session.execute(
            select(FundReference).where(FundReference.scheme_code == "999001")
        )
    ).scalar_one()
    assert row.category_raw == "Equity Scheme - Brand New Fund Type"
    assert row.category_normalized is None


async def test_fund_tables_are_cross_user_and_survive_a_user_deletion(
    db_session: Any,
) -> None:
    """The deliberate exception to the cascade, pinned twice.

    No `user_id` and no FK into `users` on either table, and a real raw
    `DELETE FROM users` leaves their rows untouched: one person's erasure must
    not delete the fund universe everyone else is grouped against.
    """
    for model in (FundReference, FundNav):
        assert "user_id" not in model.__table__.columns
        targets = {
            fk.target_fullname
            for column in model.__table__.columns
            for fk in column.foreign_keys
        }
        assert not any(target.startswith("users.") for target in targets), targets

    await ingest_nav_all(fixture_text(), db_session)
    before = await _counts(db_session)

    db_session.add(
        User(
            id="user_market_data",
            email="x@example.com",
            created_at=datetime.now(timezone.utc),
        )
    )
    await db_session.commit()
    await db_session.execute(delete(User).where(User.id == "user_market_data"))
    await db_session.commit()

    assert await _counts(db_session) == before
    assert before["fund_reference"] > 0 and before["fund_nav"] > 0
