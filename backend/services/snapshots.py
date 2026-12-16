"""Daily portfolio snapshots — capture, read back, prune (card S1).

**A missed snapshot can never be backfilled.** The source is point-in-time: it
answers "what is your net worth *now*" and nothing else. No payload carries a
date (C2), there is no historical endpoint, and no amount of durable storage
invents a row for a day the job never ran. So every decision in this module is
about surviving an *acquisition* failure, not a storage failure:

- three independent nets fire at the same day (the 23:45 IST cron, the ~01:00
  IST retry, and an opportunistic capture when someone opens the dashboard),
  all three converging on one row through one idempotency key;
- one user's dead link, one throttled bucket or one failed FX call degrades that
  part and writes the rest, because a partial snapshot is worth infinitely more
  than the nothing that is the alternative;
- the day a capture *is* attributed to comes from a single helper
  (:func:`attributed_day`) rather than from `date.today()` anywhere, so a run
  that slips past midnight IST still lands on the day it was meant for.

Everything that touches the source goes through the M1 connector interface —
this module never imports `tools/ind_money.py` and no vendor field name appears
in it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

import httpx
from sqlalchemy import delete, distinct, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import (
    BrokerLink,
    SnapshotDay,
    SnapshotHolding,
    SnapshotRaw,
    User,
    utcnow,
)
from db.session import ENV_VAR as DATABASE_URL_ENV
from db.session import get_sessionmaker
from portfolio.connectors import LOCAL_USER_ID, PortfolioConnector
from portfolio.errors import (
    NotLinked,
    PortfolioSourceError,
    RateLimited,
    UnsupportedAssetType,
)
from portfolio.models import AssetType, Holding, PortfolioSnapshot
from services import exclusions

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Calendar-day attribution — the one IST helper, used everywhere
# --------------------------------------------------------------------------- #
#: India Standard Time as a **fixed** UTC offset.
#:
#: Deliberately not `zoneinfo.ZoneInfo("Asia/Kolkata")`: India has observed no
#: daylight saving since 1945, so the offset is a constant, and depending on the
#: tz database would make attribution depend on whether the runtime image
#: happens to ship one. A snapshot landing on the wrong day because a slim
#: container has no `/usr/share/zoneinfo` is exactly the silent failure this
#: module exists to prevent.
IST = timezone(timedelta(hours=5, minutes=30), name="IST")

#: Runs before this IST hour are attributed to the **previous** IST calendar
#: day.
#:
#: The primary capture is ~23:45 IST (after mutual-fund NAVs publish ~23:00),
#: with a retry ~01:00 IST. Without a cutoff the retry would file itself under
#: tomorrow and the day it was retrying would stay empty forever. 06:00 is far
#: enough past the retry to cover a badly-delayed GitHub cron — schedules there
#: are explicitly best-effort — and far enough before the next primary run that
#: it can never swallow a real day.
ATTRIBUTION_CUTOFF_HOUR = 6


def attributed_day(now: datetime) -> date:
    """The IST calendar day a capture taken at ``now`` belongs to.

    ``now`` must be timezone-aware. A naive datetime is rejected rather than
    assumed to be UTC or local: guessing here is how a snapshot silently lands
    on the wrong day, and a wrong day cannot be corrected later because the
    source cannot be asked again.
    """
    if now.tzinfo is None:
        raise ValueError(
            "attributed_day() needs a timezone-aware datetime — a naive one "
            "would be attributed from server-local or UTC 'today', which is the "
            "exact bug the IST cutoff exists to prevent"
        )
    ist = now.astimezone(IST)
    if ist.hour < ATTRIBUTION_CUTOFF_HOUR:
        return (ist - timedelta(days=1)).date()
    return ist.date()


def last_expected_day(now: datetime) -> date:
    """The newest attributed day a capture is definitely *due* for by ``now``.

    One day behind :func:`attributed_day`, and that gap is the point. While the
    current attributed day is ``A`` — i.e. from 06:00 IST on ``A`` until 06:00
    IST on ``A+1`` — ``A``'s own capture has not necessarily happened yet: it
    runs at 23:45 IST on ``A``, near the end of that window, and may retry at
    ~01:00 IST. ``A-1``'s capture, by contrast, had both its chances. Expecting
    ``A`` would make the banner shout at breakfast every single morning, which
    trains the reader to ignore it — and a staleness banner nobody reads is
    worse than none.
    """
    return attributed_day(now) - timedelta(days=1)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# USD/INR reference rate
# --------------------------------------------------------------------------- #
#: Keyless ECB reference rate (operator decision, 2026-08-15). Shape:
#: ``{"date": "2026-08-14", "base": "USD", "quote": "INR", "rate": 87.4}``.
FX_URL = "https://api.frankfurter.dev/v2/rate/USD/INR"
FX_TIMEOUT_SECONDS = 10.0

FxFetcher = Callable[[], Awaitable[Optional[Decimal]]]


async def fetch_usd_inr(*, timeout: float = FX_TIMEOUT_SECONDS) -> Optional[Decimal]:
    """The day's USD/INR reference rate, or ``None`` on any failure.

    **This function must never raise.** The rate is display math for the
    US-exposure badge (M1 §4 — holdings stay vendor-INR and are never re-summed
    through it); the snapshot is data that cannot be re-acquired. Trading the
    second for the first would be an obviously bad bargain, so every failure —
    DNS, timeout, 5xx, a reshaped body, a non-numeric rate — degrades to NULL
    and a log line.

    ECB publishes once per working day (~20:30 IST), so the 23:45 IST run gets
    same-day data and a weekend run stores the most recent published rate. That
    is the correct answer for a weekend, not a stale one: no rate was published.
    """
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(FX_URL)
            response.raise_for_status()
            body = response.json()
        rate = Decimal(str(body["rate"]))
        if not rate.is_finite() or rate <= 0:
            raise ValueError(f"implausible rate: {rate}")
        return rate
    except Exception as exc:  # noqa: BLE001 - the FX call may never fail a capture
        log.warning("USD/INR fetch failed (%s: %s); storing NULL", type(exc).__name__, exc)
        return None


# --------------------------------------------------------------------------- #
# Report types
# --------------------------------------------------------------------------- #
#: What happened to one user in one capture run. `reason` is always one of our
#: own fixed strings — never a source-supplied message, which can quote payload
#: fragments and would end up in an HTTP response body.
CAPTURED = "captured"
ALREADY_CAPTURED = "already_captured"
SKIPPED = "skipped"
FAILED = "failed"
#: A manual recapture replaced the day's earlier reading (`replace=True`).
RECAPTURED = "recaptured"

#: Why a recapture was refused while the earlier reading was kept.
PARTIAL_RECAPTURE = "partial_recapture"


#: Why one bucket's rows could not be read. Our own vocabulary, never the
#: source's message text.
BUCKET_THROTTLED = "throttled"
BUCKET_UNSUPPORTED = "unsupported"
BUCKET_SOURCE_ERROR = "source_error"
BUCKET_VANISHED = "vanished"
#: A bucket the most recent prior snapshot held rows for, but which this run
#: could neither value nor enumerate — the vendor silently omitted it (issue
#: #65: FD absent from `assets` on 2026-08-18, then back the next day). Read
#: as "sold everything", a partial day passes for complete and the phantom
#: dip enters history; recorded as a failure instead. A genuine same-day
#: sell-off flags once too — snapshots alone cannot tell the two apart, and
#: an ambiguous day marked partial is honest where a silent one is not.


@dataclass(frozen=True)
class BucketFailure:
    """One asset type the snapshot reported but whose rows could not be read.

    Persisted, not merely reported. Without a stored record, a day captured with
    an unreadable bucket is **indistinguishable from a day where that bucket was
    genuinely empty** — the rows are absent either way, and "you held no mutual
    funds on the 14th" is a false statement about somebody's money rather than a
    missing log line.
    """

    asset_type: str
    reason: str

    def as_dict(self) -> dict[str, str]:
        return {"asset_type": self.asset_type, "reason": self.reason}


@dataclass(frozen=True)
class UserOutcome:
    user_id: str
    status: str
    captured_on: date
    reason: Optional[str] = None
    holdings: int = 0
    #: Buckets the snapshot reported but whose rows could not be read. The day
    #: is still written — `total_value` is the figure history is drawn from, and
    #: it comes from the snapshot call, not from these — and the list is stored
    #: on the row (`snapshot_days.buckets_failed`) so the partiality outlives
    #: this response.
    buckets_failed: tuple[BucketFailure, ...] = ()
    #: True when the day's row exists but carries no FX rate.
    fx_missing: bool = False
    #: The day's stored reading *before* this call: set when the day already had
    #: one — the reading an ``already_captured`` kept, or a recapture replaced.
    previous_total: Optional[Decimal] = None
    previous_captured_at: Optional[datetime] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "status": self.status,
            "reason": self.reason,
            "holdings": self.holdings,
            "buckets_failed": [f.as_dict() for f in self.buckets_failed],
            "fx_missing": self.fx_missing,
        }


@dataclass(frozen=True)
class CaptureReport:
    captured_on: date
    outcomes: tuple[UserOutcome, ...] = field(default_factory=tuple)

    @property
    def users_captured(self) -> int:
        return sum(1 for o in self.outcomes if o.status in (CAPTURED, RECAPTURED))

    @property
    def skipped(self) -> int:
        """Users deliberately not captured — a dead link, or already done today.

        Separated from `errors` because an operator reading a red run needs to
        know whether something is broken or whether the retry simply had nothing
        to do.
        """
        return sum(1 for o in self.outcomes if o.status in (SKIPPED, ALREADY_CAPTURED))

    @property
    def errors(self) -> int:
        return sum(1 for o in self.outcomes if o.status == FAILED)

    def as_dict(self) -> dict[str, Any]:
        return {
            "captured_on": self.captured_on.isoformat(),
            "users_captured": self.users_captured,
            "skipped": self.skipped,
            "errors": self.errors,
            "details": [o.as_dict() for o in self.outcomes],
        }


# --------------------------------------------------------------------------- #
# Capture
# --------------------------------------------------------------------------- #
#: Seconds between per-bucket source calls.
#:
#: The source allows 15 calls/min per tool and 30/min overall. A capture makes
#: one snapshot call plus one holdings call per non-empty bucket — well inside
#: both tiers on any plausible portfolio — so this is politeness and headroom,
#: not a workaround. It also means a capture running while somebody is loading
#: the dashboard does not push the two of them over the line together.
CALL_SPACING_SECONDS = 1.5

#: Longest we will sit on a throttle for one bucket before giving it up for this
#: run. The connector has already retried on the source's own schedule by the
#: time a `RateLimited` reaches us.
MAX_THROTTLE_WAIT_SECONDS = 30.0


def _capture_buckets(snapshot: PortfolioSnapshot) -> list[AssetType]:
    """The asset types worth asking for holdings on.

    Two filters, both of which save a call that could only ever come back empty
    or refused:

    - **non-empty only.** A bucket the snapshot values at zero (or does not
      value at all) has nothing to enumerate. Walking the full 16-member enum
      would spend most of a per-tool minute learning that.
    - **no `UNKNOWN`.** IND Money reports buckets its own holdings endpoint
      refuses — `US_STOCK_WALLET` is ~2.3% of the operator's portfolio — so the
      call is a guaranteed `UnsupportedAssetType`. Its value is already inside
      `total_value` and its payload is already in `snapshot_raw`; asking again
      would only burn budget. This is also precisely why the holdings rows do
      not sum to the total, and nothing here asserts that they do.
    """
    seen: dict[AssetType, None] = {}
    for slice_ in snapshot.by_asset_type:
        asset_type = slice_.asset_type
        if asset_type is None or asset_type is AssetType.UNKNOWN:
            continue
        if slice_.current_value is None or slice_.current_value <= 0:
            continue
        seen.setdefault(asset_type, None)
    return list(seen)


async def _ensure_user(session: AsyncSession, user_id: str) -> None:
    """Make sure a `users` row exists, idempotently.

    Done in the capture path rather than by hand because `snapshot_days.user_id`
    is a real FK: without the row the very first capture on a fresh database
    fails on a constraint, and "run this INSERT once before the cron starts" is
    a setup step somebody will forget at 23:45 on the night it matters.
    """
    await session.execute(
        pg_insert(User)
        .values(id=user_id, created_at=utcnow())
        .on_conflict_do_nothing(index_elements=[User.id])
    )


async def _day_exists(session: AsyncSession, user_id: str, day: date) -> bool:
    found = await session.scalar(
        select(SnapshotDay.id).where(
            SnapshotDay.user_id == user_id, SnapshotDay.captured_on == day
        )
    )
    return found is not None


async def _existing_day(
    session: AsyncSession, user_id: str, day: date
) -> Optional[SnapshotDay]:
    return await session.scalar(
        select(SnapshotDay).where(
            SnapshotDay.user_id == user_id, SnapshotDay.captured_on == day
        )
    )


def _holding_row(snapshot_id: int, holding: Holding) -> SnapshotHolding:
    return SnapshotHolding(
        snapshot_id=snapshot_id,
        source=holding.source,
        external_id=holding.external_id,
        asset_type=holding.asset_type.value,
        # Frozen with the row, not looked up later: the only other copy lives in
        # `snapshot_raw`, which is pruned at 90 days (card B8).
        name=holding.name,
        symbol=holding.symbol,
        isin=holding.isin,
        units=holding.units,
        avg_cost=holding.avg_cost,
        # None means unknown cost basis, and stays None. Storing 0 here would
        # resurrect the fabricated ±100% return M1 spent a card eliminating.
        invested_amount=holding.invested_amount,
        current_price=holding.current_price,
        current_value=holding.current_value,
        currency=holding.currency,
    )


async def _prior_bucket_types(
    session: AsyncSession, user_id: str, day
) -> set[str]:
    """Asset types holding rows on the most recent captured day before ``day``.

    The comparator for vanish detection: a bucket with rows then and nothing
    now is ambiguous (vendor omission vs genuine sell-off), and the day is
    marked partial rather than trusted. No prior day — the first capture ever,
    or a fresh user — means nothing to compare against, never a failure.
    """
    prev_id = (
        await session.execute(
            select(SnapshotDay.id)
            .where(SnapshotDay.user_id == user_id, SnapshotDay.captured_on < day)
            .order_by(SnapshotDay.captured_on.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if prev_id is None:
        return set()
    rows = (
        await session.execute(
            select(distinct(SnapshotHolding.asset_type)).where(
                SnapshotHolding.snapshot_id == prev_id
            )
        )
    ).scalars()
    return set(rows.all())


async def capture_user(
    session: AsyncSession,
    user_id: str,
    *,
    connector: PortfolioConnector,
    now: Optional[datetime] = None,
    # `fx` and `call_spacing` resolve to the module globals at *call* time, not
    # at import time: bound as defaults they would be frozen into the function
    # object, and a caller (or a test) could never redirect the FX fetch or drop
    # the pacing without rewriting every call site.
    fx: Optional[FxFetcher] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    call_spacing: Optional[float] = None,
    replace: bool = False,
) -> UserOutcome:
    """Capture one user's portfolio for the attributed day, or report why not.

    Idempotent per ``(user_id, captured_on)``, and when a day already exists the
    **first** capture wins. That is the deliberate choice: the primary run at
    23:45 IST is the one timed to sit after the NAV publish, so it is the truest
    reading of that day. A retry at 01:00 IST re-reading prices that have since
    moved would overwrite the good number with a worse one — the retry exists to
    rescue a day with *no* row, not to improve one that has one.

    The idempotency is enforced twice: a read first (cheap, and it avoids
    spending source calls on a day already captured) and the unique constraint
    second (correct, and it is what survives two runs racing).

    **``replace=True`` is the one exception, and only a person asks for it.**
    The source's freshness is not a function of the clock — IND Money serves a
    stale bank balance until the user refreshes it in their app — so a reader
    who has just done that may replace the day's reading with a new one. The
    source is read *before* the stored row is touched, so a failed read keeps
    the earlier reading, and a complete day is never replaced by a partial one.
    The scheduled runs and the page-open capture never pass it.
    """
    now = now or _now_utc()
    fx = fx or fetch_usd_inr
    call_spacing = CALL_SPACING_SECONDS if call_spacing is None else call_spacing
    day = attributed_day(now)

    existing = await _existing_day(session, user_id, day)
    previous_total = existing.total_value if existing is not None else None
    previous_at = existing.captured_at if existing is not None else None
    if existing is not None and not replace:
        return UserOutcome(
            user_id=user_id,
            status=ALREADY_CAPTURED,
            captured_on=day,
            previous_total=previous_total,
            previous_captured_at=previous_at,
        )

    # ----------------------------------------------------------- acquisition
    raws: list[tuple[str, dict[str, Any]]] = []
    try:
        snapshot = await connector.fetch_snapshot(user_id)
    except NotLinked as exc:
        # A dead link is a fact about that user, not a failure of the run. It
        # must never abort the batch or turn the workflow red — otherwise one
        # lapsed account hides a real outage behind a permanent alarm.
        log.info("snapshot: skipping %s — link not usable (%s)", user_id, type(exc).__name__)
        return UserOutcome(
            user_id=user_id, status=SKIPPED, captured_on=day,
            previous_total=previous_total, previous_captured_at=previous_at,
            reason="not_linked"
        )
    except PortfolioSourceError as exc:
        log.warning(
            "snapshot: %s failed on the source call (%s)", user_id, type(exc).__name__
        )
        return UserOutcome(
            user_id=user_id, status=FAILED, captured_on=day,
            previous_total=previous_total, previous_captured_at=previous_at,
            reason="source_error"
        )

    raws.append((snapshot.source, {"kind": "snapshot", "asset_type": None, "payload": snapshot.raw}))

    holdings: list[Holding] = []
    failed: list[BucketFailure] = []
    for asset_type in _capture_buckets(snapshot):
        # Paced before the *first* bucket too: the snapshot call above already
        # spent a unit of the same global budget a moment ago.
        await sleep(call_spacing)
        rows, raw, failure = await _fetch_bucket(
            connector, user_id, asset_type, sleep=sleep
        )
        if failure is not None:
            failed.append(failure)
            continue
        holdings.extend(rows)
        raws.append(
            (snapshot.source, {"kind": "holdings", "asset_type": asset_type.value, "payload": raw})
        )

    # Vanish detection (issue #65): a bucket the previous snapshot held rows
    # for, but which this run neither valued nor read and did not explicitly
    # fail, is a vendor omission until proven otherwise — never "sold
    # everything". Nothing is backfilled or synthesized; the day is simply
    # marked partial via `buckets_failed`.
    prior_types = await _prior_bucket_types(session, user_id, day)
    if prior_types:
        present = {h.asset_type.value for h in holdings} | {
            f.asset_type for f in failed
        }
        # UNKNOWN is never enumerated by design (`_capture_buckets`), so its
        # absence proves nothing and must never flag.
        candidates = (prior_types - present) - {AssetType.UNKNOWN.value}
        for vanished in sorted(candidates):
            log.warning(
                "snapshot: %s bucket %s vanished since the previous capture",
                user_id,
                vanished,
            )
            failed.append(BucketFailure(vanished, BUCKET_VANISHED))

    rate = await fx()

    if existing is not None:
        return await _replace_day(
            session,
            existing,
            snapshot=snapshot,
            holdings=holdings,
            failed=failed,
            raws=raws,
            rate=rate,
            now=now,
            previous_total=previous_total,
            previous_at=previous_at,
        )

    # ------------------------------------------------------------- persistence
    day_row = SnapshotDay(
        user_id=user_id,
        captured_on=day,
        total_value=snapshot.net_worth,
        currency=snapshot.currency,
        usd_inr_rate=rate,
        # NULL, not [], when nothing failed: a clean day leaves no marker, so
        # `buckets_failed IS NOT NULL` is the whole query for "which days are
        # incomplete".
        buckets_failed=[f.as_dict() for f in failed] or None,
        captured_at=now.astimezone(timezone.utc),
    )
    try:
        await _ensure_user(session, user_id)
        session.add(day_row)
        await session.flush()
        snapshot_id = day_row.id
        if snapshot_id is None:  # pragma: no cover - the flush above assigns it
            # A real check rather than an `assert`, which `python -O` removes.
            raise RuntimeError("snapshot_days row has no id after flush")
        for holding in holdings:
            session.add(_holding_row(snapshot_id, holding))
        for source, payload in raws:
            session.add(
                SnapshotRaw(
                    snapshot_id=snapshot_id,
                    source=source,
                    payload=payload,
                    captured_at=day_row.captured_at,
                )
            )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        # **Only** a losing race on `(user_id, captured_on)` may be reported as
        # "already captured". Any other constraint failure — a holdings row that
        # violates a FK or a length, say — is a genuine bug, and swallowing it
        # here would file it under the one status nobody investigates: the run
        # would look like a free no-op while that day silently never got written.
        # Re-reading the day is driver-independent, unlike matching a constraint
        # name off an asyncpg exception.
        if not await _day_exists(session, user_id, day):
            log.exception("snapshot: %s failed to write %s", user_id, day)
            raise
        log.info("snapshot: %s already captured for %s (raced)", user_id, day)
        return UserOutcome(user_id=user_id, status=ALREADY_CAPTURED, captured_on=day)

    if failed:
        log.warning(
            "snapshot: %s captured for %s with %d unreadable bucket(s): %s",
            user_id,
            day,
            len(failed),
            ", ".join(f"{f.asset_type}({f.reason})" for f in failed),
        )
    return UserOutcome(
        user_id=user_id,
        status=CAPTURED,
        captured_on=day,
        holdings=len(holdings),
        buckets_failed=tuple(failed),
        fx_missing=rate is None,
    )


async def _replace_day(
    session: AsyncSession,
    day_row: SnapshotDay,
    *,
    snapshot: PortfolioSnapshot,
    holdings: list[Holding],
    failed: list[BucketFailure],
    raws: list[tuple[str, dict[str, Any]]],
    rate: Optional[Decimal],
    now: datetime,
    previous_total: Optional[Decimal],
    previous_at: Optional[datetime],
) -> UserOutcome:
    """Overwrite ``day_row`` with a fresh reading, in one transaction.

    The row keeps its id, its holdings are replaced, and the earlier reading's
    raw payloads are **kept** in `snapshot_raw` beside the new ones (each stamped
    with its own `captured_at`), so what was replaced stays inspectable until the
    90-day prune.
    """
    user_id, day = day_row.user_id, day_row.captured_on
    if failed and not day_row.buckets_failed:
        log.warning(
            "snapshot: %s recapture for %s refused — partial reading (%s) over a complete one",
            user_id,
            day,
            ", ".join(f"{f.asset_type}({f.reason})" for f in failed),
        )
        return UserOutcome(
            user_id=user_id,
            status=FAILED,
            captured_on=day,
            reason=PARTIAL_RECAPTURE,
            buckets_failed=tuple(failed),
            previous_total=previous_total,
            previous_captured_at=previous_at,
        )
    try:
        day_row.total_value = snapshot.net_worth
        day_row.currency = snapshot.currency
        day_row.usd_inr_rate = rate
        day_row.buckets_failed = [f.as_dict() for f in failed] or None
        day_row.captured_at = now.astimezone(timezone.utc)
        session.add(day_row)
        await session.execute(
            delete(SnapshotHolding).where(SnapshotHolding.snapshot_id == day_row.id)
        )
        for holding in holdings:
            session.add(_holding_row(day_row.id, holding))
        for source, payload in raws:
            session.add(
                SnapshotRaw(
                    snapshot_id=day_row.id,
                    source=source,
                    payload=payload,
                    captured_at=day_row.captured_at,
                )
            )
        await session.commit()
    except Exception:
        await session.rollback()
        log.exception("snapshot: %s failed to replace %s", user_id, day)
        raise
    log.info(
        "snapshot: %s recaptured %s (%s at %s -> %s)",
        user_id,
        day,
        previous_total,
        previous_at.isoformat() if previous_at else None,
        snapshot.net_worth,
    )
    return UserOutcome(
        user_id=user_id,
        status=RECAPTURED,
        captured_on=day,
        holdings=len(holdings),
        buckets_failed=tuple(failed),
        fx_missing=rate is None,
        previous_total=previous_total,
        previous_captured_at=previous_at,
    )


async def _fetch_bucket(
    connector: PortfolioConnector,
    user_id: str,
    asset_type: AssetType,
    *,
    sleep: Callable[[float], Awaitable[None]],
) -> tuple[list[Holding], dict[str, Any], Optional[BucketFailure]]:
    """One bucket's rows, honouring a throttle once before giving up.

    Returns ``(rows, raw, None)`` on success and ``([], {}, BucketFailure)``
    otherwise — the failure is a value rather than a flag because it is
    **persisted** onto the day (`snapshot_days.buckets_failed`), so the reason
    has to survive this function.

    The connector has already retried on the source's own ``retry_after`` by the
    time a :class:`RateLimited` escapes it, so this is a second, longer-horizon
    wait rather than a duplicate of that loop. Everything else is recorded as a
    failed bucket and the run continues: a snapshot missing one bucket's line
    items still carries the day's ``total_value``, which is what the history is
    drawn from, and a snapshot not written at all carries nothing at all.
    """
    for attempt in range(2):
        try:
            rows = await connector.fetch_holdings(user_id, asset_type)
        except RateLimited as exc:
            wait = min(float(exc.retry_after or 5.0), MAX_THROTTLE_WAIT_SECONDS)
            if attempt == 0 and wait > 0:
                log.info(
                    "snapshot: %s throttled on %s; waiting %.1fs",
                    user_id,
                    asset_type.value,
                    wait,
                )
                await sleep(wait)
                continue
            log.warning("snapshot: %s still throttled on %s", user_id, asset_type.value)
            return [], {}, BucketFailure(asset_type.value, BUCKET_THROTTLED)
        except UnsupportedAssetType:
            # The source reported a bucket it will not enumerate. Distinct from
            # an outage: no retry, ever, will produce those rows.
            log.warning(
                "snapshot: %s cannot enumerate %s at this source",
                user_id,
                asset_type.value,
            )
            return [], {}, BucketFailure(asset_type.value, BUCKET_UNSUPPORTED)
        except PortfolioSourceError as exc:
            log.warning(
                "snapshot: %s could not read %s (%s)",
                user_id,
                asset_type.value,
                type(exc).__name__,
            )
            return [], {}, BucketFailure(asset_type.value, BUCKET_SOURCE_ERROR)
        # `raw` is the source row as it arrived; the bucket's payload is the
        # list of them, which is what `snapshot_raw` stores for forensics.
        return rows, {"rows": [row.raw for row in rows]}, None
    return [], {}, BucketFailure(asset_type.value, BUCKET_THROTTLED)


async def capture_users(session: AsyncSession) -> list[str]:
    """Which users a batch run should try.

    Every user with a broker link. Before F3 the only such link was the
    process-wide one keyed on `"local"`, and this fell back to that constant so
    the nightly job had something to do; the fallback stays for exactly the
    window in which the operator's pre-F3 row is still keyed that way. Once
    adoption has moved it onto a Clerk id, the fallback stops firing because the
    query returns a real user — which is what makes the cutover a data
    migration rather than an edit to this function.
    """
    rows = await session.execute(select(distinct(BrokerLink.user_id)))
    linked = [row[0] for row in rows.all()]
    return linked or [LOCAL_USER_ID]


async def capture_all(
    session: AsyncSession,
    *,
    connector: Optional[PortfolioConnector] = None,
    connector_factory: Optional[Callable[[str], PortfolioConnector]] = None,
    user_ids: Optional[Sequence[str]] = None,
    now: Optional[datetime] = None,
    fx: Optional[FxFetcher] = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    call_spacing: Optional[float] = None,
) -> CaptureReport:
    """Capture every user, one at a time.

    **No user's failure ends the batch.** Each user is captured inside its own
    try/except and its own transaction, so a revoked link, a throttled source or
    a mapping error costs exactly that user's day and nothing else. The batch is
    serial rather than gathered because the rate limits are per *account* at the
    source and a fan-out would trip them the moment there is more than one user.

    ``connector_factory`` is how a real run gets **one connector per user** —
    the F3 shape, since a connector now carries a specific user's credentials.
    ``connector`` is the single-connector form, kept for the tests and callers
    that genuinely have one user in scope; passing it for a multi-user batch
    would (correctly) fail every user but the one it is bound to.
    """
    if connector is None and connector_factory is None:
        raise ValueError("capture_all needs a connector or a connector_factory")
    now = now or _now_utc()
    day = attributed_day(now)
    ids = list(user_ids) if user_ids is not None else await capture_users(session)

    outcomes: list[UserOutcome] = []
    for user_id in ids:
        try:
            outcome = await capture_user(
                session,
                user_id,
                connector=(
                    connector_factory(user_id) if connector_factory is not None
                    else connector
                ),
                now=now,
                fx=fx,
                sleep=sleep,
                call_spacing=call_spacing,
            )
        except Exception as exc:  # noqa: BLE001 - one user never aborts the batch
            log.exception("snapshot: unexpected failure capturing %s", user_id)
            with contextlib.suppress(Exception):
                await session.rollback()
            outcome = UserOutcome(
                user_id=user_id,
                status=FAILED,
                captured_on=day,
                reason=f"unexpected:{type(exc).__name__}",
            )
        outcomes.append(outcome)

    return CaptureReport(captured_on=day, outcomes=tuple(outcomes))


# --------------------------------------------------------------------------- #
# Retention
# --------------------------------------------------------------------------- #
RAW_RETENTION_DAYS = 90


async def prune_raw(session: AsyncSession, days: int = RAW_RETENTION_DAYS) -> int:
    """Delete `snapshot_raw` rows older than ``days``. Returns the row count.

    **Only the raw payloads.** Normalized rows and the daily totals are kept
    forever — they are the history, they are small, and they cannot be
    re-acquired. `snapshot_raw` is the forensic copy: useful for weeks while a
    mapping bug is fresh, unbounded growth after that.
    """
    if days < 1:
        raise ValueError("prune_raw refuses a window under one day")
    cutoff = _now_utc() - timedelta(days=days)
    result = await session.execute(
        delete(SnapshotRaw).where(SnapshotRaw.captured_at < cutoff)
    )
    await session.commit()
    return int(result.rowcount or 0)


# --------------------------------------------------------------------------- #
# Read side — what /portfolio/history and the staleness banner are built from
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HistoryPoint:
    captured_on: date
    total_value: Decimal


async def _without_excluded(
    session: AsyncSession,
    user_id: str,
    points: list[HistoryPoint],
    since: date,
) -> list[HistoryPoint]:
    """``points`` less each day's captured value for the excluded holdings.

    Additive like the manual overlay: a failed read draws the vendor line.
    """
    if not points:
        return points
    try:
        keys = await exclusions.excluded_keys(session, user_id)
        if not keys:
            return points
        rows = await session.execute(
            select(SnapshotDay.captured_on, func.sum(SnapshotHolding.current_value))
            .join(SnapshotHolding, SnapshotHolding.snapshot_id == SnapshotDay.id)
            .where(
                SnapshotDay.user_id == user_id,
                SnapshotDay.captured_on >= since,
                tuple_(SnapshotHolding.source, SnapshotHolding.external_id).in_(
                    sorted(keys)
                ),
            )
            .group_by(SnapshotDay.captured_on)
        )
        removed = {day: total for day, total in rows.all()}
    except Exception:  # noqa: BLE001 - additive; the chart survives without it
        log.warning("history: exclusions unavailable; drawing unadjusted", exc_info=True)
        await session.rollback()
        return points
    return [
        HistoryPoint(
            captured_on=p.captured_on,
            total_value=p.total_value - removed.get(p.captured_on, Decimal(0)),
        )
        for p in points
    ]


async def history_points(
    session: AsyncSession,
    user_id: str,
    *,
    days: int = 90,
    now: Optional[datetime] = None,
) -> list[HistoryPoint]:
    """The user's captured net worth over the last ``days`` attributed days.

    Each point also carries the user's **manual fixed deposits** (card B10),
    each valued *as of that captured day* from its stored terms — never
    stored, which is exactly what makes the whole line re-price retroactively
    when a deposit is entered, edited or deleted. A day before a deposit's
    `start_date` gains nothing (the deposit did not exist yet — the
    clamp-to-principal rule is for valuing a *live* future-dated deposit, not
    for rewriting the past), and past maturity the frozen maturity value is
    what every later point gains. The vendor's captured total is never
    touched; this is the same additive overlay `/summary` and `/holdings`
    apply, extended down the time axis.

    The user's **manual investments** (issue #55) ride along too: a stated
    value has no terms to re-price it by, so each adds its ``current_value``
    to every point on or after its ``valued_on`` and nothing before it.

    A manual read that fails costs that system's contribution (FDs or
    investments, independently), never the chart — the same posture the
    summary's manual blocks take.

    Holdings the user **excluded** (`services.exclusions`) come off each day by
    the value captured for them *that day*. The captured rows are never
    rewritten, so restoring a holding puts it back on every point.
    """
    now = now or _now_utc()
    since = attributed_day(now) - timedelta(days=days)
    rows = await session.execute(
        select(SnapshotDay.captured_on, SnapshotDay.total_value)
        .where(SnapshotDay.user_id == user_id, SnapshotDay.captured_on >= since)
        .order_by(SnapshotDay.captured_on)
    )
    points = [HistoryPoint(captured_on=row[0], total_value=row[1]) for row in rows.all()]
    return await adjusted_points(session, user_id, points, since)


async def adjusted_points(
    session: AsyncSession,
    user_id: str,
    points: list[HistoryPoint],
    since: date,
) -> list[HistoryPoint]:
    """Captured totals as the dashboard reads them: excluded holdings off,
    manual fixed deposits and manual investments on, each valued for its own
    day.

    The one place both overlays are applied to a captured total, so the
    history line and the goal's corpus (``services.goals``) cannot disagree.
    ``since`` must not be after the earliest point. Both overlays are additive:
    a failed read leaves that overlay out, never the points.
    """
    points = await _without_excluded(session, user_id, points, since)

    # Function-local on purpose: `services.manual_fd` imports `IST` from this
    # module, so a top-level import would be a cycle.
    from services import manual_fd, manual_investment

    # Each manual system is read and priced on its own: a failure in one costs
    # only that contribution, never the other, and never the chart.
    extra: dict[date, Decimal] = {}
    try:
        fd_extra: dict[date, Decimal] = {}
        for fd in await manual_fd.list_fds(session, user_id):
            for p in points:
                if fd.start_date <= p.captured_on:
                    fd_extra[p.captured_on] = fd_extra.get(p.captured_on, Decimal(0)) + (
                        manual_fd.value_row(fd, p.captured_on).current_value
                    )
        extra.update(fd_extra)
    except Exception:  # noqa: BLE001 - additive, like every other manual merge
        log.warning("history: manual deposits unavailable; drawing without them", exc_info=True)
    try:
        investments = await manual_investment.list_investments(session, user_id)
    except Exception:  # noqa: BLE001 - additive, like every other manual merge
        log.warning("history: manual investments unavailable; drawing without them", exc_info=True)
        investments = []
    # A stated value has no terms to re-price it by day: it rides every point
    # from the day the user says it was true (`valued_on`), and contributes
    # nothing before — we cannot know it existed then.
    for row in investments:
        for p in points:
            if row.valued_on <= p.captured_on:
                extra[p.captured_on] = extra.get(p.captured_on, Decimal(0)) + Decimal(
                    row.current_value
                )
    if not extra:
        return points
    return [
        HistoryPoint(
            captured_on=p.captured_on,
            total_value=p.total_value + extra.get(p.captured_on, Decimal(0)),
        )
        for p in points
    ]


async def last_captured_at(session: AsyncSession, user_id: str) -> Optional[datetime]:
    """When this user was last captured, whenever that was.

    Deliberately **not** windowed the way `history_points` is: the staleness
    banner's whole job is to notice a gap longer than the chart's window, and a
    query that forgot anything older than 90 days would go quiet exactly when
    the answer became interesting.
    """
    return await session.scalar(
        select(func.max(SnapshotDay.captured_at)).where(SnapshotDay.user_id == user_id)
    )


# --------------------------------------------------------------------------- #
# Top movers — descriptive arithmetic over two captured days (card B8)
# --------------------------------------------------------------------------- #
#: How many attributed days back an omitted ``from`` reaches.
DEFAULT_MOVERS_WINDOW_DAYS = 7

#: Ranked as a market move: the row carried units *and* a unit price on both
#: days, so a percentage can be taken from the price.
BASIS_PRICE = "price"
#: A balance, not a position: no units, no price. Its delta is a deposit or a
#: withdrawal — money moved, not market movement — so it is never ranked.
BASIS_BALANCE = "balance"
#: Present on the later day only.
BASIS_OPENED = "opened"
#: Present on the earlier day only.
BASIS_CLOSED = "closed"


@dataclass(frozen=True)
class MoverRow:
    """One holding's story between two captured days.

    ``change_pct`` is **only ever** derived from ``current_price``. Taking it
    from ``current_value`` would report a top-up as a rally and a partial sell
    as a crash, which is the single way this card could lie about someone's
    money. Where no price is available on both days it stays ``None`` and the
    row is not ranked at all.
    """

    source: str
    external_id: str
    asset_type: str
    name: Optional[str]
    symbol: Optional[str]
    basis: str
    start_price: Optional[Decimal]
    end_price: Optional[Decimal]
    start_value: Optional[Decimal]
    end_value: Optional[Decimal]
    change_abs: Optional[Decimal]
    change_pct: Optional[Decimal]
    currency: str


@dataclass(frozen=True)
class MoversReport:
    """What `/portfolio/movers` serializes. Empty lists are a real answer."""

    requested_from: Optional[date]
    requested_to: Optional[date]
    compared_from: Optional[date]
    compared_to: Optional[date]
    note: Optional[str]
    gainers: tuple[MoverRow, ...] = ()
    losers: tuple[MoverRow, ...] = ()
    flows: tuple[MoverRow, ...] = ()
    opened: tuple[MoverRow, ...] = ()
    closed: tuple[MoverRow, ...] = ()
    excluded: tuple[dict[str, str], ...] = ()


def _empty_report(
    requested_from: Optional[date],
    requested_to: Optional[date],
    note: str,
    *,
    compared_from: Optional[date] = None,
    compared_to: Optional[date] = None,
) -> MoversReport:
    return MoversReport(
        requested_from=requested_from,
        requested_to=requested_to,
        compared_from=compared_from,
        compared_to=compared_to,
        note=note,
    )


def _external_code(external_id: str) -> Optional[str]:
    """The instrument-code half of an M1 external id, if it has one.

    Ids are ``"<raw_type>:<investment_code>"`` where the source supplied a code,
    and ``"<raw_type>:h:<hash>"`` where it did not. Only the first form can be
    matched back to a `snapshot_raw` row, and the hashed form deliberately
    matches nothing rather than approximately something.
    """
    _, sep, rest = external_id.partition(":")
    if not sep or not rest or rest.startswith("h:"):
        return None
    return rest


async def _names_from_raw(
    session: AsyncSession, snapshot_ids: Sequence[int]
) -> dict[str, str]:
    """Display names recovered from the raw payloads, keyed by instrument code.

    The fallback for rows captured before B8 added `snapshot_holdings.name`. It
    can come back empty and that is fine: `snapshot_raw` is pruned at 90 days,
    so an old row's name may simply no longer exist anywhere. A nameless row is
    an honest nameless row.
    """
    names: dict[str, str] = {}
    rows = await session.execute(
        select(SnapshotRaw.payload).where(SnapshotRaw.snapshot_id.in_(list(snapshot_ids)))
    )
    for (payload,) in rows.all():
        if not isinstance(payload, dict) or payload.get("kind") != "holdings":
            continue
        inner = payload.get("payload")
        if not isinstance(inner, dict):
            continue
        for row in inner.get("rows") or []:
            if not isinstance(row, dict):
                continue
            code = row.get("investment_code")
            name = row.get("investment")
            if isinstance(code, str) and code.strip() and isinstance(name, str) and name.strip():
                names.setdefault(code.strip(), name.strip())
    return names


def _basis_and_change(
    start: Optional[SnapshotHolding], end: Optional[SnapshotHolding]
) -> tuple[str, Optional[Decimal], Optional[Decimal]]:
    """``(basis, change_abs, change_pct)`` for one joined pair."""
    if start is None or end is None:
        # Present on one day only. There is no "change" to state: a position
        # that appeared is not up 100% and one that left is not down 100% —
        # that is the fabricated return M1 spent a card eliminating.
        return (BASIS_OPENED if start is None else BASIS_CLOSED), None, None

    change_abs = end.current_value - start.current_value
    priced = (
        start.units is not None
        and end.units is not None
        and start.current_price is not None
        and end.current_price is not None
    )
    if not priced:
        # A savings balance or a fixed deposit: the delta is a cash flow.
        return BASIS_BALANCE, change_abs, None
    if start.current_price == 0:
        # Priced at zero on the earlier day; a percentage off it is undefined,
        # not infinite. Unranked rather than invented.
        return BASIS_PRICE, change_abs, None
    pct = (
        (end.current_price - start.current_price) / start.current_price * Decimal(100)
    ).quantize(Decimal("0.01"))
    return BASIS_PRICE, change_abs, pct


async def movers_report(
    session: AsyncSession,
    user_id: str,
    *,
    from_day: Optional[date] = None,
    to_day: Optional[date] = None,
    limit: int = 5,
    now: Optional[datetime] = None,
) -> MoversReport:
    """Rank what moved between two **captured** days. Never interpolates.

    The window is *snapped* to days that exist: `compared_from` is the earliest
    capture at or after `from_day`, `compared_to` the latest at or before
    `to_day`. It is never widened past what was asked for and a gap is never
    filled in — the source is point-in-time, so a day nobody captured has no
    answer, and inventing one would be inventing a return.

    A bucket named in either day's ``buckets_failed`` is *unknown*, not empty:
    every row of that asset type is dropped from every list and the bucket is
    named in ``excluded``. Reporting a holding as closed because the bucket
    listing it was throttled would be the worst sentence this endpoint could
    write.
    """
    now = now or _now_utc()
    # Holdings the user excluded are not part of their portfolio as far as any
    # figure on this dashboard is concerned — movers included. Read first: a
    # failed read rolls the session back, which must not expire rows loaded below.
    ignored = await exclusions.safe_excluded_keys(session, user_id)
    latest = await session.scalar(
        select(func.max(SnapshotDay.captured_on)).where(SnapshotDay.user_id == user_id)
    )
    if latest is None:
        return _empty_report(
            from_day,
            to_day,
            "No daily snapshots have been captured yet, so there is nothing to compare.",
        )

    requested_to = to_day or latest
    requested_from = from_day or (requested_to - timedelta(days=DEFAULT_MOVERS_WINDOW_DAYS))
    if requested_from > requested_to:
        return _empty_report(
            requested_from, requested_to, "The window ends before it starts."
        )

    in_window = (
        SnapshotDay.user_id == user_id,
        SnapshotDay.captured_on >= requested_from,
        SnapshotDay.captured_on <= requested_to,
    )
    compared_from = await session.scalar(
        select(func.min(SnapshotDay.captured_on)).where(*in_window)
    )
    compared_to = await session.scalar(
        select(func.max(SnapshotDay.captured_on)).where(*in_window)
    )
    if compared_from is None or compared_to is None or compared_from >= compared_to:
        return _empty_report(
            requested_from,
            requested_to,
            "Only one captured day falls in this window, so there is nothing to "
            "compare it against."
            if compared_from is not None
            else "No days were captured in this window.",
            compared_from=compared_from,
            compared_to=compared_to,
        )

    rows = (
        await session.execute(
            select(SnapshotDay)
            .where(
                SnapshotDay.user_id == user_id,
                SnapshotDay.captured_on.in_([compared_from, compared_to]),
            )
            .order_by(SnapshotDay.captured_on)
        )
    ).scalars().all()
    start_day, end_day = rows[0], rows[-1]

    excluded: list[dict[str, str]] = []
    unknown: set[str] = set()
    for day_row in (start_day, end_day):
        for failure in day_row.buckets_failed or []:
            asset_type = str(failure.get("asset_type"))
            unknown.add(asset_type)
            excluded.append(
                {
                    "asset_type": asset_type,
                    "reason": f"bucket failed on {day_row.captured_on.isoformat()}",
                }
            )

    holdings = (
        await session.execute(
            select(SnapshotHolding).where(
                SnapshotHolding.snapshot_id.in_([start_day.id, end_day.id])
            )
        )
    ).scalars().all()

    start_rows: dict[tuple[str, str], SnapshotHolding] = {}
    end_rows: dict[tuple[str, str], SnapshotHolding] = {}
    for holding in holdings:
        if holding.asset_type in unknown:
            continue
        # Joined on M1's identity pair, never on `symbol` — which is NULL on
        # every mutual-fund and savings row this source returns, and would
        # collapse them all into one.
        key = (holding.source, holding.external_id)
        if key in ignored:
            continue
        bucket = start_rows if holding.snapshot_id == start_day.id else end_rows
        bucket[key] = holding

    missing_names = [
        key
        for key in set(start_rows) | set(end_rows)
        if not ((end_rows.get(key) or start_rows[key]).name)
    ]
    raw_names = (
        await _names_from_raw(session, [start_day.id, end_day.id])
        if missing_names
        else {}
    )

    ranked: list[MoverRow] = []
    flows: list[MoverRow] = []
    opened: list[MoverRow] = []
    closed: list[MoverRow] = []
    for key in sorted(set(start_rows) | set(end_rows)):
        start = start_rows.get(key)
        end = end_rows.get(key)
        # One of the two is always present — the key came from their union.
        anchor = end if end is not None else start
        if anchor is None:  # pragma: no cover - unreachable by construction
            continue
        basis, change_abs, change_pct = _basis_and_change(start, end)
        code = _external_code(anchor.external_id)
        row = MoverRow(
            source=anchor.source,
            external_id=anchor.external_id,
            asset_type=anchor.asset_type,
            name=anchor.name or (raw_names.get(code) if code else None),
            symbol=anchor.symbol,
            basis=basis,
            start_price=start.current_price if start else None,
            end_price=end.current_price if end else None,
            start_value=start.current_value if start else None,
            end_value=end.current_value if end else None,
            change_abs=change_abs,
            change_pct=change_pct,
            currency=anchor.currency,
        )
        if basis == BASIS_PRICE:
            ranked.append(row)
        elif basis == BASIS_BALANCE:
            flows.append(row)
        elif basis == BASIS_OPENED:
            opened.append(row)
        else:
            closed.append(row)

    movable = [r for r in ranked if r.change_pct is not None]
    gainers = sorted(
        (r for r in movable if r.change_pct > 0),
        key=lambda r: r.change_pct,
        reverse=True,
    )[:limit]
    losers = sorted((r for r in movable if r.change_pct < 0), key=lambda r: r.change_pct)[
        :limit
    ]

    snapped = compared_from != requested_from or compared_to != requested_to
    note = None
    if snapped:
        note = (
            f"No snapshot exists for the exact window asked for, so "
            f"{compared_from.isoformat()} to {compared_to.isoformat()} was "
            "compared instead."
        )
    return MoversReport(
        requested_from=requested_from,
        requested_to=requested_to,
        compared_from=compared_from,
        compared_to=compared_to,
        note=note,
        gainers=tuple(gainers),
        losers=tuple(losers),
        flows=tuple(flows),
        opened=tuple(opened),
        closed=tuple(closed),
        excluded=tuple(excluded),
    )


# --------------------------------------------------------------------------- #
# The third net — opportunistic capture
# --------------------------------------------------------------------------- #
_in_flight: set[str] = set()
_in_flight_lock = asyncio.Lock()
#: Strong references to background captures. `asyncio.create_task` only holds a
#: weak one, so without this a capture can be garbage-collected mid-flight —
#: which would look exactly like a source that silently stopped answering.
_background: set[asyncio.Task[Any]] = set()


def database_configured() -> bool:
    """Whether a Postgres URL is configured at all.

    Snapshots are additive to a deployment that has no database yet: the
    dashboard still reads live totals, the history is simply empty, and nothing
    here raises to say so.
    """
    return bool(os.environ.get(DATABASE_URL_ENV))


async def optional_session() -> AsyncGenerator[Optional[AsyncSession], None]:
    """FastAPI dependency yielding a session, or ``None`` when there is no DB.

    Used by the read-only portfolio routes, which must degrade to "no history"
    rather than 500 when `DATABASE_URL` is unset — the dashboard's live figures
    do not depend on Postgres and must not start doing so here.
    """
    if not database_configured():
        yield None
        return
    try:
        maker = get_sessionmaker()
    except Exception:  # noqa: BLE001 - a misconfigured URL is not a page failure
        log.warning("snapshot history unavailable: could not build a DB session")
        yield None
        return
    async with maker() as session:
        yield session


@contextlib.asynccontextmanager
async def single_flight(user_id: str) -> AsyncGenerator[bool, None]:
    """Yield ``True`` if this caller won the right to capture ``user_id``.

    Process-wide, not cluster-wide: two Space replicas could still both start a
    capture, and that is fine — the unique constraint on
    ``(user_id, captured_on)`` is the real guarantee and one of them simply
    loses. This lock's job is the cheaper one: stopping a dashboard that fires
    three requests on load from making three identical bursts of source calls
    against a per-minute rate limit.
    """
    async with _in_flight_lock:
        if user_id in _in_flight:
            yield False
            return
        _in_flight.add(user_id)
    try:
        yield True
    finally:
        async with _in_flight_lock:
            _in_flight.discard(user_id)


async def capture_if_missing(
    user_id: str,
    *,
    connector: PortfolioConnector,
    now: Optional[datetime] = None,
    session: Optional[AsyncSession] = None,
    replace: bool = False,
) -> Optional[UserOutcome]:
    """Capture the current attributed day if it has no row yet.

    ``replace=True`` is the reader's "recapture now": the day is re-read and its
    earlier reading replaced (see :func:`capture_user`). Only the awaited button
    passes it; the page-open background net never does.

    The third net. The two scheduled runs are the plan; this is what covers the
    week GitHub quietly disables the workflow, or the night the Space refused to
    wake.

    ``session`` is optional because the two callers have genuinely different
    scopes: the awaited button press hands in the request's session, while the
    fire-and-forget background task has no request to borrow one from and must
    open (and close) its own — a request-scoped session is gone by the time that
    task runs.

    Returns ``None`` when it did not run at all (no database, or a capture for
    this user was already in flight).
    """
    if session is None and not database_configured():
        return None
    async with single_flight(user_id) as won:
        if not won:
            log.debug("opportunistic capture for %s already in flight", user_id)
            return None
        if session is not None:
            return await capture_user(
                session, user_id, connector=connector, now=now, replace=replace
            )
        maker = get_sessionmaker()
        async with maker() as owned:
            return await capture_user(
                owned, user_id, connector=connector, now=now, replace=replace
            )


def schedule_capture_if_missing(user_id: str, connector: PortfolioConnector) -> None:
    """Fire-and-forget :func:`capture_if_missing`. Never raises, never blocks.

    Called while serving `/portfolio/summary`. The reader asked to see their
    portfolio, not to wait ~10 seconds for a background job they did not
    request — so this returns immediately and the response goes out while the
    capture runs behind it.
    """

    async def _run() -> None:
        try:
            outcome = await capture_if_missing(user_id, connector=connector)
            if outcome and outcome.status == CAPTURED:
                log.info(
                    "opportunistic capture wrote %s for %s", outcome.captured_on, user_id
                )
        except Exception:  # noqa: BLE001 - a background net never breaks a page
            log.exception("opportunistic capture failed for %s", user_id)

    try:
        task = asyncio.create_task(_run())
    except RuntimeError:
        # No running loop (a sync test client, a script). Nothing to schedule.
        return
    _background.add(task)
    task.add_done_callback(_background.discard)


__all__ = [
    "ALREADY_CAPTURED",
    "ATTRIBUTION_CUTOFF_HOUR",
    "BUCKET_SOURCE_ERROR",
    "BUCKET_THROTTLED",
    "BUCKET_UNSUPPORTED",
    "BUCKET_VANISHED",
    "BASIS_BALANCE",
    "BASIS_CLOSED",
    "BASIS_OPENED",
    "BASIS_PRICE",
    "CAPTURED",
    "FAILED",
    "PARTIAL_RECAPTURE",
    "RECAPTURED",
    "BucketFailure",
    "FX_URL",
    "IST",
    "RAW_RETENTION_DAYS",
    "SKIPPED",
    "CaptureReport",
    "DEFAULT_MOVERS_WINDOW_DAYS",
    "HistoryPoint",
    "MoverRow",
    "MoversReport",
    "UserOutcome",
    "adjusted_points",
    "attributed_day",
    "capture_all",
    "capture_if_missing",
    "capture_user",
    "capture_users",
    "database_configured",
    "fetch_usd_inr",
    "history_points",
    "last_captured_at",
    "last_expected_day",
    "movers_report",
    "optional_session",
    "prune_raw",
    "schedule_capture_if_missing",
    "single_flight",
]
