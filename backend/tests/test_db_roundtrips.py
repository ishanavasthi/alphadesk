"""Database round trips per request, pinned (issue #93).

A request used to check out several sessions and run a statement in each, so
`/auth/login` cost far more Postgres round trips than the work it does. With the
database on another continent that was 7-9 s; co-located it is merely waste, and
it comes back the moment anything adds latency between the app and Postgres.
This module counts pool checkouts, distinct connections and statements with
SQLAlchemy event listeners and fails if a request starts doing more.

Measured on a **warm** request: the pool has a connection, the `AuthStore` is
hydrated, discovery and the registered OAuth client are cached. That is the
repeat press of Connect, and it is the steady state a regression shows up in
first. Counts, not durations, so the test cannot go flaky on a slow machine.
"""

from __future__ import annotations

from contextlib import suppress
from decimal import Decimal
from typing import Any, Iterator, Optional
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event

from api.main import app
from api.routes.portfolio import reset_connector
from db import session as db_session
from services import adoption, snapshots
from tests.clerk_stub import bearer, clerk, clerk_key  # noqa: F401
from tests.ind_oauth_stub import ISSUER, FakeBroker, broker  # noqa: F401
from tools import ind_money_auth as auth

USER_A = "user_2aaaaaaaaaaaaaaaaaaaaaaaa"
REDIRECT = "http://127.0.0.1:8000/auth/callback"


async def _no_fx() -> Optional[Decimal]:
    """No live FX call from this suite; the rate has its own tests."""
    return None


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("IND_MONEY_MCP_URL", f"{ISSUER}/mcp")
    monkeypatch.setenv("IND_MONEY_AUTH_REDIRECT", REDIRECT)
    monkeypatch.delenv("ALPHADESK_SINGLE_TENANT", raising=False)
    monkeypatch.delenv(adoption.OPERATOR_EMAIL_ENV, raising=False)
    auth.reset_auth_stores()
    auth.reset_discovery()
    adoption.reset_adoption_cache()
    yield
    auth.reset_auth_stores()
    auth.reset_discovery()
    adoption.reset_adoption_cache()
    app.dependency_overrides.clear()


@pytest.fixture
async def client(db_env: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(snapshots, "fetch_usd_inr", _no_fx)
    monkeypatch.setattr(snapshots, "CALL_SPACING_SECONDS", 0.0)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        yield http
    for task in list(snapshots._background):
        with suppress(Exception):
            await task


class EngineCounter:
    """Counts pool checkouts, distinct connections and statements on an engine.

    Checkouts alone are not "sessions": a commit returns the connection to the
    pool and the next statement checks it out again, which is one session and
    two checkouts. :attr:`connections` counts distinct pooled connections, so a
    second *concurrent* session (the thing this issue is about) shows up there
    even when the checkout tally is ambiguous.
    """

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.checkouts = 0
        self.statements: list[str] = []
        self._records: set[int] = set()

    @property
    def connections(self) -> int:
        return len(self._records)

    def _checkout(self, _dbapi: Any, record: Any, _proxy: Any) -> None:
        self.checkouts += 1
        self._records.add(id(record))

    def _statement(self, _conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        self.statements.append(" ".join(statement.split())[:80])

    def __enter__(self) -> "EngineCounter":
        event.listen(self.engine.sync_engine, "checkout", self._checkout)
        event.listen(self.engine.sync_engine, "before_cursor_execute", self._statement)
        return self

    def __exit__(self, *_: Any) -> None:
        event.remove(self.engine.sync_engine, "checkout", self._checkout)
        event.remove(self.engine.sync_engine, "before_cursor_execute", self._statement)


async def test_auth_login_uses_one_session_and_two_statements(
    client: Any, clerk: rsa.RSAPrivateKey, broker: FakeBroker
) -> None:
    """`/auth/login`: one pool checkout, and the pending row written in one unit.

    The request dependency session is the only one: store hydration reads
    through it (already hydrated here) and `_store_pending` writes the FK
    upsert and the `oauth_pending` row inside it, committing once. A regression
    to a second session shows up as a second checkout *and* a second connection
    (the request session is still held while the extra one checks out).
    """
    headers = bearer(clerk, USER_A)
    warm = await client.post("/auth/login", headers=headers)
    assert warm.status_code == 200, warm.text

    with EngineCounter(db_session.get_engine()) as counter:
        response = await client.post("/auth/login", headers=headers)

    assert response.status_code == 200, response.text
    assert counter.checkouts == 1, counter.statements
    assert counter.connections == 1, counter.statements
    assert len(counter.statements) == 2, counter.statements
    assert counter.statements[0].startswith("INSERT INTO users"), counter.statements
    assert counter.statements[1].startswith(
        "INSERT INTO oauth_pending"
    ), counter.statements


async def test_portfolio_summary_hydrates_auth_on_the_request_session(
    client: Any,
    clerk: rsa.RSAPrivateKey,
    broker: FakeBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/portfolio/summary`: a cold `AuthStore` costs no extra connection.

    The first request after a restart has no hydrated store, so something must
    read `broker_links`. `connector_for_request` hands the request's own session
    to `prepare()` for exactly that read. The vendor MCP call is faked so the
    only database work measured is ours; the opportunistic capture is a
    background task with its own session by design and is switched off here.
    """
    from api.routes import portfolio as portfolio_routes
    from tools import ind_money

    snapshot_payload = {
        "total_networth": 1000,
        "total_current_value": 0,
        "total_invested": 0,
        "investments": [],
        "assets": [],
        "sector": [],
        "market_cap": [],
    }

    async def fake_call(tool: str, arguments: Any, token: str, **_: Any) -> Any:
        return snapshot_payload

    monkeypatch.setattr(ind_money, "_call_mcp_tool", fake_call)
    monkeypatch.setattr(portfolio_routes, "schedule_capture_if_missing", lambda *a: None)

    headers = bearer(clerk, USER_A)
    started = await client.post("/auth/login", headers=headers)
    assert started.status_code == 200, started.text
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    assert (await client.get(f"/auth/callback?code=abc&state={state}")).status_code == 200

    # Cold store: the first request after a restart or a cache eviction.
    auth.reset_auth_stores()
    reset_connector()

    with EngineCounter(db_session.get_engine()) as counter:
        response = await client.get("/portfolio/summary", headers=headers)

    assert response.status_code == 200, response.text
    assert counter.connections == 1, counter.statements
    assert any(
        s.startswith("SELECT broker_links") for s in counter.statements
    ), counter.statements
