"""`POST /portfolio/goal` — a target, a year, and the run-rate it needs.

The first route on this surface that joins the two halves of the product: the
reader's stated goal is arithmetic (``portfolio/goals.py``, built on the
projection engine), and the corpus it is measured against is the one measured
number the daily snapshots can supply (``services/goals.py``). Nothing here
calls the broker source, ranks anything or names an instrument.

**The response says what it is.** ``basis: "arithmetic"`` and the shared
``label`` are always present, the corpus always carries the date of the
snapshot it came from, and every caveat the history has (partial day, gaps,
staleness) is named in ``note`` rather than smoothed away. With no database or
no history the derived figures are ``null`` and ``status`` is ``unknown``: the
card says what it does not know instead of planning from an invented zero.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.portfolio import _num, portfolio_identity
from portfolio.goals import LABEL, STATUS_UNKNOWN, GoalError, goal_months, goal_years
from portfolio.models import CURRENCY
from portfolio.projection import (
    CONTRIBUTION_TIMING,
    MAX_AMOUNT,
    MAX_CAGR_PCT,
    MIN_CAGR_PCT,
    ProjectionError,
)
from services.goals import CorpusReading, goal_report
from services.manual_fd import today_ist
from services.snapshots import optional_session

router = APIRouter(prefix="/portfolio", tags=["portfolio"])

NO_DATABASE_NOTE = (
    "No database is configured, so there is no snapshot history to measure "
    "the goal against."
)


class GoalRequest(BaseModel):
    """The goal as stated, guarded against typos at the schema boundary.

    The year is checked against *today* in the route (the schema has no clock);
    every other range repeats a guard the arithmetic itself applies, so a direct
    caller of the module gets the same answers as an HTTP caller. `extra` is
    forbidden: a misspelled field is a 422, never silently ignored.
    """

    model_config = ConfigDict(extra="forbid")

    #: What the goal is for, in INR. Zero is allowed and answers plainly.
    target_amount: Decimal = Field(ge=0, le=MAX_AMOUNT)
    target_year: int = Field(ge=1970, le=9999)
    #: Optional: without it the plan is still computed, but the share of the
    #: run-rate it covers cannot be stated.
    monthly_contribution: Optional[Decimal] = Field(default=None, ge=0, le=MAX_AMOUNT)
    #: The assumed annual return, as a percent. Defaults to **zero** — no
    #: assumption at all unless the caller states one.
    cagr_pct: Decimal = Field(default=Decimal(0), gt=MIN_CAGR_PCT, le=MAX_CAGR_PCT)


def _corpus_json(reading: CorpusReading) -> dict[str, Any]:
    return {
        "value": _num(reading.value),
        "as_of": None if reading.as_of is None else reading.as_of.isoformat(),
        "source": "latest_complete_snapshot",
        "history_days": reading.history_days,
        "first_captured_on": (
            None
            if reading.first_captured_on is None
            else reading.first_captured_on.isoformat()
        ),
        "has_gaps": reading.has_gaps,
        "age_days": reading.age_days,
        "partial": reading.partial,
        "buckets_failed": [dict(failure) for failure in reading.buckets_failed],
        "skipped_partial_on": (
            None
            if reading.skipped_partial_on is None
            else reading.skipped_partial_on.isoformat()
        ),
    }


def _invalid_goal(message: str) -> HTTPException:
    """A 422 the schema could not express (the year, against today)."""
    return HTTPException(
        status_code=422,
        detail={"code": "invalid_goal", "message": message},
    )


@router.post("/goal")
async def goal(
    body: GoalRequest,
    user_id: str = Depends(portfolio_identity),
    session: Optional[AsyncSession] = Depends(optional_session),
) -> dict[str, Any]:
    """The plan for one stated goal, measured against the latest snapshot.

    Money is serialized as decimal strings, like every other route on this
    surface. ``required_monthly`` is the smallest monthly contribution whose
    own projection reaches the target; ``run_rate_pct`` is the stated
    contribution as a share of it; ``projected_value`` is where the same walk
    lands with the stated contribution. All three are ``null`` when the goal
    cannot be honestly measured (no corpus, no months left).
    """
    today = today_ist()
    try:
        years = goal_years(body.target_year, today)
        months = goal_months(body.target_year, today)
    except GoalError as exc:
        raise _invalid_goal(str(exc)) from exc

    base: dict[str, Any] = {
        "currency": CURRENCY,
        # The framing, machine-readable and human-readable, on every response.
        "basis": "arithmetic",
        "label": LABEL,
        "goal": {
            "target_amount": _num(body.target_amount),
            "target_year": body.target_year,
            "years": years,
            # The walk's horizon: whole months left before the target year ends.
            "months": months,
        },
        "assumptions": {
            "cagr_pct": _num(body.cagr_pct),
            "monthly_contribution": _num(body.monthly_contribution),
            "compounding": "monthly",
            "contribution_timing": CONTRIBUTION_TIMING,
        },
    }

    if session is None:
        return {
            **base,
            "corpus": _corpus_json(
                CorpusReading(
                    value=None,
                    as_of=None,
                    history_days=0,
                    first_captured_on=None,
                    has_gaps=False,
                    age_days=None,
                    partial=False,
                    buckets_failed=(),
                    skipped_partial_on=None,
                    note=None,
                )
            ),
            "required_monthly": None,
            "progress_pct": None,
            "run_rate_pct": None,
            "projected_value": None,
            "status": STATUS_UNKNOWN,
            "note": NO_DATABASE_NOTE,
        }

    try:
        report = await goal_report(
            session,
            user_id,
            target=body.target_amount,
            target_year=body.target_year,
            today=today,
            cagr_pct=body.cagr_pct,
            monthly_contribution=body.monthly_contribution,
        )
    except (GoalError, ProjectionError) as exc:
        raise _invalid_goal(str(exc)) from exc

    plan = report.plan
    return {
        **base,
        "corpus": _corpus_json(report.corpus),
        "required_monthly": None if plan is None else _num(plan.required_monthly),
        "progress_pct": None if plan is None else _num(plan.progress_pct),
        "run_rate_pct": None if plan is None else _num(plan.run_rate_pct),
        "projected_value": None if plan is None else _num(plan.projected_value),
        "status": report.status,
        "note": report.note,
    }


__all__ = ["GoalRequest", "NO_DATABASE_NOTE", "router"]
