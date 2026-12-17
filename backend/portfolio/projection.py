"""Scenario arithmetic for the portfolio projection (issue #57).

**This module computes; it does not forecast.** Every number it returns is a
deterministic function of the assumptions the user chose — an opening corpus, an
annual growth assumption, a monthly contribution and a horizon. There is no
model, no market data and no per-instrument reasoning anywhere in it, which is
the whole product rule (`V2_PLAN.md` §8.3, `BACKLOG.md` §"Portfolio
projection"): a projection is labelled arithmetic on chosen assumptions, never
an AI prediction of returns.

The arithmetic, stated once so the UI and the API can only repeat it:

- The annual assumption is a **CAGR**, so the monthly rate is the one that
  compounds to it: ``(1 + g)^(1/12) - 1``, not ``g/12``. A user who picks 12%
  sees 12% a year, not 12.68%.
- Contributions land at the **end of each month**: ``V ← V·(1 + r) + C``.
  The first contribution therefore earns nothing in its own month.
- Money is rounded to **paise at every step** (`Decimal`, never float), so the
  same inputs always produce byte-identical output.

Pure by construction: no I/O, no clock, no session. The HTTP surface
(`api/routes/projection.py`) only parses the assumptions and serializes the
result.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, DecimalException, localcontext

#: Working precision for the monthly rate and every step of the walk. Wide
#: enough that the paise rounding below is the only visible rounding.
PRECISION = 28

#: Money rounds to paise at every step, as money does.
MONEY = Decimal("0.01")

MONTHS_PER_YEAR = 12

#: The assumptions are typed by a person, so the ranges are guards against a
#: typo (a 900% CAGR, a 400-year horizon), not a view about markets.
MAX_YEARS = 40
#: :func:`value_after`'s ceiling: ``MAX_YEARS`` plus the rest of a started year.
MAX_MONTHS = (MAX_YEARS + 1) * 12
MIN_CAGR_PCT = Decimal("-99")
MAX_CAGR_PCT = Decimal("100")
#: Ceiling on the corpus and on the monthly contribution: ₹1 lakh crore, far
#: past any personal portfolio. It keeps the worst case (100% a year for 40
#: years) inside ``PRECISION`` digits at paise.
MAX_AMOUNT = Decimal("1000000000000")

#: The one sentence every surface showing this series must carry. Defined here
#: so the API and its tests assert on the same string the card renders.
LABEL = (
    "Scenario arithmetic on the assumptions you chose \u2014 not an AI prediction "
    "of returns, and not financial advice."
)

#: When contributions enter the walk. Echoed in the API response so the
#: convention is visible to a reader, not buried in this docstring.
CONTRIBUTION_TIMING = "end_of_month"


class ProjectionError(ValueError):
    """An assumption the arithmetic cannot honestly be run on."""


@dataclass(frozen=True)
class ProjectionPoint:
    """One year of the series. ``year=0`` is today, before anything moves.

    ``growth`` is the part of ``value`` the assumed return produced:
    ``value - opening corpus - contributed``. It is negative under a negative
    assumption, and that is a real answer, not an error.
    """

    year: int
    value: Decimal
    contributed: Decimal
    growth: Decimal


@dataclass(frozen=True)
class Projection:
    """The assumptions as run, plus the year-by-year series."""

    corpus: Decimal
    cagr_pct: Decimal
    monthly_contribution: Decimal
    years: int
    monthly_rate: Decimal
    points: tuple[ProjectionPoint, ...]


def monthly_rate(cagr_pct: Decimal) -> Decimal:
    """The monthly rate that compounds to ``cagr_pct`` over a year.

    Raises :class:`ProjectionError` outside ``(MIN_CAGR_PCT, MAX_CAGR_PCT]``:
    at -100% the corpus is gone and the compounding base is zero; near it and
    beyond 100% the arithmetic stops describing anything a person could have
    meant. The request schema uses the same constants.
    """
    if not MIN_CAGR_PCT < cagr_pct <= MAX_CAGR_PCT:
        raise ProjectionError(
            f"cagr_pct must be greater than {MIN_CAGR_PCT} and at most "
            f"{MAX_CAGR_PCT}; got {cagr_pct}"
        )
    growth = Decimal(1) + cagr_pct / Decimal(100)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        # Effective, not nominal: (1 + g)^(1/12) - 1, via ln/exp so Decimal
        # keeps the whole computation exact-to-precision.
        return (growth.ln() / Decimal(MONTHS_PER_YEAR)).exp() - Decimal(1)


def project(
    corpus: Decimal,
    cagr_pct: Decimal,
    monthly_contribution: Decimal = Decimal(0),
    years: int = 10,
) -> Projection:
    """Walk the assumptions month by month and slice the result by year.

    Returns ``years + 1`` points: today (year 0) and the end of every year
    after it. Raises :class:`ProjectionError` for assumptions outside the
    documented ranges; a zero corpus, zero contribution or zero assumption is
    a valid scenario and answers plainly.
    """
    if not 0 <= corpus <= MAX_AMOUNT:
        raise ProjectionError(f"corpus must be between 0 and {MAX_AMOUNT}; got {corpus}")
    if not 0 <= monthly_contribution <= MAX_AMOUNT:
        raise ProjectionError(
            f"monthly_contribution must be between 0 and {MAX_AMOUNT}; "
            f"got {monthly_contribution}"
        )
    if not 1 <= years <= MAX_YEARS:
        raise ProjectionError(f"years must be between 1 and {MAX_YEARS}; got {years}")

    rate = monthly_rate(cagr_pct)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        contribution = monthly_contribution.quantize(MONEY)
        opening = corpus.quantize(MONEY)
        points = [
            ProjectionPoint(year=0, value=opening, contributed=Decimal(0), growth=Decimal(0))
        ]
        steps = _walk(opening, contribution, years * MONTHS_PER_YEAR, rate)
        for month, value, contributed in steps:
            if month % MONTHS_PER_YEAR == 0:
                points.append(
                    ProjectionPoint(
                        year=month // MONTHS_PER_YEAR,
                        value=value,
                        contributed=contributed,
                        growth=value - opening - contributed,
                    )
                )

    return Projection(
        corpus=opening,
        cagr_pct=cagr_pct,
        monthly_contribution=contribution,
        years=years,
        monthly_rate=rate,
        points=tuple(points),
    )


def value_after(
    corpus: Decimal,
    cagr_pct: Decimal,
    monthly_contribution: Decimal,
    months: int,
) -> Decimal:
    """The same walk as :func:`project`, stopped after ``months`` months.

    For callers whose horizon is not a whole number of years (a goal dated to
    a year, asked mid-year). ``months == 0`` is the opening corpus. The bounds
    are :func:`project`'s, with one extra year of months of slack so a goal
    ``MAX_YEARS`` calendar years out can still be walked to its year end.
    """
    if not 0 <= corpus <= MAX_AMOUNT:
        raise ProjectionError(f"corpus must be between 0 and {MAX_AMOUNT}; got {corpus}")
    if not 0 <= monthly_contribution <= MAX_AMOUNT:
        raise ProjectionError(
            f"monthly_contribution must be between 0 and {MAX_AMOUNT}; "
            f"got {monthly_contribution}"
        )
    if not 0 <= months <= MAX_MONTHS:
        raise ProjectionError(f"months must be between 0 and {MAX_MONTHS}; got {months}")
    rate = monthly_rate(cagr_pct)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        opening = corpus.quantize(MONEY)
        contribution = monthly_contribution.quantize(MONEY)
    steps = _walk(opening, contribution, months, rate)
    return steps[-1][1] if steps else opening


def _walk(
    opening: Decimal, contribution: Decimal, months: int, rate: Decimal
) -> list[tuple[int, Decimal, Decimal]]:
    """``(month, value, contributed)`` after each month, at paise, end-of-month."""
    steps: list[tuple[int, Decimal, Decimal]] = []
    try:
        with localcontext() as ctx:
            ctx.prec = PRECISION
            one = Decimal(1)
            value = opening
            contributed = Decimal(0)
            for month in range(1, months + 1):
                value = (value * (one + rate) + contribution).quantize(MONEY)
                contributed = (contributed + contribution).quantize(MONEY)
                steps.append((month, value, contributed))
    except DecimalException as exc:
        # Belt and braces behind the bounds: an answer too large to carry at
        # paise is a bad assumption, never a crash.
        raise ProjectionError("the projected value is too large to compute") from exc
    return steps


__all__ = [
    "CONTRIBUTION_TIMING",
    "LABEL",
    "MAX_AMOUNT",
    "MAX_CAGR_PCT",
    "MAX_MONTHS",
    "MAX_YEARS",
    "MIN_CAGR_PCT",
    "Projection",
    "ProjectionError",
    "ProjectionPoint",
    "monthly_rate",
    "project",
    "value_after",
]
