"""`POST /portfolio/projection` — scenario arithmetic on the user's assumptions.

The one route on this surface that reads no source and no database: it takes a
corpus (the dashboard sends the summary's current value), an annual growth
assumption, a monthly contribution and a horizon, and returns the year-by-year
series `portfolio.projection` computes from them.

It is still identity-gated like every other `/portfolio/*` route, because it is
the caller's corpus being projected, and because a uniform gate is one fewer
exception to reason about. Nothing it does touches the vendor or Postgres.

**The response says what it is.** `basis: "arithmetic"` and the shared `label`
are always present: this endpoint never forecasts and never names an
instrument. A client that renders the series without them is dropping the
product's framing, not an optional field.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from api.routes.portfolio import _num, portfolio_identity
from portfolio.models import CURRENCY
from portfolio.projection import (
    CONTRIBUTION_TIMING,
    LABEL,
    MAX_AMOUNT,
    MAX_CAGR_PCT,
    MAX_YEARS,
    MIN_CAGR_PCT,
    ProjectionError,
    project,
)

router = APIRouter(prefix="/portfolio", tags=["portfolio"])


class ProjectionRequest(BaseModel):
    """The assumptions, guarded against typos at the schema boundary.

    Every range here is repeated by `portfolio.projection` itself, so a direct
    caller of the module gets the same answers as an HTTP caller. `extra`
    is forbidden: a misspelled assumption is a 422, never silently ignored.
    """

    model_config = ConfigDict(extra="forbid")

    #: Today's corpus in INR. Required: the arithmetic has nothing to start from
    #: without it, and defaulting to zero would draw a real-looking line from
    #: nothing.
    corpus: Decimal = Field(ge=0, le=MAX_AMOUNT)
    #: The assumed annual growth, as a percent (8, 12, 15, ...).
    cagr_pct: Decimal = Field(gt=MIN_CAGR_PCT, le=MAX_CAGR_PCT)
    #: SIP-style monthly contribution. Zero is a valid lump-sum scenario.
    monthly_contribution: Decimal = Field(default=Decimal(0), ge=0, le=MAX_AMOUNT)
    years: int = Field(default=10, ge=1, le=MAX_YEARS)


@router.post("/projection")
async def projection(
    body: ProjectionRequest,
    user_id: str = Depends(portfolio_identity),
) -> dict[str, Any]:
    """The year-by-year series for the assumptions in the body.

    Money is serialized as decimal strings, like every other route on this
    surface. `series[i]` carries the projected value, the contributions made by
    then, and the part of it the assumed return produced.
    """
    try:
        result = project(
            corpus=body.corpus,
            cagr_pct=body.cagr_pct,
            monthly_contribution=body.monthly_contribution,
            years=body.years,
        )
    except ProjectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "currency": CURRENCY,
        # The framing, machine-readable and human-readable, on every response.
        "basis": "arithmetic",
        "label": LABEL,
        "assumptions": {
            "corpus": _num(result.corpus),
            "cagr_pct": _num(result.cagr_pct),
            "monthly_contribution": _num(result.monthly_contribution),
            "years": result.years,
            # The conventions made visible rather than left in a docstring.
            "compounding": "monthly",
            "contribution_timing": CONTRIBUTION_TIMING,
        },
        "series": [
            {
                "year": point.year,
                "value": _num(point.value),
                "contributed": _num(point.contributed),
                "growth": _num(point.growth),
            }
            for point in result.points
        ],
        "note": (
            "The same assumed return is applied every month, with contributions at "
            "month end. Real returns vary and can be negative; this is a what-if, "
            "not a prediction."
        ),
    }


__all__ = ["ProjectionRequest", "router"]
