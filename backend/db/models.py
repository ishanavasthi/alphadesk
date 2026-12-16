"""AlphaDesk identity, broker-link and daily-snapshot tables (cards F1 + S1).

    users              the person. `id` is the Clerk `user_id` (a string, not a
                       UUID) so F2 can adopt Clerk without a key migration.
    broker_links       one row per (user, broker source). Holds the OAuth
                       material needed to keep a link alive: encrypted
                       access/refresh tokens, the dynamically-registered client
                       credentials, and the token endpoint to refresh against.
    oauth_pending      short-lived rows for an in-flight authorization-code
                       flow, keyed by the OAuth `state`. TTL 10 minutes, single
                       use — both enforced in application code (F3), not by the
                       DB.
    snapshot_days      one row per (user, attributed IST calendar day): the
                       source's own net-worth total, plus the day's USD/INR
                       reference rate. Card S1.
    snapshot_holdings  the normalized `Holding` rows behind one snapshot day.
    snapshot_raw       the source payloads those rows were mapped from, kept
                       for forensics and pruned at 90 days.
    portfolio_cache    read-through cache of the `/portfolio/*` response bodies.
                       Derived data only — droppable at any moment. Issue #15.
    manual_fds         fixed deposits the user entered by hand. Card B10 — the
                       first user-authored rows in the schema, kept because the
                       source's FD reporting is unreliable and an FD's value is
                       computed from its terms rather than quoted.
    manual_investments other holdings the user entered by hand (issue #55):
                       gold, unlisted equity, property, EPF elsewhere… whose
                       value only the user can state.
    holding_exclusions source holdings the user excluded from every figure
                       (#65's misreported FDs), applied at read time.
    allocation_targets the user's target share per allocation bucket, and the
                       band each bucket may drift within (issue #59).
    fund_reference     our own mutual-fund reference data (AMFI): scheme code,
                       ISINs, name, AMC, raw + normalized category, plan and
                       option. Cross-user market data, not a person's row.
    fund_nav           the dated NAV history per scheme, appended by the daily
                       AMFI file (and seeded once from mfapi.in). Also
                       cross-user.

**Cascade semantics.** `broker_links.user_id`, `oauth_pending.user_id`,
`snapshot_days.user_id`, `watchlist.user_id`, `manual_fds.user_id`,
`manual_investments.user_id`,
`holding_exclusions.user_id` and `allocation_targets.user_id` are
declared `ON DELETE CASCADE` *at the FK level*, as are
`snapshot_holdings.snapshot_id` and `snapshot_raw.snapshot_id`. Deleting a
`users` row therefore wipes every dependent row — including the user's entire
net-worth history, paper watchlist and manual deposits — inside Postgres. A
later "delete my data" card relies on that being a schema guarantee rather than
an ORM-relationship convention: a raw `DELETE FROM users` from psql or a
migration is just as safe as an ORM `session.delete(user)`.

`fund_reference` and `fund_nav` are the deliberate exception: they are
**cross-user market data**, not anybody's rows, so they carry no `user_id` and
are not in the cascade. Deleting an account must leave them untouched (a test
pins it) — one person's erasure cannot be allowed to delete AMFI's NAV history
for everyone else.


Every `*_enc` column is an opaque Fernet token — see `db.crypto`. Never select
one into a log line.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import Column, Date, DateTime, Numeric, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """Timezone-aware `now`. All timestamps in this schema are `timestamptz`."""
    return datetime.now(timezone.utc)


def _ts_column(*, nullable: bool = False) -> Column:
    return Column(DateTime(timezone=True), nullable=nullable)


class User(SQLModel, table=True):
    """A person using AlphaDesk. `id` is the Clerk user_id once F2 lands."""

    __tablename__ = "users"

    id: str = Field(primary_key=True, max_length=255)
    email: str | None = Field(default=None, max_length=320, index=True)
    created_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


class BrokerLink(SQLModel, table=True):
    """A live (or lapsed) OAuth link between a user and a data source.

    `source` is the connector key — `"ind_money"` today. One link per
    (user, source): re-linking updates the row rather than adding a second.
    """

    __tablename__ = "broker_links"
    __table_args__ = (
        UniqueConstraint("user_id", "source", name="uq_broker_links_user_source"),
    )

    id: int | None = Field(default=None, primary_key=True)
    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        index=True,
        max_length=255,
    )
    source: str = Field(max_length=64)

    # --- credentials (encrypted; see db.crypto) --------------------------
    access_token_enc: str | None = Field(default=None)
    refresh_token_enc: str | None = Field(default=None)
    expires_at: datetime | None = Field(
        default=None, sa_column=_ts_column(nullable=True)
    )

    # --- the client this link was issued to (dynamic client registration) -
    client_id: str | None = Field(default=None, max_length=255)
    client_secret_enc: str | None = Field(default=None)
    token_url: str | None = Field(default=None, max_length=2048)
    scope: str | None = Field(default=None, max_length=1024)
    #: The redirect URI this client was registered against (F3). Dynamic client
    #: registration binds a client to its `redirect_uris`, so a stored client is
    #: only reusable while the callback URL is unchanged — a deploy that moves
    #: the backend origin has to register a new one, and without this column
    #: there is no way to know that except by failing the login.
    redirect_uri: str | None = Field(default=None, max_length=2048)

    # --- link health ------------------------------------------------------
    supports_refresh: bool = Field(default=False)
    status: str = Field(default="active", max_length=32)
    linked_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())
    last_refresh_at: datetime | None = Field(
        default=None, sa_column=_ts_column(nullable=True)
    )


class OAuthPending(SQLModel, table=True):
    """One in-flight authorization-code + PKCE flow, keyed by the OAuth `state`.

    Rows are consumed by the callback and are only valid for 10 minutes. Both
    the TTL and the single-use rule are enforced in application code (F3) —
    the DB stores `created_at` and nothing more.
    """

    __tablename__ = "oauth_pending"

    state: str = Field(primary_key=True, max_length=255)
    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        index=True,
        max_length=255,
    )
    source: str = Field(max_length=64)
    verifier: str = Field(max_length=255)
    redirect_uri: str = Field(max_length=2048)
    client_id: str | None = Field(default=None, max_length=255)
    client_secret_enc: str | None = Field(default=None)
    token_url: str | None = Field(default=None, max_length=2048)
    created_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


# --------------------------------------------------------------------------- #
# Paper watchlist (card F4)
# --------------------------------------------------------------------------- #
class Watchlist(SQLModel, table=True):
    """One stock a user approved into their paper watchlist (card F4).

    The Lab itself is an ephemeral, labelled simulation — its runs live only in
    memory and are lost on restart. The paper watchlist is the **one** thing
    that outlives a run, so it is the one thing that persists here.

    **Denormalized on purpose.** Each row is a self-contained decision record —
    the thesis, confidence, action and risk verdict as they stood at approval —
    rather than a foreign key into the run that produced it. A Lab run is gone
    after a restart, so a normalized "join back to the run" would leave every
    watchlist row unreadable the first time the process bounces. `run_id` is
    kept as an **opaque, non-FK** reference: "view the original run" resolves it
    if the run is still in memory and degrades to "this run is no longer
    available" when it is not — never a broken join, never a silent recompute.

    `PK (user_id, symbol)` — a stock a user already holds is not added twice;
    the first decision to reach the watchlist is the one that stays.
    """

    __tablename__ = "watchlist"

    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        primary_key=True,
        max_length=255,
    )
    symbol: str = Field(primary_key=True, max_length=64)
    company: str | None = Field(default=None, max_length=255)
    thesis: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    confidence: float | None = Field(default=None)
    action: str | None = Field(default=None, max_length=32)
    risk_verdict: str | None = Field(default=None, max_length=32)
    query: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The Lab run this decision came from. **Opaque and non-FK** — the runs
    #: table does not exist (Lab runs are in-memory), so this may reference a run
    #: that no longer resolves. Never joined, never a foreign key.
    run_id: str | None = Field(default=None, max_length=255)
    added_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


# --------------------------------------------------------------------------- #
# Portfolio read-through cache (issue #15)
# --------------------------------------------------------------------------- #
class PortfolioCache(SQLModel, table=True):
    """One cached `/portfolio/*` response body, per user, per cache key.

    A pure **derived** table: every row can be thrown away and re-read from the
    source, which is what makes it safe to prune on age and to invalidate
    wholesale on unlink. Nothing here is history — `snapshot_days` is.

    `payload` is the exact JSON the route would have returned, so a hit is a
    serialization-free passthrough rather than a second rendering of a model that
    might have drifted. Two timestamps, because they answer different questions:
    `as_of` is what the data claims about itself (the source's own reading time,
    NULL where the source states none) and `fetched_at` is when we read it —
    the one TTLs and pruning are measured against.

    `UNIQUE (user_id, cache_key)` makes a write an upsert: a key holds the newest
    reading, never a pile of them.
    """

    __tablename__ = "portfolio_cache"
    __table_args__ = (
        UniqueConstraint("user_id", "cache_key", name="uq_portfolio_cache_user_key"),
    )

    id: int | None = Field(default=None, primary_key=True)
    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        index=True,
        max_length=255,
    )
    #: What was cached — ``summary``, ``holdings:MF``, ``allocation:MF:sector:2026-08-16``.
    cache_key: str = Field(max_length=255)
    payload: dict = Field(sa_column=Column(JSONB, nullable=False))
    as_of: datetime | None = Field(default=None, sa_column=_ts_column(nullable=True))
    fetched_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


# --------------------------------------------------------------------------- #
# Daily snapshots (card S1)
# --------------------------------------------------------------------------- #
#: Money columns. 18 digits with 2 decimals holds any plausible net worth
#: without the binary-float rounding a `double precision` column would
#: reintroduce after M1 went to the trouble of keeping everything `Decimal`.
def _money_column(*, nullable: bool = False) -> Column:
    return Column(Numeric(18, 2), nullable=nullable)


class SnapshotDay(SQLModel, table=True):
    """One user's portfolio, as it stood on one attributed IST calendar day.

    `captured_on` is **not** a date the source supplied — no IND Money payload
    carries one (C2). It is derived from the capture time through the single IST
    helper in `services.snapshots`, with any run before 06:00 IST attributed to
    the previous IST calendar day. That cutoff is what makes the ~01:00 IST
    retry land on the same day as the 23:45 IST primary run.

    `UNIQUE (user_id, captured_on)` is the idempotency guarantee: a second
    capture on the same attributed day is a no-op, not a second row.

    `total_value` is the source's own headline total, passed straight through.
    It is deliberately **not** the sum of `snapshot_holdings` and must never be
    asserted equal to it — the un-enumerable US-stock wallet bucket alone makes
    the two differ by ~2.3% (M1 §5).
    """

    __tablename__ = "snapshot_days"
    __table_args__ = (
        UniqueConstraint("user_id", "captured_on", name="uq_snapshot_days_user_day"),
    )

    id: int | None = Field(default=None, primary_key=True)
    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        index=True,
        max_length=255,
    )
    #: The IST calendar day this capture is attributed to. Never a UTC or
    #: server-local "today".
    captured_on: date = Field(sa_column=Column(Date, nullable=False))
    total_value: Decimal = Field(sa_column=_money_column())
    currency: str = Field(default="INR", max_length=8)
    #: The day's USD/INR reference rate, or NULL when the FX fetch failed. A
    #: failed rate must never fail a snapshot: the rate is display math, the
    #: snapshot is unrecoverable data.
    usd_inr_rate: Decimal | None = Field(
        default=None, sa_column=Column(Numeric(18, 6), nullable=True)
    )
    #: Buckets the snapshot reported but whose rows could not be read, as
    #: ``[{"asset_type": "MF", "reason": "throttled"}, …]``. **NULL means the
    #: capture was complete** — a clean day leaves no marker at all.
    #:
    #: This lives on the day, not in `snapshot_raw`, precisely because
    #: `snapshot_raw` is pruned at 90 days while the day is kept forever. A
    #: two-year-old partial capture whose evidence had been pruned would read as
    #: a complete one, and "you held nothing in that bucket" is a false statement
    #: about someone's money, not a missing log line.
    #:
    #: ``none_as_null=True`` is load-bearing, not decoration: a JSONB column
    #: stores Python ``None`` as the JSON value ``null``, which reads back as
    #: ``None`` in Python while being **NOT NULL** in SQL. Without it,
    #: ``WHERE buckets_failed IS NOT NULL`` matches every clean day — the query
    #: this column exists to answer would return the opposite of the truth, and
    #: an ORM-side assertion would never notice. A test pins it.
    buckets_failed: list | None = Field(
        default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True)
    )
    #: When the capture actually ran (UTC). `max(captured_at)` per user is what
    #: the dashboard's staleness banner is derived from.
    captured_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


class SnapshotHolding(SQLModel, table=True):
    """One normalized `portfolio.models.Holding` row, frozen into a snapshot.

    Deliberately a flat copy rather than a foreign key to a positions table:
    a snapshot is a historical record, and a later rename, reclassification or
    delisting must not rewrite what was true on the day.
    """

    __tablename__ = "snapshot_holdings"

    id: int | None = Field(default=None, primary_key=True)
    snapshot_id: int = Field(
        foreign_key="snapshot_days.id",
        ondelete="CASCADE",
        index=True,
    )
    source: str = Field(max_length=64)
    #: Stable within `source`; the other half of M1's identity pair.
    external_id: str = Field(max_length=255)
    asset_type: str = Field(max_length=32)
    #: The source's own display label for the row, frozen with it (card B8).
    #: `Text` rather than a bounded string on purpose: a name is decoration, and
    #: a source that one day returns a 300-character fund name must not be able
    #: to fail a capture that can never be retried. NULL is honest — the source
    #: leaves it empty on some rows, and rows captured before B8 have none.
    name: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    symbol: str | None = Field(default=None, max_length=64)
    isin: str | None = Field(default=None, max_length=32)
    units: Decimal | None = Field(
        default=None, sa_column=Column(Numeric(28, 8), nullable=True)
    )
    avg_cost: Decimal | None = Field(
        default=None, sa_column=Column(Numeric(28, 8), nullable=True)
    )
    #: NULL means **unknown cost basis** (M1 §3), never "invested nothing".
    invested_amount: Decimal | None = Field(default=None, sa_column=_money_column(nullable=True))
    current_price: Decimal | None = Field(
        default=None, sa_column=Column(Numeric(28, 8), nullable=True)
    )
    current_value: Decimal = Field(sa_column=_money_column())
    currency: str = Field(default="INR", max_length=8)


class SnapshotRaw(SQLModel, table=True):
    """A source payload exactly as it arrived, kept for forensics.

    One row per source call behind a snapshot: the whole-portfolio call plus one
    per holdings bucket. The call each row came from is recorded **inside**
    `payload` (`kind` / `asset_type`), not in a column, so `source` keeps
    meaning the connector key it means everywhere else in the schema.

    Pruned at 90 days by `services.snapshots.prune_raw`. Normalized rows are
    kept forever — this table is the one that grows without bound.
    """

    __tablename__ = "snapshot_raw"

    id: int | None = Field(default=None, primary_key=True)
    snapshot_id: int = Field(
        foreign_key="snapshot_days.id",
        ondelete="CASCADE",
        index=True,
    )
    source: str = Field(max_length=64)
    payload: dict = Field(sa_column=Column(JSONB, nullable=False))
    #: Indexed because `prune_raw` selects on it, and this is the only table in
    #: the schema expected to reach a size where that matters.
    captured_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True),
    )


# --------------------------------------------------------------------------- #
# Manually entered fixed deposits (card B10)
# --------------------------------------------------------------------------- #
class ManualFd(SQLModel, table=True):
    """One fixed deposit the user typed in themselves.

    The first row in this schema the *source* did not produce. It exists because
    IND Money's FD reporting is verified unreliable (B9/#65: a Rs 5,000 deposit
    reported at Rs 162, the bucket vanishing from the net-worth total for days at
    a time), and because an FD is the one asset whose value is **computable
    rather than quoted** — principal, rate, compounding and two dates are the
    whole instrument. Nothing here is a price feed; `services.manual_fd` derives
    the accrued value on every read.

    **No Fernet.** FD terms are not credentials, and an encrypted column cannot
    be filtered, summed or ordered — the whole point of keeping this in Postgres
    rather than a blob. The row is user-owned financial *reference* data, at the
    same sensitivity as the snapshot history sitting beside it.

    `user_id` is a FK onto `users` with `ON DELETE CASCADE`, so L1's
    delete-my-data removes a user's deposits inside Postgres with every other
    `user_id`-keyed table and needs no code of its own.
    """

    __tablename__ = "manual_fds"

    #: Server-generated uuid4 hex. Surrogate on purpose: a user may hold two
    #: deposits with the same label at the same bank, and the id has to survive
    #: an edit that changes every other field.
    id: str = Field(default_factory=lambda: uuid4().hex, primary_key=True, max_length=32)
    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        index=True,
        max_length=255,
    )
    #: Bank / deposit name, as the user wrote it. Their label, never normalized.
    label: str = Field(max_length=120)
    principal: Decimal = Field(sa_column=_money_column())
    #: Annual rate in percent (``7.25`` is 7.25%). Four decimals because a bank
    #: quoting 7.1875% is ordinary, and `Numeric` rather than float for the same
    #: reason every other number in this schema is (M1 rule 1).
    rate_pct: Decimal = Field(sa_column=Column(Numeric(9, 4), nullable=False))
    #: ``monthly | quarterly | half_yearly | yearly | simple``. Stored as the
    #: string, not an enum type: a new compounding convention must be a code
    #: change, not a migration. Default `quarterly` — Indian bank FDs compound
    #: quarterly, so it is the answer for most rows.
    compounding: str = Field(default="quarterly", max_length=16)
    start_date: date = Field(sa_column=Column(Date, nullable=False))
    maturity_date: date = Field(sa_column=Column(Date, nullable=False))
    created_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())
    #: Bumped on every edit. The terms of a deposit are the only thing that can
    #: change its value, so "when did this last change" is the audit line.
    updated_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


# --------------------------------------------------------------------------- #
# Other manually entered holdings (issue #55)
# --------------------------------------------------------------------------- #
class ManualInvestment(SQLModel, table=True):
    """One holding the user typed in themselves that is not a fixed deposit.

    The complement of :class:`ManualFd`, and deliberately a separate table from
    it. An FD's value is **computed** from its terms; everything here (physical
    gold, unlisted shares, property, an EPF account held elsewhere) has no terms
    to compute from, so its value is a figure only the user can state. Forcing
    both shapes into one table would make every FD column nullable and every
    read branch on a discriminator, for no gain over two honest tables that
    share the same `source="manual"` identity and the same `Holding` bridge.

    Nothing derived is stored: ``invested_amount`` is the cost basis the user
    chose to record (``NULL`` when unknown, never ``0``), and P&L is re-derived
    from the two numbers on every read through `portfolio.models.derive_pnl`.

    **No Fernet**, for the same reason as `ManualFd`: this is user-owned
    financial reference data, not a credential, and encryption would make it
    unsummable.

    `user_id` cascades from `users`, so L1's delete-my-data needs no code here.
    """

    __tablename__ = "manual_investments"

    #: Server-generated uuid4 hex. `(source, external_id)` is M1's identity pair
    #: in the Holding bridge, with this id as the external_id.
    id: str = Field(default_factory=lambda: uuid4().hex, primary_key=True, max_length=32)
    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        index=True,
        max_length=255,
    )
    #: The manual class, e.g. ``gold``, ``epf``, ``real_estate``. A plain string:
    #: `services.manual_investment` owns the vocabulary and maps it onto M1's
    #: `AssetType`, so adding a class is a code change, not a migration.
    kind: str = Field(max_length=32)
    #: What the user calls it. Their label, never normalized.
    label: str = Field(max_length=120)
    #: What it cost, when the user knows. ``NULL`` means unknown — never ``0``
    #: (M1 rule 2: a zero fed into P&L fabricates a 100% gain).
    invested_amount: Decimal | None = Field(
        default=None, sa_column=_money_column(nullable=True)
    )
    #: What it is worth, as the user states it. The one number this row exists
    #: for, and AlphaDesk never re-prices it behind their back.
    current_value: Decimal = Field(sa_column=_money_column())
    #: The day `current_value` was true, in the user's own terms. The honest
    #: answer to "how current is this number" is this date, not the row's mtime.
    valued_on: date = Field(sa_column=Column(Date, nullable=False))
    created_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())
    updated_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


# --------------------------------------------------------------------------- #
# Holdings the user excluded from every figure
# --------------------------------------------------------------------------- #
class HoldingExclusion(SQLModel, table=True):
    """One source holding the user has told AlphaDesk to leave out of the totals.

    Stores the holding's **identity** — M1's `(source, external_id)` pair — and
    no value: the exclusion is applied at read time to the live figures and to
    every captured day, so restoring a holding re-prices history exactly as
    excluding it did, and no snapshot row is ever rewritten.

    `asset_type` and `name` are display copies frozen at exclusion time, so a
    holding the source later stops returning can still be named and restored.
    """

    __tablename__ = "holding_exclusions"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", "external_id", name="uq_holding_exclusions_user_holding"
        ),
    )

    id: str = Field(default_factory=lambda: uuid4().hex, primary_key=True, max_length=32)
    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        index=True,
        max_length=255,
    )
    source: str = Field(max_length=64)
    external_id: str = Field(max_length=255)
    asset_type: str = Field(max_length=32)
    name: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


# --------------------------------------------------------------------------- #
# Allocation targets (issue #59)
# --------------------------------------------------------------------------- #
class AllocationTarget(SQLModel, table=True):
    """One bucket's target share of the portfolio, set by the user.

    The bucket vocabulary is the snapshot's own: `bucket_key` is an
    `AssetType` value, the same string `snapshot_holdings.asset_type` and the
    dashboard's allocation slices use. Nothing here invents a taxonomy.

    `target_pct` is a share of the readable portfolio in percent (``40`` is
    40%). `band_pct` is how far the bucket may drift from it before it is an
    alert; NULL means the reader left it at `services.allocation_targets`'
    default rather than that there is no band.

    `UNIQUE (user_id, bucket_key)` makes the set a set: one target per bucket,
    and a PUT replaces it wholesale rather than accumulating rows. `user_id`
    is a FK onto `users` with `ON DELETE CASCADE`, so L1's delete-my-data
    removes a person's targets inside Postgres with every other user-keyed
    table and needs no code of its own.
    """

    __tablename__ = "allocation_targets"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "bucket_key", name="uq_allocation_targets_user_bucket"
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    user_id: str = Field(
        foreign_key="users.id",
        ondelete="CASCADE",
        index=True,
        max_length=255,
    )
    bucket_key: str = Field(max_length=32)
    #: (5, 2) holds 0.00-100.00 with the two decimals a percentage is read at.
    target_pct: Decimal = Field(sa_column=Column(Numeric(5, 2), nullable=False))
    band_pct: Decimal | None = Field(
        default=None, sa_column=Column(Numeric(5, 2), nullable=True)
    )
    updated_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


# --------------------------------------------------------------------------- #
# Mutual-fund reference data (issue #43, card B4)
# --------------------------------------------------------------------------- #
class FundReference(SQLModel, table=True):
    """One mutual-fund scheme, as AMFI's daily NAV file describes it.

    **Cross-user market data, not a person's row.** There is no `user_id` here
    and no FK into `users`, and `DELETE /account` deliberately does not touch
    this table: erasing one person must not erase the fund universe everyone
    else is grouped against. It is public reference data (scheme code, ISIN,
    name, AMC, SEBI category, plan, option) refreshed by the daily AMFI ingest.

    `scheme_code` is AMFI's own identifier and the primary key. It is stored as
    text, not an integer: it is an opaque identifier that is only ever compared
    or put in a URL, never summed, and text cannot lose a leading zero.

    `category_raw` is the section header exactly as AMFI wrote it (the text
    inside `Open Ended Schemes(...)`), and `category_normalized` is the SEBI
    bucket from the maintained map in `services.amfi`. **NULL there means
    "unmapped", never "no category"** — the ingest logs it loudly and the
    raw value is always kept, so a new AMFI header is visible rather than
    silently folded into a wrong bucket.

    `plan` / `option` come from AMFI's own columns when present and are derived
    from the scheme name otherwise. The ISINs are the exact join keys a
    holdings row can match on.
    """

    __tablename__ = "fund_reference"

    scheme_code: str = Field(primary_key=True, max_length=32)
    #: `ISIN Div Payout/ISIN Growth` — the growth-plan ISIN. Indexed: it is one
    #: of the two exact join keys from a holdings row to a scheme.
    isin_growth: str | None = Field(default=None, max_length=32, index=True)
    #: `ISIN Div Reinvestment` — also a join key, so also indexed.
    isin_reinvestment: str | None = Field(default=None, max_length=32, index=True)
    scheme_name: str = Field(sa_column=Column(Text, nullable=False))
    amc: str = Field(max_length=255, index=True)
    category_raw: str = Field(sa_column=Column(Text, nullable=False))
    category_normalized: str | None = Field(default=None, max_length=255, index=True)
    plan: str | None = Field(default=None, max_length=32, index=True)
    option: str | None = Field(default=None, max_length=64)
    #: Last AMFI file that carried this scheme. Rows are never deleted by the
    #: ingest: a scheme that leaves the file is still a real historical fund.
    updated_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


class FundNav(SQLModel, table=True):
    """One dated NAV for one scheme.

    **Cross-user market data, not a person's row** (see `FundReference`).
    `UNIQUE (scheme_code, nav_date)` makes the daily append an upsert: re-running
    the same file is a no-op, a corrected NAV replaces the old one, and history
    can only grow one row per scheme per day.

    `nav_date` is the **row's own** date from the AMFI file, never the file's
    date and never "today": dead schemes stay in the file for years (scheme
    128954 carried 05-May-2020), and dating their NAV from the run would render a
    five-year-old price as today's.

    Deliberately **no FK to `fund_reference`**: this is append-only history that
    cannot be re-acquired, and a cascade from a rebuildable reference table would
    be able to erase it. The two are joined by `scheme_code` when a caller needs
    the metadata.

    `source` records where a point came from: `amfi` for the daily file (the
    source of record) or `mfapi` for the one-time history backfill.
    """

    __tablename__ = "fund_nav"
    __table_args__ = (
        UniqueConstraint("scheme_code", "nav_date", name="uq_fund_nav_scheme_date"),
    )

    id: int | None = Field(default=None, primary_key=True)
    scheme_code: str = Field(max_length=32)
    #: The row's own date, authoritative. Indexed on its own for the
    #: cross-scheme range queries a category average makes.
    nav_date: date = Field(sa_column=Column(Date, nullable=False, index=True))
    nav: Decimal = Field(sa_column=Column(Numeric(18, 6), nullable=False))
    source: str = Field(default="amfi", max_length=16)
    updated_at: datetime = Field(default_factory=utcnow, sa_column=_ts_column())


__all__ = [
    "AllocationTarget",
    "BrokerLink",
    "FundNav",
    "FundReference",
    "HoldingExclusion",
    "ManualFd",
    "ManualInvestment",
    "OAuthPending",
    "PortfolioCache",
    "SQLModel",
    "SnapshotDay",
    "SnapshotHolding",
    "SnapshotRaw",
    "User",
    "Watchlist",
    "utcnow",
]
