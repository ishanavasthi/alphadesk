"""Manually entered non-FD holdings: a value the user states, kept as one.

Issue #55, the remainder of the manual-investments card B10 started. A fixed
deposit's value is *computable* from its terms (`services.manual_fd`); physical
gold, unlisted shares, property and an EPF account held elsewhere have no terms
to compute from. So the value model here is the opposite one, stated plainly:

**Who computes the current value: the user.** They type ``current_value`` and
the day it was true (``valued_on``); AlphaDesk stores it, validates it and never
re-prices it. That is not a missing feature but the honest design for an asset
with no public price feed the app is allowed to read: an appreciation rate
invented by us would compound into a number nobody could reconcile against
anything. ``invested_amount`` is optional, and when absent the row has no P&L at
all (M1 rule 2) rather than a fabricated 100% gain.

**Double counting.** A manual row's identity in M1's normalized model is
``(source="manual", external_id=<this row's id>)``, so it can never collide with
a broker row. The same holding *can* still be reported by the source, and the
answer to that is the exclusions feature that shipped beside B10: the user
excludes the broker row (`holding_exclusions`, keyed on the same identity pair)
and it leaves every figure, history included. Manual rows themselves are not
excludable — deleting the row is the honest way to drop your own data.

The CRUD and serialization posture is B10's, deliberately copied rather than
re-invented: every query is scoped on ``user_id`` (another user's id is a 404,
never a 403), writes need a database (503 otherwise), and the row is a durable
financial record, never a process dict.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import ManualInvestment, utcnow
from portfolio.models import (
    AllocationSlice,
    AssetType,
    Holding,
    PortfolioSnapshot,
    derive_pnl,
)
#: The identity string and the IST day are B10's, imported rather than copied:
#: a second definition of "manual" or of "today" is how two screens end up
#: disagreeing about someone's money.
from services.manual_fd import SOURCE, today_ist
from tools.ind_money_auth import ensure_user_row

_PAISE = Decimal("0.01")


@dataclass(frozen=True)
class Kind:
    """One manual asset class: what the user picks, and where it lands in M1."""

    value: str
    label: str
    asset_type: AssetType
    #: Set only when there is no matching M1 type. `asset_type_raw` is the
    #: model's own slot for a type string outside the enum, so gold and unlisted
    #: equity stay distinguishable inside the `UNKNOWN` bucket.
    asset_type_raw: Optional[str] = None


#: The manual vocabulary. FDs are deliberately absent: they have their own card
#: and their own terms-based valuation, and a second way to enter one would be
#: a second way to count it.
KINDS: tuple[Kind, ...] = (
    Kind("gold", "Physical gold", AssetType.UNKNOWN, "GOLD"),
    Kind("unlisted_equity", "Unlisted equity", AssetType.UNKNOWN, "UNLISTED_EQUITY"),
    Kind("real_estate", "Real estate", AssetType.RE),
    Kind("epf", "EPF held elsewhere", AssetType.EPF),
    Kind("ppf", "PPF", AssetType.PPF),
    Kind("nps", "NPS", AssetType.NPS),
    Kind("bond", "Bonds / debentures", AssetType.BOND),
    Kind("other", "Other", AssetType.UNKNOWN, "OTHER"),
)

KIND_BY_VALUE: dict[str, Kind] = {kind.value: kind for kind in KINDS}

#: Fields a client may write. Enforced in the service so a future route cannot
#: quietly make `id` or `user_id` editable.
EDITABLE_FIELDS = ("kind", "label", "invested_amount", "current_value", "valued_on")


def kind_for(value: str) -> Kind:
    """The :class:`Kind` for a stored/picked string, or ``ValueError``."""
    try:
        return KIND_BY_VALUE[value]
    except KeyError:
        raise ValueError(f"unknown manual investment kind: {value!r}") from None


# --------------------------------------------------------------------------- #
# CRUD — every function takes the user id, and scopes on it
# --------------------------------------------------------------------------- #
async def list_investments(
    session: AsyncSession, user_id: str
) -> list[ManualInvestment]:
    """``user_id``'s rows, most recently valued first."""
    result = await session.execute(
        select(ManualInvestment)
        .where(ManualInvestment.user_id == user_id)
        .order_by(
            ManualInvestment.valued_on.desc(),
            ManualInvestment.created_at,
            ManualInvestment.id,
        )
    )
    return list(result.scalars().all())


async def get_investment(
    session: AsyncSession, user_id: str, investment_id: str
) -> Optional[ManualInvestment]:
    """One row **of this user's**, or None.

    Scoped on `user_id` in the query itself: another user's id has to be
    indistinguishable from an id that never existed, and the surest way to
    guarantee that is never to load the row.
    """
    result = await session.execute(
        select(ManualInvestment).where(
            ManualInvestment.user_id == user_id, ManualInvestment.id == investment_id
        )
    )
    return result.scalars().first()


async def create_investment(
    session: AsyncSession,
    user_id: str,
    *,
    kind: str,
    label: str,
    invested_amount: Optional[Decimal],
    current_value: Decimal,
    valued_on: date,
) -> ManualInvestment:
    """Insert one row for ``user_id``, creating the parent user if needed."""
    await ensure_user_row(session, user_id)
    row = ManualInvestment(
        user_id=user_id,
        kind=kind,
        label=label,
        invested_amount=invested_amount,
        current_value=current_value,
        valued_on=valued_on,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def update_investment(
    session: AsyncSession,
    user_id: str,
    investment_id: str,
    changes: dict[str, Any],
) -> Optional[ManualInvestment]:
    """Apply a partial edit, returning the updated row (or None if not theirs)."""
    row = await get_investment(session, user_id, investment_id)
    if row is None:
        return None
    for field, value in changes.items():
        if field not in EDITABLE_FIELDS:
            raise ValueError(f"{field!r} is not editable")
        setattr(row, field, value)
    row.updated_at = utcnow()
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def delete_investment(
    session: AsyncSession, user_id: str, investment_id: str
) -> bool:
    """Drop one of ``user_id``'s rows; True if a row went."""
    result = await session.execute(
        sa_delete(ManualInvestment).where(
            ManualInvestment.user_id == user_id, ManualInvestment.id == investment_id
        )
    )
    await session.commit()
    return bool(result.rowcount or 0)


# --------------------------------------------------------------------------- #
# The bridge into the portfolio model
# --------------------------------------------------------------------------- #
def holding_for(row: ManualInvestment, as_of: datetime) -> Holding:
    """One stored row as an M1 `Holding`, with its value taken verbatim.

    No valuation arithmetic happens here: the user's figure *is* the value. P&L
    goes through `derive_pnl`, never inline arithmetic, so the cost-basis rules
    (unknown basis ⇒ no P&L) stay in exactly one place.
    """
    kind = kind_for(row.kind)
    invested = Decimal(row.invested_amount) if row.invested_amount is not None else None
    value = Decimal(row.current_value)
    pnl, pnl_pct = derive_pnl(value, invested)
    return Holding(
        source=SOURCE,
        external_id=row.id,
        asset_type=kind.asset_type,
        asset_type_raw=kind.asset_type_raw,
        name=row.label,
        invested_amount=invested,
        current_value=value,
        pnl=pnl,
        pnl_pct=pnl_pct,
        as_of=as_of,
    )


async def as_holdings(
    session: AsyncSession,
    user_id: str,
    as_of: Optional[datetime] = None,
) -> list[Holding]:
    """``user_id``'s rows as M1 `Holding` rows.

    ``source="manual"`` is what makes these safe to append to a vendor list:
    M1's identity is `(source, external_id)`, so a manual row can never be
    mistaken for anything IND Money returned.
    """
    stamped = (as_of or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return [holding_for(row, stamped) for row in await list_investments(session, user_id)]


async def manual_total(session: AsyncSession, user_id: str) -> tuple[Decimal, int]:
    """``(sum of stated values, count)`` for the summary block.

    Summed through the same rows the list and the holdings merge use, so the
    three can never disagree on one screen. No rows returns an unquantized
    ``Decimal(0)``, the same literal the no-database path returns.
    """
    rows = await list_investments(session, user_id)
    total = sum((Decimal(row.current_value) for row in rows), Decimal(0))
    count = len(rows)
    return (total.quantize(_PAISE) if count else total), count


def add_to_snapshot(
    snapshot: PortfolioSnapshot, manual: list[Holding]
) -> PortfolioSnapshot:
    """The snapshot with manual holdings (FDs and investments) added to it.

    The AI overview computes concentration from holding rows and every share
    (equity, US exposure) off the snapshot's totals. Adding manual rows to one
    and not the other would mix two different portfolios in one narrative, so
    they are added to both, consistent with the dashboard's headline (which
    includes them):

    - ``net_worth`` and ``gross_value`` gain every row's value;
    - ``invested_total`` gains the cost basis where one is known, and the row's
      own value where it is not — an unknown basis contributes *no* return
      (M1 rule 2), never a fabricated 100% gain on a house;
    - each row joins its ``by_asset_type`` slice (UNKNOWN rows are told apart
      by ``asset_type_raw``), or opens a new one.

    Sector, cap and asset-class slices are left as reported: a manual row has
    no sector the source would recognise.
    """
    if not manual:
        return snapshot
    added_value = Decimal(0)
    added_invested = Decimal(0)
    slices = list(snapshot.by_asset_type)

    def _key(asset_type: Optional[AssetType], raw: Optional[str]) -> Optional[str]:
        if asset_type is None:
            return None
        if asset_type is AssetType.UNKNOWN:
            return f"UNKNOWN:{(raw or '').strip().upper()}"
        return asset_type.value

    for holding in manual:
        value = holding.current_value
        basis = holding.invested_amount if holding.invested_amount is not None else value
        added_value += value
        added_invested += basis
        key = _key(holding.asset_type, holding.asset_type_raw)
        index = next(
            (i for i, s in enumerate(slices) if _key(s.asset_type, s.asset_type_raw) == key),
            None,
        )
        if index is None:
            pnl, pnl_pct = derive_pnl(value, holding.invested_amount)
            slices.append(
                AllocationSlice(
                    label=holding.asset_type_raw or holding.asset_type.value,
                    asset_type=holding.asset_type,
                    asset_type_raw=holding.asset_type_raw or holding.asset_type.value,
                    invested_amount=holding.invested_amount,
                    current_value=value,
                    pnl=pnl,
                    pnl_pct=pnl_pct,
                )
            )
            continue
        item = slices[index]
        new_value = item.current_value + value
        new_invested = (
            item.invested_amount + basis if item.invested_amount is not None else None
        )
        pnl, pnl_pct = derive_pnl(new_value, new_invested)
        slices[index] = item.model_copy(
            update={
                "current_value": new_value,
                "invested_amount": new_invested,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
                # The source's share no longer describes the enlarged bucket.
                "weight_pct": None,
            }
        )

    return snapshot.model_copy(
        update={
            "net_worth": snapshot.net_worth + added_value,
            "gross_value": (
                snapshot.gross_value + added_value if snapshot.gross_value is not None else None
            ),
            "invested_total": (
                snapshot.invested_total + added_invested
                if snapshot.invested_total is not None
                else None
            ),
            "by_asset_type": slices,
        }
    )


__all__ = [
    "EDITABLE_FIELDS",
    "add_to_snapshot",
    "KINDS",
    "KIND_BY_VALUE",
    "Kind",
    "SOURCE",
    "as_holdings",
    "create_investment",
    "delete_investment",
    "get_investment",
    "holding_for",
    "kind_for",
    "list_investments",
    "manual_total",
    "today_ist",
    "update_investment",
]
