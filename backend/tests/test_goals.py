"""Goal arithmetic (issue #58) — the pure module, pinned.

Each test is a property the card could otherwise get wrong while still
rendering a plausible-looking number:

1. **The run-rate is the engine's own.** Whatever is reported must reach the
   target when fed back through `project`, and one paise less must not.
2. **No return is assumed by default.** With `cagr_pct=0` the answer is the
   plain gap over the months left, and a positive assumption can only lower it.
3. **Degenerate goals answer plainly.** Zero target, corpus already covering
   it, no months left, a past year: none may crash or invent a figure.
4. **The framing is a constant.** `LABEL` says arithmetic, not a forecast.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, localcontext

import pytest

from portfolio.goals import (
    LABEL,
    STATUS_ON_TRACK,
    STATUS_REACHED,
    STATUS_SHORT,
    STATUS_UNREACHABLE,
    GoalError,
    goal_months,
    goal_years,
    plan_goal,
    required_monthly,
)
from portfolio.projection import MAX_AMOUNT, MAX_YEARS, project, value_after

TODAY = date(2026, 12, 16)


def test_no_return_run_rate_is_the_plain_gap_over_the_months_left() -> None:
    # 1,20,000 over 10 years = 120 months -> exactly 1,000 a month.
    assert required_monthly(
        target=Decimal("120000"),
        corpus=Decimal("0"),
        cagr_pct=Decimal("0"),
        months=120,
    ) == Decimal("1000.00")


def test_reported_run_rate_is_reproduced_by_the_engine_and_is_minimal() -> None:
    """The number the card shows is a number `project` reproduces, to the paise."""
    cases = [
        (Decimal("20000000"), Decimal("1234567"), Decimal("0"), 24),
        (Decimal("20000000"), Decimal("1234567"), Decimal("12"), 24),
        (Decimal("500000"), Decimal("0"), Decimal("8"), 5),
        (Decimal("75000"), Decimal("25000"), Decimal("-5"), 3),
    ]
    for target, corpus, cagr, years in cases:
        months = years * 12
        required = required_monthly(target, corpus, cagr, months)
        assert required is not None, (target, corpus, cagr, years)
        final = project(corpus, cagr, required, years).points[-1].value
        assert final >= target, (target, corpus, cagr, years, required, final)
        if required > 0:
            one_paise_less = project(corpus, cagr, required - Decimal("0.01"), years)
            assert one_paise_less.points[-1].value < target
        # A part-year horizon walks the same engine, stopped early.
        odd = required_monthly(target, corpus, cagr, months + 7)
        assert odd is not None
        assert value_after(corpus, cagr, odd, months + 7) >= target


def test_an_assumed_return_can_only_lower_the_required_run_rate() -> None:
    flat = required_monthly(
        Decimal("1000000"), Decimal("100000"), Decimal("0"), 180
    )
    grown = required_monthly(
        Decimal("1000000"), Decimal("100000"), Decimal("12"), 180
    )
    assert flat is not None and grown is not None
    assert grown < flat


def test_corpus_already_covering_the_target_is_reached() -> None:
    plan = plan_goal(
        target=Decimal("100000"),
        target_year=2036,
        corpus=Decimal("150000"),
        today=TODAY,
    )
    assert plan.status == STATUS_REACHED
    assert plan.required_monthly == Decimal("0.00")
    assert plan.progress_pct == Decimal("150.0")
    # Nothing more is needed, so there is no run-rate share to state.
    assert plan.run_rate_pct is None
    assert "already covers" in (plan.note or "")


def test_zero_target_is_reached_without_dividing_by_it() -> None:
    plan = plan_goal(
        target=Decimal("0"), target_year=2036, corpus=Decimal("0"), today=TODAY
    )
    assert plan.status == STATUS_REACHED
    assert plan.required_monthly == Decimal("0.00")
    assert plan.progress_pct is None
    assert plan.run_rate_pct is None


def test_target_year_with_no_months_left_is_unreachable_not_planned() -> None:
    plan = plan_goal(
        target=Decimal("200000"),
        target_year=TODAY.year,
        corpus=Decimal("100000"),
        today=TODAY,
    )
    assert plan.years == 0
    assert plan.status == STATUS_UNREACHABLE
    assert plan.required_monthly is None
    assert plan.run_rate_pct is None
    assert "no full months" in (plan.note or "")


def test_reachable_and_unreachable_contributions_are_distinguished() -> None:
    kwargs = dict(
        target=Decimal("120000"),
        target_year=2036,
        corpus=Decimal("0"),
        today=TODAY,
    )
    assert plan_goal(**kwargs, monthly_contribution=Decimal("1000")).status == STATUS_ON_TRACK
    assert plan_goal(**kwargs, monthly_contribution=Decimal("999")).status == STATUS_SHORT


def test_run_rate_share_is_the_contribution_over_the_required_amount() -> None:
    plan = plan_goal(
        target=Decimal("120000"),
        target_year=2036,
        corpus=Decimal("0"),
        today=TODAY,
        monthly_contribution=Decimal("500"),
    )
    assert plan.required_monthly == Decimal("1000.00")
    assert plan.run_rate_pct == Decimal("50.0")
    assert plan.progress_pct == Decimal("0.0")
    # And the projected figure is the engine's, not a second formula's.
    assert plan.projected_value == project(
        Decimal("0"), Decimal("0"), Decimal("500"), 10
    ).points[-1].value


def test_without_a_contribution_the_plan_still_has_a_run_rate_but_no_share() -> None:
    plan = plan_goal(
        target=Decimal("120000"), target_year=2036, corpus=Decimal("0"), today=TODAY
    )
    assert plan.required_monthly == Decimal("1000.00")
    assert plan.run_rate_pct is None
    assert plan.monthly_contribution is None
    assert plan.status == STATUS_SHORT


def test_deterministic_under_a_hostile_ambient_precision() -> None:
    args = dict(
        target=Decimal("12345678.90"),
        target_year=2050,
        corpus=Decimal("987654.32"),
        today=TODAY,
        cagr_pct=Decimal("9.5"),
        monthly_contribution=Decimal("15000"),
    )
    first = plan_goal(**args)
    with localcontext() as ctx:
        ctx.prec = 6
        second = plan_goal(**args)
    assert first == second


def test_a_past_target_year_is_refused() -> None:
    with pytest.raises(GoalError):
        goal_years(TODAY.year - 1, TODAY)


def test_a_horizon_beyond_the_engine_is_refused() -> None:
    with pytest.raises(GoalError):
        goal_years(TODAY.year + MAX_YEARS + 1, TODAY)
    # The last accepted year is the engine's own limit.
    assert goal_years(TODAY.year + MAX_YEARS, TODAY) == MAX_YEARS


@pytest.mark.parametrize(
    "kwargs",
    [
        {"target": Decimal("-1")},
        {"corpus": Decimal("-1")},
        {"monthly_contribution": Decimal("-1")},
        {"cagr_pct": Decimal("-100")},
        {"cagr_pct": Decimal("101")},
        {"cagr_pct": Decimal("-99.5")},
        {"target": MAX_AMOUNT + 1},
        {"target": Decimal("1e40")},
    ],
)
def test_impossible_goals_are_refused(kwargs: dict) -> None:
    base = dict(
        target=Decimal("100000"),
        target_year=2036,
        corpus=Decimal("1000"),
        today=TODAY,
    )
    with pytest.raises(ValueError):
        plan_goal(**{**base, **kwargs})


def test_horizon_counts_months_to_the_end_of_the_target_year() -> None:
    # Asked in January, next year's goal has 23 full months; in December, 12.
    assert goal_months(2027, date(2026, 1, 10)) == 23
    assert goal_months(2027, date(2026, 12, 16)) == 12
    # The current year: the months after this one.
    assert goal_months(2026, date(2026, 1, 10)) == 11
    assert goal_months(2026, date(2026, 12, 16)) == 0


def test_run_rate_does_not_double_across_the_calendar_year() -> None:
    """The same goal asked in January and in December differs by the months, not 2x."""
    kwargs = dict(target=Decimal("230000"), target_year=2027, corpus=Decimal("0"))
    january = plan_goal(**kwargs, today=date(2026, 1, 10))
    december = plan_goal(**kwargs, today=date(2026, 12, 16))
    assert january.months == 23 and december.months == 12
    assert january.required_monthly == Decimal("10000.00")
    assert december.required_monthly == Decimal("19166.67")


def test_current_year_goal_early_in_the_year_is_planned_over_its_months() -> None:
    plan = plan_goal(
        target=Decimal("110000"),
        target_year=2026,
        corpus=Decimal("0"),
        today=date(2026, 1, 10),
    )
    assert plan.months == 11
    assert plan.required_monthly == Decimal("10000.00")


def test_label_says_arithmetic_not_forecast() -> None:
    lowered = LABEL.lower()
    assert "arithmetic" in lowered
    assert "not a forecast" in lowered
    assert "not financial advice" in lowered
