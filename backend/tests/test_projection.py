"""Scenario arithmetic (issue #57) — the projection module, pinned.

Four properties, and each is a way this feature could stop being honest:

1. **Deterministic.** The same assumptions must produce the same series, in
   any process and under any ambient decimal precision. A "projection" that
   wobbles between renders is not arithmetic.
2. **Contributions are monthly, at month end.** Zero return is the clean
   probe: 12 x C a year, exactly, with no growth to hide behind.
3. **Degenerate assumptions answer plainly.** Zero corpus, zero contribution,
   a negative assumption: each is a real scenario and none may crash or be
   silently clamped to something prettier.
4. **The framing is a constant.** `LABEL` says arithmetic, not a prediction.
   The API test asserts it reaches the response.
"""

from __future__ import annotations

from decimal import Decimal, localcontext

import pytest

from portfolio.projection import (
    LABEL,
    MAX_YEARS,
    ProjectionError,
    monthly_rate,
    project,
)


def test_same_assumptions_give_the_same_series_under_any_ambient_precision() -> None:
    args = (Decimal("250000"), Decimal("12"), Decimal("10000"), 10)
    first = project(*args)
    second = project(*args)
    assert first == second

    # The module owns its precision: a hostile global context must not move a
    # rupee. (Without the localcontext, the per-step quantize would raise or
    # round differently at precision 6.)
    with localcontext() as ctx:
        ctx.prec = 6
        third = project(*args)
    assert third == first


def test_zero_return_contributions_add_up_exactly() -> None:
    result = project(
        corpus=Decimal("100000"),
        cagr_pct=Decimal("0"),
        monthly_contribution=Decimal("1000"),
        years=2,
    )
    assert [p.year for p in result.points] == [0, 1, 2]
    assert result.points[0].value == Decimal("100000.00")
    # 12 x 1000 a year, no growth to explain any of it.
    assert result.points[1].value == Decimal("112000.00")
    assert result.points[2].value == Decimal("124000.00")
    assert result.points[2].contributed == Decimal("24000.00")
    assert all(p.growth == Decimal("0.00") for p in result.points)


def test_contributions_earn_the_assumed_return() -> None:
    result = project(
        corpus=Decimal("0"),
        cagr_pct=Decimal("12"),
        monthly_contribution=Decimal("1000"),
        years=1,
    )
    point = result.points[1]
    assert point.contributed == Decimal("12000.00")
    # Ordinary annuity at 1% a month is ~12,682; the effective monthly rate of
    # a 12% CAGR is slightly lower, so the year lands just under it. What
    # matters is that it is above the contributions, and by a sane amount.
    assert Decimal("12500") < point.value < Decimal("12700")
    assert point.growth == point.value - Decimal("12000.00")


def test_zero_everything_is_a_flat_zero_line() -> None:
    result = project(
        corpus=Decimal("0"),
        cagr_pct=Decimal("12"),
        monthly_contribution=Decimal("0"),
        years=3,
    )
    assert len(result.points) == 4
    assert all(p.value == 0 and p.contributed == 0 and p.growth == 0 for p in result.points)


def test_negative_assumption_declines_without_going_below_zero() -> None:
    result = project(
        corpus=Decimal("100000"),
        cagr_pct=Decimal("-10"),
        monthly_contribution=Decimal("0"),
        years=10,
    )
    one_year = result.points[1].value
    assert abs(one_year - Decimal("90000")) <= Decimal("1")
    assert result.points[10].value < result.points[1].value
    assert result.points[10].value > 0
    assert result.points[10].growth < 0


def test_growth_identity_holds_at_every_point() -> None:
    result = project(
        corpus=Decimal("500000"),
        cagr_pct=Decimal("8"),
        monthly_contribution=Decimal("5000"),
        years=5,
    )
    for point in result.points:
        assert point.value == result.corpus + point.contributed + point.growth


def test_monthly_rate_compounds_to_the_annual_assumption() -> None:
    rate = monthly_rate(Decimal("12"))
    with localcontext() as ctx:
        ctx.prec = 28
        compounded = (Decimal(1) + rate) ** 12
    assert abs(compounded - Decimal("1.12")) < Decimal("1e-20")
    assert monthly_rate(Decimal("0")) == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"corpus": Decimal("-1"), "cagr_pct": Decimal("10")},
        {"corpus": Decimal("0"), "cagr_pct": Decimal("10"), "monthly_contribution": Decimal("-1")},
        {"corpus": Decimal("0"), "cagr_pct": Decimal("10"), "years": 0},
        {"corpus": Decimal("0"), "cagr_pct": Decimal("10"), "years": MAX_YEARS + 1},
        {"corpus": Decimal("0"), "cagr_pct": Decimal("-100")},
        {"corpus": Decimal("0"), "cagr_pct": Decimal("101")},
        {"corpus": Decimal("1e30"), "cagr_pct": Decimal("10")},
        {"corpus": Decimal("0"), "cagr_pct": Decimal("10"), "monthly_contribution": Decimal("1e30")},
    ],
)
def test_impossible_assumptions_are_refused(kwargs: dict) -> None:
    with pytest.raises(ProjectionError):
        project(**kwargs)


def test_label_says_arithmetic_not_prediction() -> None:
    lowered = LABEL.lower()
    assert "arithmetic" in lowered
    assert "not an ai prediction" in lowered
    assert "not financial advice" in lowered
