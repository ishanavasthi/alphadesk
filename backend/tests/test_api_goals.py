"""Goal tracking (issue #58) — the corpus read and the HTTP surface.

Two halves, and the split matters:

- the **service** tests build snapshot days by hand against the real migrated
  database, because every honesty rule this feature has is a rule about what is
  said about the history: the latest total and its date, a partial day named,
  gaps counted rather than filled;
- the **route** tests drive the ASGI app, because the contract the frontend
  codes against includes the identity gate and the no-database degradation,
  neither of which is visible from the service.

The goal arithmetic itself is pinned in `test_goals.py`.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, AsyncIterator, Optional

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from api.main import app
from db.models import SnapshotDay, SnapshotHolding, utcnow
from portfolio.goals import (
    LABEL,
    STATUS_REACHED,
    STATUS_SHORT,
    STATUS_UNKNOWN,
    goal_months,
    required_monthly,
)
from services import exclusions, manual_fd, manual_investment
from services import goals as goal_svc
from services import snapshots as svc
from services.manual_fd import today_ist

USER = "goal-user"
TODAY = date(2026, 12, 16)
DAY_OLD = date(2026, 12, 1)
DAY_LATEST = date(2026, 12, 10)


async def _day(
    session: AsyncSession,
    captured_on: date,
    *,
    user_id: str = USER,
    total: str = "1000",
    buckets_failed: Optional[list[dict[str, str]]] = None,
) -> int:
    await session.execute(
        text("INSERT INTO users (id, created_at) VALUES (:i, :t) ON CONFLICT DO NOTHING"),
        {"i": user_id, "t": utcnow()},
    )
    row = SnapshotDay(
        user_id=user_id,
        captured_on=captured_on,
        total_value=Decimal(total),
        usd_inr_rate=None,
        buckets_failed=buckets_failed,
        captured_at=datetime(
            captured_on.year, captured_on.month, captured_on.day, 18, 15, tzinfo=timezone.utc
        ),
    )
    session.add(row)
    await session.flush()
    assert row.id is not None
    return row.id


# --------------------------------------------------------------------------- #
# The service
# --------------------------------------------------------------------------- #
async def test_no_history_means_no_corpus_and_no_plan(db_session: AsyncSession) -> None:
    reading = await goal_svc.latest_corpus(db_session, USER, today=TODAY)
    assert reading.value is None
    assert reading.as_of is None
    assert reading.history_days == 0
    assert "No daily snapshot" in (reading.note or "")

    report = await goal_svc.goal_report(
        db_session, USER, target=Decimal("1000000"), target_year=2036, today=TODAY
    )
    assert report.status == STATUS_UNKNOWN
    assert report.plan is None
    assert report.note == reading.note


async def test_latest_snapshot_is_the_corpus_and_its_date_is_carried(
    db_session: AsyncSession,
) -> None:
    await _day(db_session, DAY_OLD, total="900")
    await _day(db_session, DAY_LATEST, total="1000")
    await db_session.commit()

    reading = await goal_svc.latest_corpus(db_session, USER, today=TODAY)
    assert reading.value == Decimal("1000.00")
    assert reading.as_of == DAY_LATEST
    assert reading.first_captured_on == DAY_OLD
    assert reading.history_days == 2
    # Two captures across ten days: the days between are unknown, and said so.
    assert reading.has_gaps is True
    assert "gaps" in (reading.note or "")
    assert "not filled in" in (reading.note or "")


async def test_a_partial_latest_day_is_skipped_for_the_latest_complete_one(
    db_session: AsyncSession,
) -> None:
    await _day(db_session, DAY_OLD, total="900")
    await _day(
        db_session,
        DAY_LATEST,
        total="600",
        buckets_failed=[{"asset_type": "MF", "reason": "throttled"}],
    )
    await db_session.commit()

    reading = await goal_svc.latest_corpus(db_session, USER, today=TODAY)
    # The partial day's total is understated, so the corpus is the complete day's…
    assert reading.value == Decimal("900.00")
    assert reading.as_of == DAY_OLD
    # …and the skip is named, with exactly the buckets that failed.
    assert reading.partial is True
    assert reading.skipped_partial_on == DAY_LATEST
    assert reading.buckets_failed == ({"asset_type": "MF", "reason": "throttled"},)
    assert "partial" in (reading.note or "")
    assert "MF" in (reading.note or "")
    assert "latest complete day" in (reading.note or "")


async def test_only_partial_days_means_no_corpus(db_session: AsyncSession) -> None:
    await _day(
        db_session,
        DAY_LATEST,
        total="600",
        buckets_failed=[{"asset_type": "MF", "reason": "throttled"}],
    )
    await db_session.commit()

    reading = await goal_svc.latest_corpus(db_session, USER, today=TODAY)
    assert reading.value is None
    assert reading.partial is True
    assert reading.history_days == 1
    assert "No captured day is complete" in (reading.note or "")
    report = await goal_svc.goal_report(
        db_session, USER, target=Decimal("10000"), target_year=2036, today=TODAY
    )
    assert report.status == STATUS_UNKNOWN
    assert report.plan is None


async def test_corpus_is_adjusted_like_the_dashboard(db_session: AsyncSession) -> None:
    """Excluded holdings off, manual FDs and investments on: the projection card's figure.

    The same overlays `history_points` draws the net-worth line with, so the
    goal's corpus equals the history line's last complete point.
    """
    day_id = await _day(db_session, DAY_LATEST, total="100000")
    db_session.add(
        SnapshotHolding(
            snapshot_id=day_id,
            source="ind_money",
            external_id="EQUITY:INFY",
            asset_type="EQUITY",
            current_value=Decimal("30000"),
        )
    )
    await db_session.commit()
    await exclusions.exclude(
        db_session,
        USER,
        source="ind_money",
        external_id="EQUITY:INFY",
        asset_type="EQUITY",
    )
    fd = await manual_fd.create_fd(
        db_session,
        USER,
        label="Bank FD",
        principal=Decimal("50000"),
        rate_pct=Decimal("7"),
        compounding="quarterly",
        start_date=date(2026, 1, 1),
        maturity_date=date(2028, 1, 1),
    )
    fd_value = manual_fd.value_row(fd, DAY_LATEST).current_value
    # A manual investment (#55) valued on or before the day rides it too,
    # as it does on the dashboard's headline figure.
    await manual_investment.create_investment(
        db_session,
        USER,
        kind="gold",
        label="Sovereign gold",
        invested_amount=None,
        current_value=Decimal("12000"),
        valued_on=DAY_LATEST,
    )

    reading = await goal_svc.latest_corpus(db_session, USER, today=TODAY)
    assert reading.value == (
        Decimal("100000") - Decimal("30000") + fd_value + Decimal("12000")
    )

    history = await svc.history_points(
        db_session,
        USER,
        days=90,
        now=datetime(TODAY.year, TODAY.month, TODAY.day, 12, tzinfo=timezone.utc),
    )
    assert history[-1].total_value == reading.value


async def test_a_stale_corpus_is_labelled_with_its_age(db_session: AsyncSession) -> None:
    await _day(db_session, DAY_LATEST, total="1000")
    await db_session.commit()

    reading = await goal_svc.latest_corpus(db_session, USER, today=TODAY)
    assert reading.age_days == 6
    assert "6 days old" in (reading.note or "")


async def test_a_single_day_says_it_is_a_single_reading(
    db_session: AsyncSession,
) -> None:
    await _day(db_session, DAY_LATEST, total="1000")
    await db_session.commit()

    reading = await goal_svc.latest_corpus(db_session, USER, today=TODAY)
    assert reading.history_days == 1
    assert reading.has_gaps is False
    assert "single reading" in (reading.note or "")


async def test_the_plan_is_measured_against_the_latest_total(
    db_session: AsyncSession,
) -> None:
    await _day(db_session, DAY_OLD, total="500")
    await _day(db_session, DAY_LATEST, total="1000")
    await db_session.commit()

    report = await goal_svc.goal_report(
        db_session,
        USER,
        target=Decimal("10000"),
        target_year=TODAY.year + 10,
        today=TODAY,
        monthly_contribution=Decimal("50"),
    )
    assert report.plan is not None
    # The engine's own answer for the latest corpus, not the older day's.
    assert report.plan.corpus == Decimal("1000.00")
    assert report.plan.required_monthly == required_monthly(
        Decimal("10000"), Decimal("1000"), Decimal("0"), goal_months(TODAY.year + 10, TODAY)
    )
    assert report.status == report.plan.status


# --------------------------------------------------------------------------- #
# The route
# --------------------------------------------------------------------------- #
@pytest_asyncio.fixture
async def api(test_database_url: str, monkeypatch: pytest.MonkeyPatch):
    """An ASGI client whose sessions live in this test's loop."""
    monkeypatch.setenv("DATABASE_URL", test_database_url)
    monkeypatch.delenv("ALPHADESK_SINGLE_TENANT", raising=False)
    engine = create_async_engine(test_database_url)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _session() -> AsyncIterator[Any]:
        async with maker() as session:
            yield session

    app.dependency_overrides[svc.optional_session] = _session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield client, maker
    finally:
        app.dependency_overrides.clear()
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "TRUNCATE users, snapshot_days RESTART IDENTITY CASCADE"
                )
            )
        await engine.dispose()


def _body(**patch: Any) -> dict[str, Any]:
    return {
        "target_amount": "1000000",
        "target_year": today_ist().year + 10,
        "monthly_contribution": "5000",
        **patch,
    }


async def test_goal_requires_an_identity(api: Any) -> None:
    client, _ = api
    assert (await client.post("/portfolio/goal", json=_body())).status_code == 401


async def test_goal_returns_the_contract_shape(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, maker = api
    async with maker() as session:
        await _day(session, DAY_LATEST, user_id="local", total="1000")
        await session.commit()

    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")
    response = await client.post("/portfolio/goal", json=_body())
    assert response.status_code == 200
    body = response.json()

    assert body["basis"] == "arithmetic"
    assert body["label"] == LABEL
    assert "not a forecast" in body["label"]
    assert body["currency"] == "INR"
    assert body["goal"] == {
        "target_amount": "1000000",
        "target_year": today_ist().year + 10,
        "years": 10,
        "months": goal_months(today_ist().year + 10, today_ist()),
    }
    assert body["corpus"]["value"] == "1000.00"
    assert body["corpus"]["as_of"] == DAY_LATEST.isoformat()
    assert body["corpus"]["source"] == "latest_complete_snapshot"
    assert body["corpus"]["skipped_partial_on"] is None
    assert body["corpus"]["partial"] is False
    assert body["corpus"]["buckets_failed"] == []
    assert isinstance(body["required_monthly"], str)
    assert isinstance(body["progress_pct"], str)
    assert body["run_rate_pct"] is not None
    # ₹5,000 a month does not close a ₹10,00,000 target in ten years.
    assert body["status"] == STATUS_SHORT
    assert body["note"]


async def test_goal_reaches_when_the_corpus_covers_it(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, maker = api
    async with maker() as session:
        await _day(session, DAY_LATEST, user_id="local", total="2000000")
        await session.commit()

    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")
    body = (await client.post("/portfolio/goal", json=_body())).json()
    assert body["status"] == STATUS_REACHED
    assert body["required_monthly"] == "0.00"
    assert body["run_rate_pct"] is None


async def test_goal_with_no_history_is_unknown_not_planned(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = api
    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")
    response = await client.post("/portfolio/goal", json=_body())
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == STATUS_UNKNOWN
    assert body["corpus"]["value"] is None
    assert body["required_monthly"] is None
    assert body["run_rate_pct"] is None
    assert body["projected_value"] is None
    assert "No daily snapshot" in body["note"]


async def test_goal_without_a_database_is_200_with_a_note(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = api

    async def _no_session() -> AsyncIterator[None]:
        yield None

    app.dependency_overrides[svc.optional_session] = _no_session
    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")
    response = await client.post("/portfolio/goal", json=_body())
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == STATUS_UNKNOWN
    assert body["corpus"]["value"] is None
    assert "No database" in body["note"]


async def test_largest_target_still_answers(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, maker = api
    async with maker() as session:
        await _day(session, DAY_LATEST, user_id="local", total="1000")
        await session.commit()
    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")
    response = await client.post(
        "/portfolio/goal",
        json=_body(target_amount="1000000000000", target_year=today_ist().year + 1),
    )
    assert response.status_code == 200
    assert response.json()["required_monthly"] is not None


async def test_goal_in_a_past_year_is_422(
    api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = api
    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")
    response = await client.post(
        "/portfolio/goal", json=_body(target_year=today_ist().year - 1)
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_goal"


@pytest.mark.parametrize(
    "patch",
    [
        {"target_amount": "-1"},
        {"monthly_contribution": "-1"},
        {"cagr_pct": "-100"},
        # The schema's floor is the arithmetic's, so this is a 422, not a 500.
        {"cagr_pct": "-99.5"},
        # A huge target or contribution is bounded, not an overflow.
        {"target_amount": "1e30"},
        {"target_amount": "1000000000000.01"},
        {"monthly_contribution": "1e30"},
        {"target_year": "not-a-year"},
        {"target": "1000"},  # extra="forbid": a typo is a 422, not a silent default
    ],
)
async def test_out_of_range_goal_fields_are_422(
    api: Any, monkeypatch: pytest.MonkeyPatch, patch: dict
) -> None:
    client, _ = api
    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")
    response = await client.post("/portfolio/goal", json=_body(**patch))
    assert response.status_code == 422
