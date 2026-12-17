"""The connector seam: one interface, two real implementations.

Everything above this line speaks `portfolio.models`. Everything below it knows
a specific vendor's field names. That is the whole contract — if a vendor key
name shows up outside `portfolio/connectors/`, the seam has leaked (there is a
test that greps for exactly that).

Every method takes an explicit ``user_id``. It is the constant ``"local"`` at
call sites until F3 introduces real accounts, but it is never implicit and never
a module global: retrofitting a user argument into a shipped data path is how
cross-user leaks get written.
"""

from __future__ import annotations

import contextlib
import contextvars
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar, Iterator, Optional

from portfolio.models import (
    Allocation,
    AssetType,
    BreakdownBy,
    Holding,
    LinkHealth,
    PortfolioSnapshot,
    Sip,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


#: The single user every call site passes until F3 lands real accounts.
LOCAL_USER_ID = "local"

#: Set while serving a deliberate re-read (the Refresh button's ``?fresh=1``,
#: the overview's Regenerate ``?force=1``). A connector that shares recent reads
#: between callers (see `IndMoneyConnector`) must go to the source instead.
_FRESH_READS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "portfolio_fresh_reads", default=False
)


@contextlib.contextmanager
def fresh_reads(enabled: bool = True) -> Iterator[None]:
    """Within this block every connector read goes to the source."""
    token = _FRESH_READS.set(bool(enabled) or _FRESH_READS.get())
    try:
        yield
    finally:
        _FRESH_READS.reset(token)


def fresh_reads_requested() -> bool:
    return _FRESH_READS.get()


class PortfolioConnector(ABC):
    """A read-only portfolio source.

    Implementations are interchangeable: one shared contract-test suite runs
    against every one of them (`backend/tests/test_portfolio_connector_contract.py`).
    """

    #: Value written to ``Holding.source``; half of the ``(source, external_id)``
    #: identity pair.
    source: ClassVar[str]

    @abstractmethod
    async def fetch_snapshot(self, user_id: str) -> PortfolioSnapshot:
        """Whole-portfolio aggregate, as the source reports it.

        Totals are passed through, never recomputed from holdings, and callers
        must not assert that they reconcile with a holdings sum — they do not.
        """

    @abstractmethod
    async def fetch_holdings(self, user_id: str, asset_type: AssetType) -> list[Holding]:
        """Rows for one asset type.

        An asset type the user holds nothing in returns ``[]`` — that is a valid
        answer, not an error. ``AssetType.UNKNOWN`` is only queryable on sources
        that can enumerate their own non-standard buckets; the rest raise
        :class:`portfolio.errors.UnsupportedAssetType`.
        """

    @abstractmethod
    async def fetch_allocation(
        self, user_id: str, asset_type: AssetType, by: BreakdownBy
    ) -> Allocation:
        """One ``(asset_type, by)`` slice, fetched lazily.

        Deliberately singular. Sources rate-limit per tool and price calls
        unequally, so sweeping the whole grid up front is forbidden; ask for the
        slice the caller actually wants.
        """

    @abstractmethod
    async def fetch_sips(self, user_id: str) -> list[Sip]:
        """Scheduled recurring investments. Forward-looking only."""

    @abstractmethod
    async def link_health(self, user_id: str) -> LinkHealth:
        """How usable this user's link is right now.

        Must be answered from the credential's *observed* state. Holding a
        refresh token is not evidence of health — a source may not support
        refresh at all, in which case only re-authorization restores the link.
        """

    async def prepare(self, session: Optional[AsyncSession]) -> None:
        """Per-request hook: let the connector use the request's DB session.

        Called once per request (before any source call) with the session the
        route already holds. A connector that keeps persisted state of its own
        overrides this so a cold read joins that session rather than checking
        out a second connection (issue #93). Sources with nothing to hydrate
        inherit this no-op.
        """
        return None


__all__ = ["LOCAL_USER_ID", "PortfolioConnector", "fresh_reads", "fresh_reads_requested"]
