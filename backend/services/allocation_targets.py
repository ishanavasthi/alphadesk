"""Allocation targets and drift against the latest captured day (issue #59).

The user says "I want 40% in mutual funds, and I will tolerate 5 points around
that"; this module stores that intent and compares it with the newest daily
snapshot. It is the feature that gives S1's daily rows a user-facing reason to
exist beyond a trend line.

**What "current percent" means.** A bucket's share is

    bucket holdings value / every readable holding's value × 100

i.e. a share of what the snapshot could itemise, not of `snapshot_days.total_value`.
The headline total deliberately includes buckets the holdings endpoint refuses
to enumerate (`US_STOCK_WALLET` is ~2.3% of the operator's portfolio, M1 §5), so
dividing by it would understate *every* bucket by that share and make a target
set summing to 100 unachievable by construction. The denominator used here sums
to 100 across the buckets a target can actually name, which is what makes
"target 40, current 46" a comparison and not an artefact.

**Partial days are skipped, not compared.** `snapshot_days.buckets_failed`
is NULL on a complete capture and a list of `{asset_type, reason}` otherwise.
A failed bucket's rows are missing from the denominator, so every *other*
bucket's share on that day is inflated (a 40% MF target reads +40 points when
the stocks bucket throttled). Comparing anything from such a day would raise
false alerts, so drift is computed from the **latest complete day** instead;
the skipped day's failures stay on the response (`partial`) and the note says
which day was compared. With no complete day at all, every targeted bucket is
`unknown` (reason ``partial_day``) and nothing is alerted on.

**Manual holdings and exclusions count the way the dashboard counts them.**
The user's manual fixed deposits (valued as of the compared day, from their
start date) and manual investments (from their `valued_on`) join their buckets;
holdings the user excluded leave theirs. That is what makes #65's re-entry flow
work: exclude the misreported vendor FD, enter it by hand, and the FD bucket
holds the manual figure. A failed manual read costs only that contribution.

**Nothing to measure is not "everything is under target".** With no readable
value at all (an empty day, or every row excluded) there is no share to take,
so every bucket is `unknown` (reason ``nothing_to_measure``) with no drift —
never ``0 - target``.

**Cause is never guessed.** A drift can come from the market moving or from the
user moving money, and telling them apart needs the flow series B1 has not built
yet. Every row therefore carries `cause="unattributed"` and the UI says when
attribution will exist. No heuristic ("a bucket went up, so it must be a
transfer") is applied here, deliberately.

Everything is `Decimal` end to end: the snapshot values are `Numeric`, the
targets are `Numeric`, and a percentage is rounded once, at the edge.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from datetime import date
from decimal import Decimal
from typing import Optional, Sequence

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import AllocationTarget, SnapshotDay, SnapshotHolding, utcnow
from services import exclusions, manual_fd, manual_investment
from tools.ind_money_auth import ensure_user_row

log = logging.getLogger(__name__)

#: Percentage points of drift a bucket may have before it is an alert, when the
#: user does not set a band per bucket. Five points is wide enough that ordinary
#: market movement does not shout, narrow enough that a real skew does not hide.
DEFAULT_BAND_PCT = Decimal("5.00")

#: Two decimals, the precision a percentage is read at -- and the migration's
#: `Numeric(5, 2)` column.
_PCT_QUANTUM = Decimal("0.01")

#: What every row says about why it drifted, until B1's flow series exists.
#: A fixed string, not `None`, so "we did not attribute this" is an explicit
#: statement rather than a field somebody forgot to fill in.
CAUSE_UNATTRIBUTED = "unattributed"

#: One-line honest copy for the UI. Lives here so the API and the card cannot
#: drift into two different promises about when attribution arrives.
ATTRIBUTION_NOTE = (
    "Transfer vs market attribution arrives with flow-aware net worth."
)

#: Row states. `alert` is the only one that means "outside your band".
ALERT = "alert"
WITHIN = "within"
UNKNOWN = "unknown"
NO_TARGET = "no_target"

#: Why a bucket's reading is unknown, beyond a failed bucket's own reason.
REASON_NO_SNAPSHOT = "no_snapshot"
REASON_PARTIAL_DAY = "partial_day"
REASON_NOTHING_TO_MEASURE = "nothing_to_measure"


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TargetEntry:
    """One target as a write supplies it. `band_pct=None` means the default."""

    bucket_key: str
    target_pct: Decimal
    band_pct: Optional[Decimal] = None

    @property
    def effective_band(self) -> Decimal:
        return DEFAULT_BAND_PCT if self.band_pct is None else self.band_pct


async def list_targets(
    session: AsyncSession, user_id: str
) -> list[AllocationTarget]:
    """``user_id``'s targets, in bucket order so a response is stable."""
    rows = await session.execute(
        select(AllocationTarget)
        .where(AllocationTarget.user_id == user_id)
        .order_by(AllocationTarget.bucket_key)
    )
    return list(rows.scalars().all())


async def replace_targets(
    session: AsyncSession, user_id: str, entries: Sequence[TargetEntry]
) -> list[AllocationTarget]:
    """Replace ``user_id``'s whole target set, atomically.

    One transaction: delete then insert then commit. A failure anywhere in it
    leaves the previous set exactly as it was -- never half the old set and half
    the new. An empty ``entries`` is a valid write and means "clear my targets".
    """
    await ensure_user_row(session, user_id)
    try:
        await session.execute(
            sa_delete(AllocationTarget).where(AllocationTarget.user_id == user_id)
        )
        now = utcnow()
        for entry in entries:
            session.add(
                AllocationTarget(
                    user_id=user_id,
                    bucket_key=entry.bucket_key,
                    target_pct=entry.target_pct,
                    band_pct=entry.band_pct,
                    updated_at=now,
                )
            )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        # A duplicate bucket is a 422 at the API; reaching here means the set
        # was not validated. The old set is intact after the rollback.
        raise
    return await list_targets(session, user_id)


# --------------------------------------------------------------------------- #
# Drift
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DriftBucket:
    """One bucket: where it is, where the user wanted it, and the gap.

    ``current_pct`` is ``None`` exactly when the reading is unknown (a failed
    bucket on the latest day, or no snapshot at all) -- never 0, which would be
    a claim about the money.
    """

    bucket_key: str
    target_pct: Optional[Decimal]
    band_pct: Decimal
    current_pct: Optional[Decimal]
    current_value: Optional[Decimal]
    drift_pct: Optional[Decimal]
    status: str
    #: Why the reading is unknown, in our own vocabulary, when it is.
    partial_reason: Optional[str] = None
    cause: str = CAUSE_UNATTRIBUTED


@dataclass(frozen=True)
class DriftReport:
    """What `/portfolio/drift` serializes. An empty bucket list is an answer."""

    as_of: Optional[date]
    buckets: tuple[DriftBucket, ...] = ()
    #: Buckets the day could not read, straight off `snapshot_days.buckets_failed`.
    partial: tuple[dict[str, str], ...] = ()
    note: Optional[str] = None


def _q(value: Decimal) -> Decimal:
    return value.quantize(_PCT_QUANTUM)


def _failures(day: SnapshotDay) -> dict[str, str]:
    failed: dict[str, str] = {}
    for failure in day.buckets_failed or []:
        if isinstance(failure, dict):
            failed[str(failure.get("asset_type"))] = str(failure.get("reason") or "failed")
    return failed


def _all_unknown(
    targets: dict[str, AllocationTarget], reason: str
) -> tuple[DriftBucket, ...]:
    return tuple(
        DriftBucket(
            bucket_key=key,
            target_pct=row.target_pct,
            band_pct=row.band_pct if row.band_pct is not None else DEFAULT_BAND_PCT,
            current_pct=None,
            current_value=None,
            drift_pct=None,
            status=UNKNOWN,
            partial_reason=reason,
        )
        for key, row in sorted(targets.items())
    )


async def _manual_by_bucket(
    session: AsyncSession, user_id: str, day: date
) -> dict[str, Decimal]:
    """Manual FDs and investments that existed on ``day``, per bucket.

    Each system degrades on its own, like `history_points`: a failed read
    costs that contribution, never the report.
    """
    out: dict[str, Decimal] = {}
    try:
        fd_total = Decimal(0)
        for fd in await manual_fd.list_fds(session, user_id):
            if fd.start_date <= day:
                fd_total += manual_fd.value_row(fd, day).current_value
        if fd_total:
            out["FD"] = out.get("FD", Decimal(0)) + fd_total
    except Exception:  # noqa: BLE001 - additive, never fatal
        log.warning("drift: manual deposits unavailable", exc_info=True)
    try:
        rows = await manual_investment.list_investments(session, user_id)
    except Exception:  # noqa: BLE001 - additive, never fatal
        log.warning("drift: manual investments unavailable", exc_info=True)
        rows = []
    for row in rows:
        if row.valued_on > day:
            continue
        key = manual_investment.kind_for(row.kind).asset_type.value
        out[key] = out.get(key, Decimal(0)) + Decimal(row.current_value)
    return out


async def drift_report(session: AsyncSession, user_id: str) -> DriftReport:
    """Compare the user's targets with their latest **complete** captured day."""
    # Read the exclusion set first: a failed read rolls the session back, and
    # that must not expire rows loaded afterwards (same order as movers).
    ignored = await exclusions.safe_excluded_keys(session, user_id)

    latest = await session.scalar(
        select(SnapshotDay)
        .where(SnapshotDay.user_id == user_id)
        .order_by(SnapshotDay.captured_on.desc())
        .limit(1)
    )
    targets = {row.bucket_key: row for row in await list_targets(session, user_id)}
    if latest is None:
        return DriftReport(
            as_of=None,
            buckets=_all_unknown(targets, REASON_NO_SNAPSHOT),
            note=(
                "No daily snapshot has been captured yet, so there is nothing "
                "to compare your targets against. The first capture starts it."
            ),
        )

    latest_failed = _failures(latest)
    partial = tuple(
        {"asset_type": key, "reason": reason} for key, reason in sorted(latest_failed.items())
    )
    note: Optional[str] = None
    day = latest
    if latest_failed:
        # A partial day inflates every readable bucket's share, so it is never
        # compared. Fall back to the newest day that read every bucket.
        day = await session.scalar(
            select(SnapshotDay)
            .where(
                SnapshotDay.user_id == user_id,
                SnapshotDay.captured_on < latest.captured_on,
                SnapshotDay.buckets_failed.is_(None),
            )
            .order_by(SnapshotDay.captured_on.desc())
            .limit(1)
        )
        if day is None:
            return DriftReport(
                as_of=latest.captured_on,
                buckets=_all_unknown(targets, REASON_PARTIAL_DAY),
                partial=partial,
                note=(
                    f"The snapshot of {latest.captured_on.isoformat()} could not read "
                    "every bucket, and no earlier day did either, so shares cannot "
                    "be compared without inflating the rest."
                ),
            )
        note = (
            f"The snapshot of {latest.captured_on.isoformat()} could not read every "
            f"bucket, so this compares the latest complete day, "
            f"{day.captured_on.isoformat()}."
        )

    holdings = (
        await session.execute(
            select(SnapshotHolding).where(SnapshotHolding.snapshot_id == day.id)
        )
    ).scalars().all()

    per_bucket: dict[str, Decimal] = {}
    for holding in holdings:
        if (holding.source, holding.external_id) in ignored:
            continue
        value = holding.current_value or Decimal(0)
        per_bucket[holding.asset_type] = (
            per_bucket.get(holding.asset_type, Decimal(0)) + value
        )
    for key, value in (await _manual_by_bucket(session, user_id, day.captured_on)).items():
        per_bucket[key] = per_bucket.get(key, Decimal(0)) + value
    readable_total = sum(per_bucket.values(), Decimal(0))

    if readable_total <= 0:
        return DriftReport(
            as_of=day.captured_on,
            buckets=_all_unknown(targets, REASON_NOTHING_TO_MEASURE),
            partial=partial,
            note=note,
        )

    keys = sorted(set(targets) | set(per_bucket))
    buckets: list[DriftBucket] = []
    for key in keys:
        target = targets.get(key)
        target_pct = target.target_pct if target is not None else None
        band = (
            target.band_pct
            if target is not None and target.band_pct is not None
            else DEFAULT_BAND_PCT
        )
        value = per_bucket.get(key)
        # A bucket the complete day valued at nothing really holds 0% — that
        # is a reading, unlike a failed bucket or an empty day.
        current = _q((value or Decimal(0)) / readable_total * Decimal(100))
        if target_pct is None:
            buckets.append(
                DriftBucket(
                    bucket_key=key,
                    target_pct=None,
                    band_pct=band,
                    current_pct=current,
                    current_value=value,
                    drift_pct=None,
                    status=NO_TARGET,
                )
            )
            continue
        drift = _q(current - target_pct)
        buckets.append(
            DriftBucket(
                bucket_key=key,
                target_pct=target_pct,
                band_pct=band,
                current_pct=current,
                current_value=value,
                drift_pct=drift,
                # Strictly beyond the band: exactly at it is inside, which is
                # what "may drift within 5 points" means to the person who set it.
                status=ALERT if abs(drift) > band else WITHIN,
            )
        )

    return DriftReport(
        as_of=day.captured_on,
        buckets=tuple(buckets),
        partial=partial,
        note=note,
    )


__all__ = [
    "ALERT",
    "ATTRIBUTION_NOTE",
    "CAUSE_UNATTRIBUTED",
    "DEFAULT_BAND_PCT",
    "DriftBucket",
    "DriftReport",
    "NO_TARGET",
    "REASON_NOTHING_TO_MEASURE",
    "REASON_NO_SNAPSHOT",
    "REASON_PARTIAL_DAY",
    "TargetEntry",
    "UNKNOWN",
    "WITHIN",
    "drift_report",
    "list_targets",
    "replace_targets",
]
