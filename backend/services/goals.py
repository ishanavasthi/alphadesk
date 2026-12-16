"""The corpus a goal is measured against, read from the snapshot history.

A goal needs exactly one measured number that history can supply: the latest
captured total. Everything else in the answer is arithmetic on the reader's own
statement (``portfolio/goals.py``). So this module is deliberately small, and
its whole job is to read that one number **honestly**:

- the latest **complete** day wins, whatever its date, and the response always
  carries that date — a stale corpus is labelled stale, never quietly treated
  as today's;
- a day captured with unreadable buckets (``snapshot_days.buckets_failed``) is
  skipped, because its total is understated by what could not be read; the
  skip is named in ``note``;
- gaps are counted, not filled. Nothing here interpolates or infers a growth
  rate from history: the source is point-in-time and a missing day is simply
  unknown.

No source call is made and no holding is re-valued. The captured total gets
the same two overlays the history line applies (excluded holdings off, manual
fixed deposits on, each valued for that day), so the goal starts from the same
figure the dashboard's other cards do.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import SnapshotDay
from services.snapshots import HistoryPoint, adjusted_points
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
    #: The latest captured day had buckets it could not read, so it was
    #: skipped and the corpus is from the latest complete day (``as_of``).
    partial: bool
    #: The skipped day's failed buckets; empty when nothing was skipped.
    buckets_failed: tuple[dict[str, Any], ...]
    skipped_partial_on: Optional[date]
    note: Optional[str]


@dataclass(frozen=True)
class GoalReport:
    """What ``POST /portfolio/goal`` serializes: a reading and a plan."""

    corpus: CorpusReading
    plan: Optional[GoalPlan]
    status: str
    note: Optional[str]


def _no_corpus(note: str, **known: Any) -> CorpusReading:
    fields: dict[str, Any] = dict(
        value=None,
        as_of=None,
        history_days=0,
        first_captured_on=None,
        has_gaps=False,
        age_days=None,
        partial=False,
        buckets_failed=(),
        skipped_partial_on=None,
        note=note,
    )
    fields.update(known)
    return CorpusReading(**fields)


async def latest_corpus(
    session: AsyncSession, user_id: str, *, today: date
) -> CorpusReading:
    """The user's latest complete snapshot total, adjusted like the dashboard's.

    "Complete" means no failed buckets: a partial day's total is understated by
    whatever could not be read, so it is never the starting point. The total
    then gets the same overlays the history line and the headline apply
    (``services.snapshots.adjusted_points``): excluded holdings off, manual
    fixed deposits on — so the goal and the projection card start from the same
    kind of figure.
    """
    latest = (
        await session.execute(
            select(SnapshotDay)
            .where(SnapshotDay.user_id == user_id)
            .order_by(SnapshotDay.captured_on.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is None:
        return _no_corpus(
            "No daily snapshot has been captured yet, so there is no corpus "
            "to measure the goal against. The first snapshot starts it."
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

    skipped = latest if latest.buckets_failed else None
    buckets_failed = tuple(skipped.buckets_failed or []) if skipped else ()
    complete = (
        latest
        if skipped is None
        else (
            await session.execute(
                select(SnapshotDay)
                .where(
                    SnapshotDay.user_id == user_id,
                    SnapshotDay.buckets_failed.is_(None),
                )
                .order_by(SnapshotDay.captured_on.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    )

    notes: list[str] = []
    if skipped is not None:
        names = ", ".join(str(f.get("asset_type")) for f in buckets_failed)
        notes.append(
            f"The latest snapshot ({skipped.captured_on.isoformat()}) is partial: "
            f"{len(buckets_failed)} bucket(s) could not be read that day ({names}), "
            "so its total would understate the corpus and it is skipped."
        )
    if complete is None:
        notes.append(
            "No captured day is complete, so there is no corpus to measure the "
            "goal against yet."
        )
        return _no_corpus(
            " ".join(notes),
            history_days=history_days,
            first_captured_on=first_captured_on,
            has_gaps=has_gaps,
            partial=True,
            buckets_failed=buckets_failed,
            skipped_partial_on=skipped.captured_on if skipped else None,
        )

    if skipped is not None:
        notes.append(
            f"The corpus is from {complete.captured_on.isoformat()}, the latest "
            "complete day."
        )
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
    age_days = max(0, (today - complete.captured_on).days)
    if age_days > 1:
        notes.append(
            f"The latest complete snapshot is {age_days} days old; the corpus may "
            "have moved since."
        )

    (point,) = await adjusted_points(
        session,
        user_id,
        [HistoryPoint(captured_on=complete.captured_on, total_value=complete.total_value)],
        complete.captured_on,
    )

    return CorpusReading(
        value=point.total_value,
        as_of=complete.captured_on,
        history_days=history_days,
        first_captured_on=first_captured_on,
        has_gaps=has_gaps,
        age_days=age_days,
        partial=skipped is not None,
        buckets_failed=buckets_failed,
        skipped_partial_on=skipped.captured_on if skipped else None,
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
