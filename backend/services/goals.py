"""The corpus a goal is measured against, read from the snapshot history.

A goal needs exactly one measured number that history can supply: the latest
captured total. Everything else in the answer is arithmetic on the reader's own
statement (``portfolio/goals.py``). So this module is deliberately small, and
its whole job is to read that one number **honestly**:

- the latest day wins, whatever its date, and the response always carries that
  date — a stale corpus is labelled stale, never quietly treated as today's;
- a day captured with unreadable buckets (``snapshot_days.buckets_failed``) is
  still used (the total is the source's own headline figure) but is flagged
  partial, because the total may be understated;
- gaps are counted, not filled. Nothing here interpolates or infers a growth
  rate from history: the source is point-in-time and a missing day is simply
  unknown.

No source call is made and no holding is re-valued. The exclusions and manual
deposits overlays other read paths apply are deliberately not applied here:
this is the captured total as captured, one figure with one date.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import SnapshotDay
from portfolio.goals import (
    STATUS_UNKNOWN,
    GoalPlan,
    plan_goal,
)


@dataclass(frozen=True)
class CorpusReading:
    """The latest captured total, plus what is and is not known about it."""

    value: Optional[Decimal]
    as_of: Optional[date]
    history_days: int
    first_captured_on: Optional[date]
    #: Captured days are fewer than the calendar span they sit in.
    has_gaps: bool
    #: Days between the latest capture and today. ``None`` with no history.
    age_days: Optional[int]
    #: The latest day had buckets it could not read.
    partial: bool
    buckets_failed: tuple[dict[str, Any], ...]
    note: Optional[str]


@dataclass(frozen=True)
class GoalReport:
    """What ``POST /portfolio/goal`` serializes: a reading and a plan."""

    corpus: CorpusReading
    plan: Optional[GoalPlan]
    status: str
    note: Optional[str]


async def latest_corpus(
    session: AsyncSession, user_id: str, *, today: date
) -> CorpusReading:
    """The user's latest snapshot total, with its date and its caveats."""
    latest = (
        await session.execute(
            select(SnapshotDay)
            .where(SnapshotDay.user_id == user_id)
            .order_by(SnapshotDay.captured_on.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is None:
        return CorpusReading(
            value=None,
            as_of=None,
            history_days=0,
            first_captured_on=None,
            has_gaps=False,
            age_days=None,
            partial=False,
            buckets_failed=(),
            note=(
                "No daily snapshot has been captured yet, so there is no corpus "
                "to measure the goal against. The first snapshot starts it."
            ),
        )

    history_days = int(
        await session.scalar(
            select(func.count())
            .select_from(SnapshotDay)
            .where(SnapshotDay.user_id == user_id)
        )
        or 0
    )
    first_captured_on = await session.scalar(
        select(func.min(SnapshotDay.captured_on)).where(
            SnapshotDay.user_id == user_id
        )
    )
    span_days = (
        (latest.captured_on - first_captured_on).days + 1
        if first_captured_on is not None
        else history_days
    )
    has_gaps = history_days < span_days
    age_days = max(0, (today - latest.captured_on).days)
    buckets_failed = tuple(latest.buckets_failed or [])
    partial = bool(buckets_failed)

    notes: list[str] = []
    if history_days == 1:
        notes.append(
            "Only one day has been captured so far, so the corpus is a single "
            "reading with no history behind it."
        )
    elif has_gaps:
        notes.append(
            f"History has gaps: {history_days} days captured across a "
            f"{span_days}-day span, so the days in between are unknown and are "
            "not filled in."
        )
    if partial:
        names = ", ".join(str(f.get("asset_type")) for f in buckets_failed)
        notes.append(
            f"The latest snapshot is partial: {len(buckets_failed)} bucket(s) "
            f"could not be read that day ({names}), so its total may be understated."
        )
    if age_days > 1:
        notes.append(
            f"The latest snapshot is {age_days} days old; the corpus may have "
            "moved since."
        )

    return CorpusReading(
        value=latest.total_value,
        as_of=latest.captured_on,
        history_days=history_days,
        first_captured_on=first_captured_on,
        has_gaps=has_gaps,
        age_days=age_days,
        partial=partial,
        buckets_failed=buckets_failed,
        note=" ".join(notes) or None,
    )


async def goal_report(
    session: AsyncSession,
    user_id: str,
    *,
    target: Decimal,
    target_year: int,
    today: date,
    cagr_pct: Decimal = Decimal(0),
    monthly_contribution: Optional[Decimal] = None,
) -> GoalReport:
    """Read the corpus, then measure the goal against it.

    With no history there is no corpus, so there is no plan: status is
    ``unknown`` and every derived figure is left out rather than computed from
    an invented zero.
    """
    reading = await latest_corpus(session, user_id, today=today)
    if reading.value is None:
        return GoalReport(
            corpus=reading, plan=None, status=STATUS_UNKNOWN, note=reading.note
        )

    plan = plan_goal(
        target=target,
        target_year=target_year,
        corpus=reading.value,
        today=today,
        cagr_pct=cagr_pct,
        monthly_contribution=monthly_contribution,
    )
    note = " ".join(n for n in (reading.note, plan.note) if n) or None
    return GoalReport(corpus=reading, plan=plan, status=plan.status, note=note)


__all__ = ["CorpusReading", "GoalReport", "goal_report", "latest_corpus"]
