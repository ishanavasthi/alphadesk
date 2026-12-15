"""Allocation targets and drift maths (issue #59), against the real Postgres.

The claims pinned here are the ones that could quietly stop being true:

1. **Drift is `current − target`, per bucket**, with the band deciding only
   whether it is an alert.
2. **The band boundary is inclusive**: exactly at the band is still "within".
   A user who says "5 points" is not alerted at 5.00.
3. **A partial day is unknown, not zero.** A bucket named in `buckets_failed`
   is never alerted on -- a throttle would otherwise read as a huge negative
   drift -- and the buckets that *did* read still compare.
4. **The default band is five points** when the user set none, and a stored
   band is used when they did.
5. **A target-less bucket is reported, not dropped**: the card needs the
   current allocation to offer as a target.
6. **Replace is atomic and scoped**: a second PUT replaces the first set, an
   empty list clears it, and one user's set is never another's.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Iterator

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api import main
from db.models import AllocationTarget, SnapshotDay, SnapshotHolding, User, utcnow
from services import allocation_targets as service

USER_A = "user_2ddddddddddddddddddddddda"
USER_B = "user_2dddddddddddddddddddddddb"

DAY = date(2026, 12, 1)


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ALPHADESK_SINGLE_TENANT", raising=False)
    yield
    main.app.dependency_overrides.clear()


async def _seed_user(session: AsyncSession, user: str) -> None:
    session.add(User(id=user, created_at=utcnow()))
    await session.commit()


async def _seed_day(
    session: AsyncSession,
    user: str,
    holdings: dict[str, str],
    *,
    buckets_failed: list | None = None,
    captured_on: date = DAY,
) -> SnapshotDay:
    """One captured day: ``{asset_type: value}`` plus the partiality marker."""
    day = SnapshotDay(
        user_id=user,
        captured_on=captured_on,
        total_value=sum(Decimal(v) for v in holdings.values()) or Decimal("0"),
        buckets_failed=buckets_failed,
        captured_at=datetime(2026, 12, 1, 18, tzinfo=timezone.utc),
    )
    session.add(day)
    await session.flush()
    for asset_type, value in holdings.items():
        session.add(
            SnapshotHolding(
                snapshot_id=day.id,
                source="ind_money",
                external_id=f"{asset_type}:X",
                asset_type=asset_type,
                current_value=Decimal(value),
            )
        )
    await session.commit()
    return day


async def _targets(
    session: AsyncSession, user: str, *entries: tuple[str, str, str | None]
) -> None:
    await service.replace_targets(
        session,
        user,
        [
            service.TargetEntry(
                bucket_key=key,
                target_pct=Decimal(target),
                band_pct=None if band is None else Decimal(band),
            )
            for key, target, band in entries
        ],
    )


def _row(report: service.DriftReport, key: str) -> service.DriftBucket:
    return next(bucket for bucket in report.buckets if bucket.bucket_key == key)


# --------------------------------------------------------------------------- #
# 1-2. Drift maths and the band boundary
# --------------------------------------------------------------------------- #
async def test_drift_is_current_minus_target_and_band_decides_the_alert(
    db_session: AsyncSession,
) -> None:
    await _seed_user(db_session, USER_A)
    await _seed_day(db_session, USER_A, {"MF": "50000", "FD": "30000", "SA": "20000"})
    # MF wants 45 with a 5-point band: drift is exactly +5, inside the band.
    await _targets(db_session, USER_A, ("MF", "45", "5"), ("FD", "30", None))

    report = await service.drift_report(db_session, USER_A)
    mf = _row(report, "MF")
    assert (mf.current_pct, mf.target_pct, mf.drift_pct) == (
        Decimal("50.00"),
        Decimal("45.00"),
        Decimal("5.00"),
    )
    assert mf.status == service.WITHIN
    assert _row(report, "FD").status == service.WITHIN
    # Untargeted buckets are still reported, with no drift to state.
    sa = _row(report, "SA")
    assert (sa.status, sa.target_pct, sa.drift_pct) == (service.NO_TARGET, None, None)
    assert sa.current_pct == Decimal("20.00")


async def test_one_paisa_beyond_the_band_is_an_alert(db_session: AsyncSession) -> None:
    await _seed_user(db_session, USER_A)
    await _seed_day(db_session, USER_A, {"MF": "50000", "FD": "50000"})
    await _targets(db_session, USER_A, ("MF", "45", "4.99"))

    mf = _row(await service.drift_report(db_session, USER_A), "MF")
    assert mf.drift_pct == Decimal("5.00")
    assert mf.status == service.ALERT


async def test_the_default_band_is_five_points(db_session: AsyncSession) -> None:
    await _seed_user(db_session, USER_A)
    await _seed_day(db_session, USER_A, {"MF": "50000", "FD": "50000"})
    await _targets(db_session, USER_A, ("MF", "46", None))

    mf = _row(await service.drift_report(db_session, USER_A), "MF")
    assert mf.band_pct == service.DEFAULT_BAND_PCT
    assert mf.drift_pct == Decimal("4.00")
    assert mf.status == service.WITHIN


async def test_every_row_carries_the_unattributed_cause(
    db_session: AsyncSession,
) -> None:
    """No row ever guesses why it drifted -- flow attribution is B1's, not ours."""
    await _seed_user(db_session, USER_A)
    await _seed_day(db_session, USER_A, {"MF": "90000", "FD": "10000"})
    await _targets(db_session, USER_A, ("MF", "40", None))

    report = await service.drift_report(db_session, USER_A)
    assert {bucket.cause for bucket in report.buckets} == {service.CAUSE_UNATTRIBUTED}
    assert _row(report, "MF").status == service.ALERT
    assert "flow-aware net worth" in service.ATTRIBUTION_NOTE


# --------------------------------------------------------------------------- #
# 3. Partial days
# --------------------------------------------------------------------------- #
async def test_partial_day_reports_a_failed_bucket_unknown_and_never_alerts(
    db_session: AsyncSession,
) -> None:
    await _seed_user(db_session, USER_A)
    await _seed_day(
        db_session,
        USER_A,
        {"MF": "100000", "SA": "50000"},
        buckets_failed=[{"asset_type": "FD", "reason": "throttled"}],
    )
    # A naive 0% reading would make FD drift -30 and alert. It must not.
    await _targets(db_session, USER_A, ("FD", "30", None), ("MF", "60", None))

    report = await service.drift_report(db_session, USER_A)
    fd = _row(report, "FD")
    assert (fd.status, fd.current_pct, fd.drift_pct) == (service.UNKNOWN, None, None)
    assert fd.partial_reason == "throttled"
    # The buckets that did read still compare: MF is 66.67% against 60.
    mf = _row(report, "MF")
    assert (mf.status, mf.current_pct) == (service.ALERT, Decimal("66.67"))
    assert report.partial == ({"asset_type": "FD", "reason": "throttled"},)


async def test_a_complete_day_leaves_no_partial_marker(db_session: AsyncSession) -> None:
    await _seed_user(db_session, USER_A)
    await _seed_day(db_session, USER_A, {"MF": "100"})
    report = await service.drift_report(db_session, USER_A)
    assert report.partial == ()
    assert _row(report, "MF").partial_reason is None


# --------------------------------------------------------------------------- #
# 4. No snapshot, and exclusions
# --------------------------------------------------------------------------- #
async def test_no_snapshot_is_an_honest_empty_with_a_note(
    db_session: AsyncSession,
) -> None:
    await _seed_user(db_session, USER_A)
    await _targets(db_session, USER_A, ("MF", "40", None))

    report = await service.drift_report(db_session, USER_A)
    assert report.as_of is None
    assert report.note and "first capture" in report.note
    mf = _row(report, "MF")
    assert (mf.status, mf.current_pct, mf.partial_reason) == (
        service.UNKNOWN,
        None,
        "no_snapshot",
    )


async def test_an_excluded_holding_leaves_the_share(db_session: AsyncSession) -> None:
    from db.models import HoldingExclusion

    await _seed_user(db_session, USER_A)
    await _seed_day(db_session, USER_A, {"MF": "60000", "FD": "40000"})
    db_session.add(
        HoldingExclusion(
            user_id=USER_A,
            source="ind_money",
            external_id="FD:X",
            asset_type="FD",
            created_at=utcnow(),
        )
    )
    await db_session.commit()
    await _targets(db_session, USER_A, ("MF", "50", None))

    report = await service.drift_report(db_session, USER_A)
    # FD is excluded, so the readable portfolio is the MF 60,000 alone.
    assert _row(report, "MF").current_pct == Decimal("100.00")
    assert "FD" not in {bucket.bucket_key for bucket in report.buckets}


# --------------------------------------------------------------------------- #
# 5. Replace semantics
# --------------------------------------------------------------------------- #
async def test_put_replaces_the_whole_set_and_empty_clears_it(
    db_session: AsyncSession,
) -> None:
    await _seed_user(db_session, USER_A)
    await _targets(db_session, USER_A, ("MF", "40", "3"), ("FD", "20", None))
    stored = await service.list_targets(db_session, USER_A)
    assert [(r.bucket_key, str(r.target_pct), r.band_pct) for r in stored] == [
        ("FD", "20.00", None),
        ("MF", "40.00", Decimal("3.00")),
    ]

    await _targets(db_session, USER_A, ("SA", "10", None))
    stored = await service.list_targets(db_session, USER_A)
    assert [r.bucket_key for r in stored] == ["SA"]

    await service.replace_targets(db_session, USER_A, [])
    assert await service.list_targets(db_session, USER_A) == []


async def test_a_duplicate_bucket_rolls_back_to_the_previous_set(
    db_session: AsyncSession,
) -> None:
    """Atomic or nothing: a bad write must not leave half a set behind."""
    await _seed_user(db_session, USER_A)
    await _targets(db_session, USER_A, ("MF", "40", None))

    with pytest.raises(IntegrityError):
        await service.replace_targets(
            db_session,
            USER_A,
            [
                service.TargetEntry("FD", Decimal("10")),
                service.TargetEntry("FD", Decimal("20")),
            ],
        )
    stored = await service.list_targets(db_session, USER_A)
    assert [(r.bucket_key, str(r.target_pct)) for r in stored] == [("MF", "40.00")]


async def test_targets_are_scoped_to_their_user(db_session: AsyncSession) -> None:
    await _seed_user(db_session, USER_A)
    await _seed_user(db_session, USER_B)
    await _targets(db_session, USER_A, ("MF", "40", None))
    await _targets(db_session, USER_B, ("FD", "10", None))

    assert [r.bucket_key for r in await service.list_targets(db_session, USER_A)] == ["MF"]
    assert [r.bucket_key for r in await service.list_targets(db_session, USER_B)] == ["FD"]

    # And deleting a user takes only their own rows.
    await db_session.execute(User.__table__.delete().where(User.id == USER_A))
    await db_session.commit()
    count = await db_session.scalar(
        select(func.count()).select_from(AllocationTarget).where(
            AllocationTarget.user_id == USER_A
        )
    )
    assert count == 0
    assert len(await service.list_targets(db_session, USER_B)) == 1


# --------------------------------------------------------------------------- #
# 6. Rounding
# --------------------------------------------------------------------------- #
async def test_percentages_round_once_to_two_decimals(db_session: AsyncSession) -> None:
    await _seed_user(db_session, USER_A)
    # 1/3 and 2/3: the classic repeating split.
    await _seed_day(db_session, USER_A, {"MF": "1", "FD": "2"})
    report = await service.drift_report(db_session, USER_A)
    assert _row(report, "MF").current_pct == Decimal("33.33")
    assert _row(report, "FD").current_pct == Decimal("66.67")
