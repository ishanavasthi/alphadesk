"""The HTTP surface of the AMFI ingest: the cron gate and the route behind it.

Same gate as `/internal/snapshot` (separate secret from the admin one), so the
gate cases are the S1 ones repeated for the new path: missing/wrong secret 401,
unset secret 503 `cron_not_configured`, no database 503 `no_database`, and the
admin secret does not open it. The route itself is driven through an ASGI
client against the real migrated test database with the network fetch
substituted for the captured fixture.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from api.main import app
from api.routes.internal import CRON_SECRET_ENV, CRON_SECRET_HEADER, nav_all_source
from db.models import FundNav, FundReference
from services import amfi

CRON_SECRET = "test-cron-secret"
CRON_AUTH = {CRON_SECRET_HEADER: CRON_SECRET}
ADMIN_SECRET = "test-admin-secret"
ADMIN_AUTH = {"x-alphadesk-admin-secret": ADMIN_SECRET}

PATH = "/internal/amfi-ingest"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "amfi" / "NAVAll_sample.txt"


@pytest.fixture(autouse=True)
def secrets_are_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CRON_SECRET_ENV, CRON_SECRET)
    monkeypatch.setenv("ALPHADESK_ADMIN_SECRET", ADMIN_SECRET)
    monkeypatch.delenv("ALPHADESK_SINGLE_TENANT", raising=False)
    # The 37-row fixture stands in for a ~14k-scheme file.
    monkeypatch.setattr(amfi, "MIN_SCHEMES", 1)


@pytest_asyncio.fixture
async def gate_client() -> AsyncIterator[AsyncClient]:
    """No DB wiring: every request here must fail at the gate."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


async def test_missing_cron_secret_is_401(gate_client: AsyncClient) -> None:
    response = await gate_client.post(PATH)
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "bad_cron_secret"


async def test_wrong_cron_secret_is_401(gate_client: AsyncClient) -> None:
    response = await gate_client.post(PATH, headers={CRON_SECRET_HEADER: "nope"})
    assert response.status_code == 401


async def test_unset_cron_secret_fails_closed(
    gate_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(CRON_SECRET_ENV, raising=False)
    response = await gate_client.post(PATH, headers=CRON_AUTH)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "cron_not_configured"


async def test_no_database_is_an_honest_503(
    gate_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    response = await gate_client.post(PATH, headers=CRON_AUTH)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "no_database"


async def test_the_admin_secret_does_not_open_the_amfi_route(
    gate_client: AsyncClient,
) -> None:
    response = await gate_client.post(PATH, headers=ADMIN_AUTH)
    assert response.status_code == 401


async def test_unauthorized_request_never_reaches_the_fetch(
    gate_client: AsyncClient,
) -> None:
    """Fail at the gate, before spending a download or a DB write."""
    called = False

    async def _fetch() -> str:
        nonlocal called
        called = True
        return FIXTURE.read_text(encoding="utf-8")

    app.dependency_overrides[nav_all_source] = lambda: _fetch
    try:
        response = await gate_client.post(PATH, headers={CRON_SECRET_HEADER: "nope"})
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 401
    assert called is False


async def test_amfi_ingest_route_writes_rows(db_env: Any) -> None:
    body = FIXTURE.read_text(encoding="utf-8")

    async def _fetch() -> str:
        return body

    app.dependency_overrides[nav_all_source] = lambda: _fetch
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(PATH, headers=CRON_AUTH)
            assert response.status_code == 200, response.text
            payload = response.json()
            # Idempotent by upsert: a retry answers with the same counts.
            again = await client.post(PATH, headers=CRON_AUTH)

        assert payload["rows"] == 37
        assert payload["schemes"] > 0
        assert payload["nav_points"] > 0
        assert payload["unmapped_categories"] == {}
        assert again.status_code == 200
        assert again.json()["schemes"] == payload["schemes"]
    finally:
        app.dependency_overrides.clear()

    async with db_env() as session:
        references = (
            await session.execute(select(func.count()).select_from(FundReference))
        ).scalar_one()
        navs = (await session.execute(select(func.count()).select_from(FundNav))).scalar_one()
    assert references == payload["schemes"]
    assert navs == payload["nav_points"]


async def _post_with(fetch: Any) -> Any:
    app.dependency_overrides[nav_all_source] = lambda: fetch
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return await client.post(PATH, headers=CRON_AUTH)
    finally:
        app.dependency_overrides.clear()


async def _row_counts(db_env: Any) -> tuple[int, int]:
    async with db_env() as session:
        references = (
            await session.execute(select(func.count()).select_from(FundReference))
        ).scalar_one()
        navs = (await session.execute(select(func.count()).select_from(FundNav))).scalar_one()
    return references, navs


@pytest.mark.parametrize(
    "body",
    [
        "<html><body><h1>502 Bad Gateway</h1></body></html>",
        "",
        "__CUT__",
    ],
    ids=["html-error-page", "empty", "cut-off"],
)
async def test_a_bad_file_is_a_502_the_trigger_sees_and_writes_nothing(
    db_env: Any, body: str
) -> None:
    if body == "__CUT__":
        body = FIXTURE.read_text(encoding="utf-8").rstrip("\r\n")[:-6]

    async def _fetch() -> str:
        return body

    response = await _post_with(_fetch)
    assert response.status_code == 502, response.text
    assert response.json()["detail"]["code"] == "amfi_file_rejected"
    assert await _row_counts(db_env) == (0, 0)


async def test_a_file_below_the_scheme_floor_is_a_502(
    db_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(amfi, "MIN_SCHEMES", 1000)

    async def _fetch() -> str:
        return FIXTURE.read_text(encoding="utf-8")

    response = await _post_with(_fetch)
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "amfi_file_rejected"
    assert await _row_counts(db_env) == (0, 0)


async def test_a_non_2xx_from_amfi_is_a_502(db_env: Any) -> None:
    async def _fetch() -> str:
        request = httpx.Request("GET", amfi.AMFI_NAV_URL)
        raise httpx.HTTPStatusError(
            "503", request=request, response=httpx.Response(503, request=request)
        )

    response = await _post_with(_fetch)
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "amfi_fetch_failed"
    assert await _row_counts(db_env) == (0, 0)
