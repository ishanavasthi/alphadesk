"""The manual-investment bridge (issue #55) — pure, no database, no HTTP.

There is no valuation math to pin here, and that is the design: the user's
stated value *is* the value. What is worth pinning is the mapping into M1's
normalized model and the cost-basis rules that must not be re-implemented:

1. every manual class lands on a real `AssetType`, with `asset_type_raw` only
   where the enum has no honest match (gold, unlisted equity);
2. `source="manual"` and the row id are the holding's identity, so it can never
   collide with a broker row;
3. an unknown cost basis yields **no P&L at all**, never a fabricated 100%.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from db.models import ManualInvestment
from portfolio.models import AssetType
from services import manual_investment
from services.manual_investment import KINDS, holding_for, kind_for

AS_OF = datetime(2026, 12, 16, 9, 30, tzinfo=timezone.utc)


def _row(**overrides) -> ManualInvestment:
    values = dict(
        id="a" * 32,
        user_id="user_1",
        kind="gold",
        label="Family gold",
        invested_amount=Decimal("250000.00"),
        current_value=Decimal("400000.00"),
        valued_on=date(2026, 8, 1),
    )
    values.update(overrides)
    return ManualInvestment(**values)


# --------------------------------------------------------------------------- #
# 1. The vocabulary
# --------------------------------------------------------------------------- #
def test_every_kind_maps_onto_the_normalized_model() -> None:
    for kind in KINDS:
        resolved = kind_for(kind.value)
        assert resolved is kind
        assert isinstance(kind.asset_type, AssetType)


def test_raw_type_is_kept_only_where_the_enum_has_no_match() -> None:
    """Gold and unlisted equity are both UNKNOWN, so the raw string is the only
    thing that tells them apart in a bucket."""
    assert kind_for("gold").asset_type is AssetType.UNKNOWN
    assert kind_for("gold").asset_type_raw == "GOLD"
    assert kind_for("unlisted_equity").asset_type is AssetType.UNKNOWN
    assert kind_for("unlisted_equity").asset_type_raw == "UNLISTED_EQUITY"
    # An in-enum class carries no raw string: the type says it all.
    assert kind_for("epf").asset_type is AssetType.EPF
    assert kind_for("epf").asset_type_raw is None
    assert kind_for("real_estate").asset_type is AssetType.RE


def test_fixed_deposits_are_not_in_this_vocabulary() -> None:
    """They have their own card and a terms-based valuation; a second way to
    enter one would be a second way to count it."""
    assert all(kind.asset_type is not AssetType.FD for kind in KINDS)
    with pytest.raises(ValueError):
        kind_for("fd")


def test_an_unknown_kind_raises_rather_than_guessing() -> None:
    with pytest.raises(ValueError, match="unknown manual investment kind"):
        kind_for("beanie-babies")


def test_kind_values_are_unique() -> None:
    values = [kind.value for kind in KINDS]
    assert len(values) == len(set(values))


# --------------------------------------------------------------------------- #
# 2. The bridge into `Holding`
# --------------------------------------------------------------------------- #
def test_a_row_becomes_a_manual_holding_with_the_value_taken_verbatim() -> None:
    holding = holding_for(_row(), AS_OF)

    # Identity: M1's pair, with the manual source and the row's own id.
    assert holding.source == "manual"
    assert holding.source == manual_investment.SOURCE
    assert holding.external_id == "a" * 32
    assert holding.asset_type is AssetType.UNKNOWN
    assert holding.asset_type_raw == "GOLD"
    assert holding.name == "Family gold"
    # The user's figure, exactly as stated — no accrual, no appreciation.
    assert holding.current_value == Decimal("400000.00")
    assert holding.invested_amount == Decimal("250000.00")
    assert holding.pnl == Decimal("150000.00")
    assert holding.pnl_pct == Decimal("60.00")
    assert holding.as_of == AS_OF


def test_an_unknown_cost_basis_yields_no_pnl_at_all() -> None:
    """M1 rule 2: a missing basis is not "invested nothing"."""
    holding = holding_for(_row(invested_amount=None), AS_OF)
    assert holding.invested_amount is None
    assert holding.pnl is None
    assert holding.pnl_pct is None


def test_the_value_is_never_recomputed_from_the_date() -> None:
    """Two rows differing only in `valued_on` are worth the same: the date says
    *when* the figure was true, it does not accrue anything."""
    early = holding_for(_row(valued_on=date(2020, 1, 1)), AS_OF)
    late = holding_for(_row(valued_on=date(2026, 12, 1)), AS_OF)
    assert early.current_value == late.current_value == Decimal("400000.00")


# --------------------------------------------------------------------------- #
# The AI overview's snapshot gains the same holdings its rows do
# --------------------------------------------------------------------------- #
def _snapshot():
    from portfolio.models import AllocationSlice, PortfolioSnapshot

    return PortfolioSnapshot(
        source="stub",
        as_of=AS_OF,
        net_worth=Decimal("1000"),
        gross_value=Decimal("1000"),
        invested_total=Decimal("800"),
        by_asset_type=[
            AllocationSlice(
                label="EPF",
                asset_type=AssetType.EPF,
                asset_type_raw="EPF",
                invested_amount=Decimal("100"),
                current_value=Decimal("100"),
                weight_pct=Decimal("10"),
            ),
            AllocationSlice(
                label="US_STOCK_WALLET",
                asset_type=AssetType.UNKNOWN,
                asset_type_raw="US_STOCK_WALLET",
                current_value=Decimal("50"),
            ),
        ],
    )


def test_add_to_snapshot_moves_every_total_with_the_rows() -> None:
    gold = holding_for(
        _row(invested_amount=Decimal("250"), current_value=Decimal("400")), AS_OF
    )
    epf = holding_for(
        _row(id="b" * 32, kind="epf", invested_amount=None, current_value=Decimal("300")),
        AS_OF,
    )
    out = manual_investment.add_to_snapshot(_snapshot(), [gold, epf])

    assert out.net_worth == Decimal("1700")
    assert out.gross_value == Decimal("1700")
    # Gold's basis, plus EPF at its own value: an unknown basis adds no return.
    assert out.invested_total == Decimal("800") + Decimal("250") + Decimal("300")
    slices = {(s.asset_type, s.asset_type_raw): s for s in out.by_asset_type}
    assert slices[(AssetType.EPF, "EPF")].current_value == Decimal("400")
    assert slices[(AssetType.EPF, "EPF")].weight_pct is None
    # Gold is UNKNOWN too, but it must not be folded into the US wallet.
    assert slices[(AssetType.UNKNOWN, "US_STOCK_WALLET")].current_value == Decimal("50")
    assert slices[(AssetType.UNKNOWN, "GOLD")].current_value == Decimal("400")


def test_add_to_snapshot_without_rows_is_the_snapshot() -> None:
    snapshot = _snapshot()
    assert manual_investment.add_to_snapshot(snapshot, []) is snapshot
