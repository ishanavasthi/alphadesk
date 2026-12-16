"""Goal arithmetic (issue #58) — a target, a year, and the run-rate it needs.

**This module computes; it does not forecast.** It answers two questions about a
goal the reader stated, and every number in the answer is a deterministic
function of that statement plus the corpus the snapshot history last measured:

- **what monthly run-rate the target needs** by the target year, and
- **what share of that run-rate** the reader's own monthly contribution is.

The walk itself is :func:`portfolio.projection.project`'s, never a second
implementation of it. The required run-rate is found by bisecting *against that
walk*: a candidate contribution is run through the same engine and the target
either falls out at the end or it does not. Contributions are monotonic in the
walk (every rupee lands and compounds at a positive factor), so the bisection
converges on the smallest paise amount whose own projection reaches the target.
That is slower than inverting the annuity formula by hand, and it is the point:
the number the card shows is exactly a number the engine reproduces.

Two labels are load-bearing, the same way they are for the projection:

- the assumed return is an assumption the caller stated (default: **no return**
  at all), not a view about markets;
- history supplies the **corpus only** and nothing else. No growth rate is
  inferred from it, no missing day is interpolated, and the response always
  carries the date of the snapshot it used.

Money is rounded to paise at every step (``Decimal``, never float), and every
division runs under this module's own precision so the same inputs produce the
same answer under any ambient decimal context.

Pure by construction: no I/O, no clock, no session. ``services/goals.py`` reads
the snapshot history and ``api/routes/goals.py`` serializes the result.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_CEILING, localcontext
from functools import wraps
from typing import Callable, Optional, ParamSpec, TypeVar

from portfolio.projection import (
    MAX_AMOUNT,
    MAX_YEARS,
    MONEY,
    MONTHS_PER_YEAR,
    PRECISION,
    monthly_rate,
    value_after,
)

#: The goal is answered against a corpus, and the answer is one of these.
STATUS_REACHED = "reached"
STATUS_ON_TRACK = "on_track"
STATUS_SHORT = "short"
STATUS_UNREACHABLE = "unreachable"
#: No corpus could be read, so there is nothing to measure the goal against.
STATUS_UNKNOWN = "unknown"

#: The one sentence every surface showing this arithmetic must carry. Defined
#: here so the API and its tests assert on the same string the card renders.
#: Deliberately says "financial advice" rather than "investment advice": the
#: connector-boundary grep treats `investment` as a vendor field name wherever
#: it appears in live code above the boundary, and a disclaimer is not worth a
#: second exemption in that guard.
LABEL = (
    "Goal arithmetic on the assumptions you chose \u2014 not a forecast of returns, "
    "and not financial advice."
)

#: Percentages are display figures: one decimal is all a share of a run-rate
#: needs, and keeping more would imply a precision the corpus does not have.
PERCENT = Decimal("0.1")

#: Bisection steps. The bracket starts at the target (up to ~₹10^12 here), so
#: 60 halvings resolve it far below one paise; the last step is a formality.
BISECTION_STEPS = 60

#: Loop guard for the bracket, not a market view: a target needing more than
#: this per month is a typo (or an assumption so negative that the honest answer
#: is "this does not close"), and the card says so rather than printing a
#: meaningless number.
SANITY_CAP = MAX_AMOUNT


class GoalError(ValueError):
    """A goal the arithmetic cannot honestly be run on."""


@dataclass(frozen=True)
class GoalPlan:
    """The goal as stated, plus every figure derived from it.

    ``required_monthly`` is ``None`` only when it could not honestly be
    computed (no time left, or beyond :data:`SANITY_CAP`); ``run_rate_pct`` is
    ``None`` whenever no contribution was stated, or nothing more is needed.
    """

    target: Decimal
    target_year: int
    #: Calendar years to the target year, for display only.
    years: int
    #: Whole months left to contribute in: the walk's actual horizon.
    months: int
    cagr_pct: Decimal
    corpus: Decimal
    monthly_contribution: Optional[Decimal]
    required_monthly: Optional[Decimal]
    #: What the same walk reaches at the target year with the stated
    #: contribution (zero if none was stated) — never a prediction, the same
    #: arithmetic the projection card draws.
    projected_value: Decimal
    #: Corpus as a share of the target. ``None`` for a zero target.
    progress_pct: Optional[Decimal]
    #: Stated contribution as a share of the required run-rate.
    run_rate_pct: Optional[Decimal]
    status: str
    note: Optional[str]


def goal_years(target_year: int, today: date) -> int:
    """Whole years from ``today`` to ``target_year``, or :class:`GoalError`.

    A past year is a typo, not a scenario; a horizon beyond the projection
    engine's own limit is refused here for the same reason it is refused there.
    ``target_year == today.year`` is allowed and answers ``0``. This is the
    display figure and the range check; the walk itself runs on
    :func:`goal_months`.
    """
    if target_year < today.year:
        raise GoalError(
            f"target_year cannot be before this year ({today.year}); got {target_year}"
        )
    years = target_year - today.year
    if years > MAX_YEARS:
        raise GoalError(
            f"target_year is more than {MAX_YEARS} years away; the projection "
            f"engine stops there. Got {target_year} from {today.year}."
        )
    return years


def goal_months(target_year: int, today: date) -> int:
    """Whole months left to contribute in before the end of ``target_year``.

    The goal is "by" the target year, so the deadline is its last day, and the
    month already under way does not count (contributions land at month end,
    and a part-month is not a full one). Counting months rather than calendar
    years keeps the run-rate stable across the year: asked in January or in
    December, a goal for next December needs the gap over 23 or 12 months, not
    over "one year" both times. Validated exactly like :func:`goal_years`.
    """
    years = goal_years(target_year, today)
    return years * MONTHS_PER_YEAR + (MONTHS_PER_YEAR - today.month)


def _final_value(
    corpus: Decimal, cagr_pct: Decimal, contribution: Decimal, months: int
) -> Decimal:
    """The engine's own answer for one set of assumptions."""
    return value_after(corpus, cagr_pct, contribution, months)


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _at_own_precision(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Run ``fn`` under this module's precision, whatever the caller's context.

    The projection makes the same promise by owning its walk's context: the
    same goal must produce the same paise in any process, and a hostile global
    `decimal` precision would otherwise move a quantize or a division.
    """

    @wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with localcontext() as ctx:
            ctx.prec = PRECISION
            return fn(*args, **kwargs)

    return wrapper


def _share(part: Decimal, whole: Decimal) -> Optional[Decimal]:
    """``part`` as a percent of ``whole``, or ``None`` when that is undefined."""
    if whole <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = PRECISION
        return (part * Decimal(100) / whole).quantize(PERCENT)


@_at_own_precision
def required_monthly(
    target: Decimal,
    corpus: Decimal,
    cagr_pct: Decimal,
    months: int,
) -> Optional[Decimal]:
    """The smallest monthly contribution whose projection reaches ``target``.

    Solved by bisection against :func:`portfolio.projection.project` itself, so
    the reported figure is one the engine reproduces rather than one a second
    formula believes. The search runs on whole paise, which is what makes
    "smallest" exact instead of approximately exact: a value rounded to paise
    after the fact could report a rupee amount one paise too high.

    Returns ``None`` when there is no time left to contribute in, or when the
    bracket passes :data:`SANITY_CAP` before it reaches.
    """
    if target <= corpus:
        return Decimal("0.00").quantize(MONEY)
    if months < 1:
        return None

    def reaches(paise: int) -> bool:
        return _final_value(corpus, cagr_pct, Decimal(paise) * MONEY, months) >= target

    lo = 0
    hi = int(
        (max(target, Decimal(1)) / MONEY).to_integral_value(rounding=ROUND_CEILING)
    )
    while not reaches(hi):
        hi *= 2
        if Decimal(hi) * MONEY > SANITY_CAP:
            return None
    for _ in range(BISECTION_STEPS):
        if hi - lo <= 1:
            break
        mid = (lo + hi) // 2
        if reaches(mid):
            hi = mid
        else:
            lo = mid
    amount = Decimal(hi) * MONEY
    return None if amount > SANITY_CAP else amount


@_at_own_precision
def plan_goal(
    *,
    target: Decimal,
    target_year: int,
    corpus: Decimal,
    today: date,
    cagr_pct: Decimal = Decimal(0),
    monthly_contribution: Optional[Decimal] = None,
) -> GoalPlan:
    """Measure a stated goal against a corpus, with no forecast anywhere.

    ``corpus`` is the latest captured total (the caller's job to read); this
    function never looks at history itself. ``cagr_pct`` defaults to **zero**:
    with no assumed return the run-rate is the plain gap divided over the months
    left, and nothing in the answer depends on a market view.
    """
    if not 0 <= target <= MAX_AMOUNT:
        raise GoalError(f"target must be between 0 and {MAX_AMOUNT}; got {target}")
    if corpus < 0:
        raise GoalError(f"corpus cannot be negative; got {corpus}")
    if monthly_contribution is not None and monthly_contribution < 0:
        raise GoalError(
            f"monthly_contribution cannot be negative; got {monthly_contribution}"
        )

    years = goal_years(target_year, today)
    months = goal_months(target_year, today)
    # Validate the return assumption even when there is no month to walk: a
    # -100% scenario is refused identically with and without a horizon.
    monthly_rate(cagr_pct)

    contribution = (
        None if monthly_contribution is None else monthly_contribution.quantize(MONEY)
    )
    reached = target == 0 or corpus >= target
    progress = None if target == 0 else _share(corpus, target)

    required: Optional[Decimal]
    run_rate: Optional[Decimal]
    note: Optional[str] = None

    if reached:
        required = Decimal("0.00").quantize(MONEY)
        projected = (
            corpus
            if months < 1
            else _final_value(corpus, cagr_pct, contribution or Decimal(0), months)
        )
        run_rate = None
        status = STATUS_REACHED
        note = (
            "The latest corpus already covers this target."
            if target > 0
            else "A zero target needs no run-rate."
        )
    elif months < 1:
        required = None
        projected = corpus
        run_rate = None
        status = STATUS_UNREACHABLE
        note = (
            "The target year has no full months left to contribute in, so this "
            "target can only be met by what you already hold."
        )
    else:
        required = required_monthly(target, corpus, cagr_pct, months)
        projected = _final_value(
            corpus, cagr_pct, contribution or Decimal(0), months
        )
        if required is None:
            run_rate = None
            status = STATUS_UNREACHABLE
            note = (
                "The monthly amount this target would need is beyond the card's "
                "sanity cap. Check the target, the year and the assumed return."
            )
        else:
            run_rate = (
                None
                if contribution is None or required == 0
                else _share(contribution, required)
            )
            status = STATUS_ON_TRACK if projected >= target else STATUS_SHORT

    return GoalPlan(
        target=target,
        target_year=target_year,
        years=years,
        months=months,
        cagr_pct=cagr_pct,
        corpus=corpus,
        monthly_contribution=contribution,
        required_monthly=required,
        projected_value=projected,
        progress_pct=progress,
        run_rate_pct=run_rate,
        status=status,
        note=note,
    )


__all__ = [
    "BISECTION_STEPS",
    "GoalError",
    "GoalPlan",
    "LABEL",
    "PERCENT",
    "SANITY_CAP",
    "STATUS_ON_TRACK",
    "STATUS_REACHED",
    "STATUS_SHORT",
    "STATUS_UNKNOWN",
    "STATUS_UNREACHABLE",
    "goal_months",
    "goal_years",
    "plan_goal",
    "required_monthly",
]
