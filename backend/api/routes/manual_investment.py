"""`/portfolio/manual-investments` — user-supplied holdings (issue #55).

The second user-authored surface, after B10's `/portfolio/fds`. The posture is
B10's, copied on purpose rather than re-invented:

**No in-memory fallback.** With no `DATABASE_URL`, reads degrade to an empty
list with a note (the dashboard must not break), but **writes answer 503
`no_database`**. A holding the user typed in is durable data or it is an error.

**Another user's id is a 404, never a 403.** Every query is scoped on `user_id`
in its `WHERE` clause (`services.manual_investment`), so existence is never
leaked.

**The current value is the user's, not ours.** They state it and the day it was
true; the API validates it, echoes it back verbatim with P&L derived from the
optional cost basis, and AlphaDesk never re-prices it. That is the answer the
issue asks for: for an asset with no price feed this app may read, the only
honest valuation is the owner's, dated.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.overview import forget_todays_overview
from api.routes.portfolio import _num, portfolio_identity
from db.models import ManualInvestment
from portfolio.models import derive_pnl
from services import manual_investment as service
from services.snapshots import optional_session

router = APIRouter(prefix="/portfolio/manual-investments", tags=["portfolio"])

#: Served instead of a 500 when the deployment has no database.
NO_DATABASE_NOTE = (
    "No database is configured, so manual investments cannot be stored."
)


def _no_database() -> HTTPException:
    """The write-path refusal. Same shape as `/portfolio/fds`'s."""
    return HTTPException(
        status_code=503,
        detail={
            "code": "no_database",
            "message": (
                "This deployment has no database configured, so a manual "
                "investment cannot be saved."
            ),
        },
    )


def _invalid_terms(message: str) -> HTTPException:
    """A 422 the schema could not express — the merged-PATCH date check."""
    return HTTPException(
        status_code=422,
        detail={"code": "invalid_terms", "message": message},
    )


def _kind(value: str) -> str:
    """Validate against the service's vocabulary, normalized."""
    try:
        return service.kind_for(value.strip()).value
    except ValueError:
        known = ", ".join(kind.value for kind in service.KINDS)
        raise ValueError(f"unknown kind {value!r}; expected one of: {known}") from None


def _not_future(value: date) -> date:
    """A stated value cannot be as of a day that has not happened (IST)."""
    if value > service.today_ist():
        raise ValueError("valued_on cannot be in the future")
    return value


# --------------------------------------------------------------------------- #
# Request bodies
# --------------------------------------------------------------------------- #
class _InvestmentBody(BaseModel):
    """Shared config. `extra="forbid"` so a typo'd field is a 422, not a no-op."""

    model_config = ConfigDict(extra="forbid")


class InvestmentCreate(_InvestmentBody):
    """A new manual holding. Constraints are typo guards, not views about what
    a sensible holding looks like."""

    kind: str
    label: str = Field(min_length=1, max_length=120)
    #: Optional cost basis. Absent means unknown, and an unknown basis yields no
    #: P&L at all (M1 rule 2). ``0`` is refused: it means "unknown", not "free".
    invested_amount: Optional[Decimal] = Field(default=None, gt=0)
    current_value: Decimal = Field(gt=0)
    valued_on: date

    @field_validator("kind")
    @classmethod
    def _kind_is_known(cls, value: str) -> str:
        return _kind(value)

    @field_validator("valued_on")
    @classmethod
    def _valued_on_is_not_future(cls, value: date) -> date:
        return _not_future(value)

    @field_validator("label")
    @classmethod
    def _trim(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("label cannot be blank")
        return trimmed


class InvestmentPatch(_InvestmentBody):
    """A partial edit.

    Omitted fields are unchanged, and an explicit ``null`` is read the same way
    for every field **except** ``invested_amount``, where ``null`` is the one
    meaningful clear: cost basis is optional, so removing it must be possible,
    and there is no other value that means "I no longer know what I paid".
    """

    kind: Optional[str] = None
    label: Optional[str] = Field(default=None, min_length=1, max_length=120)
    invested_amount: Optional[Decimal] = Field(default=None, gt=0)
    current_value: Optional[Decimal] = Field(default=None, gt=0)
    valued_on: Optional[date] = None

    @field_validator("kind")
    @classmethod
    def _kind_is_known(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else _kind(value)

    @field_validator("label")
    @classmethod
    def _trim(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("label cannot be blank")
        return trimmed

    def changes(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for field, value in self.model_dump(exclude_unset=True).items():
            if value is None and field != "invested_amount":
                continue
            out[field] = value
        return out


# --------------------------------------------------------------------------- #
# Serialization
# --------------------------------------------------------------------------- #
def _investment_json(row: ManualInvestment) -> dict[str, Any]:
    """One row: what the user stated, plus P&L derived from it *now*.

    ``pnl``/``pnl_pct`` are never stored and never computed inline here; both
    go through `derive_pnl`, the one place the cost-basis rules live.
    """
    kind = service.kind_for(row.kind)
    invested = Decimal(row.invested_amount) if row.invested_amount is not None else None
    value = Decimal(row.current_value)
    pnl, pnl_pct = derive_pnl(value, invested)
    return {
        "id": row.id,
        "kind": row.kind,
        "asset_type": kind.asset_type.value,
        "asset_type_raw": kind.asset_type_raw,
        "label": row.label,
        "invested_amount": _num(invested),
        "current_value": _num(value),
        "pnl": _num(pnl),
        "pnl_pct": _num(pnl_pct),
        "valued_on": row.valued_on.isoformat(),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@router.get("")
async def list_investments(
    user_id: str = Depends(portfolio_identity),
    session: Optional[AsyncSession] = Depends(optional_session),
) -> dict[str, Any]:
    """The caller's manual holdings, most recently valued first."""
    if session is None:
        return {"investments": [], "note": NO_DATABASE_NOTE}
    rows = await service.list_investments(session, user_id)
    return {"investments": [_investment_json(row) for row in rows], "note": None}


@router.post("", status_code=201)
async def create_investment(
    body: InvestmentCreate,
    user_id: str = Depends(portfolio_identity),
    session: Optional[AsyncSession] = Depends(optional_session),
) -> dict[str, Any]:
    """Record a manual holding. 201 with the row."""
    if session is None:
        raise _no_database()
    row = await service.create_investment(
        session,
        user_id,
        kind=body.kind,
        label=body.label,
        invested_amount=body.invested_amount,
        current_value=body.current_value,
        valued_on=body.valued_on,
    )
    # The AI overview's metrics are computed from these rows, so today's saved
    # narrative is about a portfolio that no longer exists.
    await forget_todays_overview(session, user_id)
    return _investment_json(row)


@router.patch("/{investment_id}")
async def update_investment(
    investment_id: str,
    body: InvestmentPatch,
    user_id: str = Depends(portfolio_identity),
    session: Optional[AsyncSession] = Depends(optional_session),
) -> dict[str, Any]:
    """Edit a holding's stated value, date, class, label or cost basis."""
    if session is None:
        raise _no_database()
    existing = await service.get_investment(session, user_id, investment_id)
    if existing is None:
        # 404, never 403: another user's id is indistinguishable from one that
        # was never issued.
        raise HTTPException(status_code=404, detail="Unknown manual investment")

    changes = body.changes()
    # The date rule needs the row as it *will* be, which the body alone cannot
    # see: patching only `valued_on` can still push it past today.
    valued_on = changes.get("valued_on", existing.valued_on)
    if valued_on > service.today_ist():
        raise _invalid_terms("valued_on cannot be in the future")

    row = await service.update_investment(session, user_id, investment_id, changes)
    if row is None:  # pragma: no cover - the row was there a statement ago
        raise HTTPException(status_code=404, detail="Unknown manual investment")
    await forget_todays_overview(session, user_id)
    return _investment_json(row)


@router.delete("/{investment_id}", status_code=204)
async def delete_investment(
    investment_id: str,
    user_id: str = Depends(portfolio_identity),
    session: Optional[AsyncSession] = Depends(optional_session),
) -> None:
    """Remove a manual holding. 204 on success, 404 if it is not the caller's."""
    if session is None:
        raise _no_database()
    if not await service.delete_investment(session, user_id, investment_id):
        raise HTTPException(status_code=404, detail="Unknown manual investment")
    await forget_todays_overview(session, user_id)


__all__ = ["NO_DATABASE_NOTE", "InvestmentCreate", "InvestmentPatch", "router"]
