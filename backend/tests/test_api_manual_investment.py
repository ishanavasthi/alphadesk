"""`/portfolio/manual-investments` over HTTP against the real app and Postgres.

Issue #55's surface is B10's posture applied to the holdings whose value only
the user can state. The claims pinned here:

1. **CRUD round-trips, and the stated value is the value.** No accrual, no
   appreciation — P&L is derived from the optional cost basis and nothing else.
2. **A caller sees and edits only their own.** Another user's id is a **404**,
   never a 403.
3. **Durable data or an error.** No `DATABASE_URL` ⇒ reads degrade to an empty
   list with a note, writes answer **503 `no_database`**.
4. **The merge is additive.** Manual rows join the matching bucket in
   `/portfolio/holdings` and `/portfolio/holdings/all` after the read-through
   cache; `/portfolio/summary` gains a `manual_investments` block; every vendor
   figure is byte-identical.
5. **It cascades.** `DELETE /account` leaves zero rows (also pinned in
   `test_account_deletion.py`).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterator

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from api import main
from api.routes import portfolio as portfolio_routes
from api.routes.overview import _overview_key
from api.routes.portfolio import connector_for_request, manual_holding_models
from db.models import ManualFd, ManualInvestment, User, utcnow
from portfolio.connectors import StubConnector
from services import adoption, portfolio_cache
from services.snapshots import attributed_day
from tests.clerk_stub import bearer, clerk, clerk_key  # noqa: F401
from tools import ind_money_auth as auth

USER_A = "user_2ffffffffffffffffffffffffd"
USER_B = "user_2ffffffffffffffffffffffffe"

#: A comfortably past date, so the "not in the future" guard never makes these
#: tests depend on the day they run.
GOLD = {
    "kind": "gold",
    "label": "Family gold",
    "invested_amount": "250000",
    "current_value": "400000",
    "valued_on": "2024-08-01",
}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ALPHADESK_SINGLE_TENANT", raising=False)
    monkeypatch.delenv(adoption.OPERATOR_EMAIL_ENV, raising=False)
    auth.reset_auth_stores()
    adoption.reset_adoption_cache()
    portfolio_routes.reset_connector()
    yield
    auth.reset_auth_stores()
    adoption.reset_adoption_cache()
    portfolio_routes.reset_connector()
    main.app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def no_opportunistic_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """The summary's background capture is not this card's business."""
    monkeypatch.setattr(portfolio_routes, "schedule_capture_if_missing", lambda *a, **k: None)


@pytest.fixture
async def client(db_env: Any) -> Any:
    main.app.dependency_overrides[connector_for_request] = lambda: StubConnector()
    async with AsyncClient(
        transport=ASGITransport(app=main.app), base_url="http://testserver"
    ) as http:
        yield http


@pytest.fixture
async def no_db_client(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    async with AsyncClient(
        transport=ASGITransport(app=main.app), base_url="http://testserver"
    ) as http:
        yield http


async def _create(client: Any, key: rsa.RSAPrivateKey, user: str, **overrides: Any) -> dict:
    body = {**GOLD, **overrides}
    response = await client.post(
        "/portfolio/manual-investments", json=body, headers=bearer(key, user)
    )
    assert response.status_code == 201, response.text
    return response.json()


# --------------------------------------------------------------------------- #
# 1. CRUD round-trip
# --------------------------------------------------------------------------- #
async def test_create_returns_201_and_the_full_row_shape(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    row = await _create(client, clerk, USER_A)

    assert set(row) == {
        "id",
        "kind",
        "asset_type",
        "asset_type_raw",
        "label",
        "invested_amount",
        "current_value",
        "pnl",
        "pnl_pct",
        "valued_on",
        "created_at",
        "updated_at",
    }
    assert row["kind"] == "gold"
    # Where the row lands in the normalized model, stated on the wire.
    assert row["asset_type"] == "UNKNOWN"
    assert row["asset_type_raw"] == "GOLD"
    assert row["label"] == "Family gold"
    # Money is a string, never a JSON number.
    assert row["invested_amount"] == "250000.00"
    assert row["current_value"] == "400000.00"
    assert row["pnl"] == "150000.00"
    assert row["pnl_pct"] == "60.00"
    assert row["valued_on"] == "2024-08-01"
    assert row["id"] and len(row["id"]) == 32


async def test_create_without_a_cost_basis_has_no_pnl(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    body = {k: v for k, v in GOLD.items() if k != "invested_amount"}
    response = await client.post(
        "/portfolio/manual-investments", json=body, headers=bearer(clerk, USER_A)
    )
    assert response.status_code == 201, response.text
    row = response.json()
    assert row["invested_amount"] is None
    assert row["pnl"] is None
    assert row["pnl_pct"] is None


async def test_list_returns_what_was_created_and_a_null_note(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    created = await _create(client, clerk, USER_A)
    body = (
        await client.get("/portfolio/manual-investments", headers=bearer(clerk, USER_A))
    ).json()
    assert body["note"] is None
    assert [row["id"] for row in body["investments"]] == [created["id"]]


async def test_list_is_ordered_by_most_recently_valued(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    older = await _create(client, clerk, USER_A, label="Older", valued_on="2023-01-01")
    newer = await _create(client, clerk, USER_A, label="Newer", valued_on="2025-01-01")
    body = (
        await client.get("/portfolio/manual-investments", headers=bearer(clerk, USER_A))
    ).json()
    assert [row["id"] for row in body["investments"]] == [newer["id"], older["id"]]


async def test_editing_the_value_moves_the_pnl(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    row = await _create(client, clerk, USER_A)
    response = await client.patch(
        f"/portfolio/manual-investments/{row['id']}",
        json={"current_value": "500000"},
        headers=bearer(clerk, USER_A),
    )
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited["current_value"] == "500000.00"
    assert edited["pnl"] == "250000.00"
    assert edited["pnl_pct"] == "100.00"
    # Untouched fields survive a partial edit.
    assert edited["label"] == row["label"]
    assert edited["kind"] == row["kind"]


async def test_an_explicit_null_clears_the_cost_basis(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    """The one field where null is meaningful: "I no longer know what I paid"."""
    row = await _create(client, clerk, USER_A)
    response = await client.patch(
        f"/portfolio/manual-investments/{row['id']}",
        json={"invested_amount": None},
        headers=bearer(clerk, USER_A),
    )
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited["invested_amount"] is None
    assert edited["pnl"] is None


async def test_an_empty_patch_body_changes_nothing(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    row = await _create(client, clerk, USER_A)
    response = await client.patch(
        f"/portfolio/manual-investments/{row['id']}", json={}, headers=bearer(clerk, USER_A)
    )
    assert response.status_code == 200
    unchanged = response.json()
    assert {k: v for k, v in unchanged.items() if k != "updated_at"} == {
        k: v for k, v in row.items() if k != "updated_at"
    }


async def test_delete_removes_the_row(client: Any, clerk: rsa.RSAPrivateKey) -> None:
    row = await _create(client, clerk, USER_A)
    response = await client.delete(
        f"/portfolio/manual-investments/{row['id']}", headers=bearer(clerk, USER_A)
    )
    assert response.status_code == 204
    assert response.content == b""
    body = (
        await client.get("/portfolio/manual-investments", headers=bearer(clerk, USER_A))
    ).json()
    assert body["investments"] == []
    again = await client.delete(
        f"/portfolio/manual-investments/{row['id']}", headers=bearer(clerk, USER_A)
    )
    assert again.status_code == 404


# --------------------------------------------------------------------------- #
# 2. Ownership — 404, never 403
# --------------------------------------------------------------------------- #
async def test_another_users_rows_are_invisible(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    await _create(client, clerk, USER_A)
    body = (
        await client.get("/portfolio/manual-investments", headers=bearer(clerk, USER_B))
    ).json()
    assert body["investments"] == []


async def test_patching_another_users_row_is_404_and_leaves_it_alone(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    row = await _create(client, clerk, USER_A)
    response = await client.patch(
        f"/portfolio/manual-investments/{row['id']}",
        json={"label": "stolen"},
        headers=bearer(clerk, USER_B),
    )
    assert response.status_code == 404
    owner = (
        await client.get("/portfolio/manual-investments", headers=bearer(clerk, USER_A))
    ).json()
    assert owner["investments"][0]["label"] == "Family gold"


async def test_deleting_another_users_row_is_404(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    row = await _create(client, clerk, USER_A)
    response = await client.delete(
        f"/portfolio/manual-investments/{row['id']}", headers=bearer(clerk, USER_B)
    )
    assert response.status_code == 404


async def test_an_id_that_never_existed_is_also_404(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    response = await client.patch(
        "/portfolio/manual-investments/deadbeefdeadbeefdeadbeefdeadbeef",
        json={"label": "x"},
        headers=bearer(clerk, USER_A),
    )
    assert response.status_code == 404


# --------------------------------------------------------------------------- #
# 3. The identity gate
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/portfolio/manual-investments", None),
        ("POST", "/portfolio/manual-investments", GOLD),
        ("PATCH", "/portfolio/manual-investments/abc", {"label": "x"}),
        ("DELETE", "/portfolio/manual-investments/abc", None),
    ],
)
async def test_every_method_requires_an_identity(
    client: Any, method: str, path: str, body: Any
) -> None:
    response = await client.request(method, path, json=body)
    assert response.status_code == 401


async def test_single_tenant_dev_creates_the_local_users_row_for_the_fk(
    client: Any, db_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")
    response = await client.post("/portfolio/manual-investments", json=GOLD)
    assert response.status_code == 201, response.text
    async with db_env() as session:
        assert (
            await session.execute(select(User).where(User.id == "local"))
        ).scalars().first() is not None
        stored = (await session.execute(select(ManualInvestment))).scalars().all()
        assert [row.user_id for row in stored] == ["local"]


# --------------------------------------------------------------------------- #
# 4. Validation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"kind": "beanie-babies"}, id="unknown-kind"),
        pytest.param({"kind": "fd"}, id="fd-belongs-to-its-own-card"),
        pytest.param({"current_value": "0"}, id="zero-value"),
        pytest.param({"current_value": "-1"}, id="negative-value"),
        pytest.param({"invested_amount": "0"}, id="zero-cost-basis"),
        pytest.param({"label": "   "}, id="blank-label"),
        pytest.param({"label": "x" * 121}, id="label-too-long"),
        pytest.param({"valued_on": "2999-01-01"}, id="future-date"),
        pytest.param({"valued_on": "not-a-date"}, id="non-date"),
        pytest.param({"current_value": "not-a-number"}, id="non-numeric"),
        pytest.param({"nickname": "extra"}, id="unknown-field"),
    ],
)
async def test_create_rejects_a_nonsense_row(
    client: Any, clerk: rsa.RSAPrivateKey, overrides: dict
) -> None:
    response = await client.post(
        "/portfolio/manual-investments",
        json={**GOLD, **overrides},
        headers=bearer(clerk, USER_A),
    )
    assert response.status_code == 422, response.text


async def test_a_missing_required_field_is_422(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    response = await client.post(
        "/portfolio/manual-investments",
        json={"label": "only a label"},
        headers=bearer(clerk, USER_A),
    )
    assert response.status_code == 422


async def test_patch_cannot_set_a_future_valued_on_against_the_stored_row(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    row = await _create(client, clerk, USER_A)
    response = await client.patch(
        f"/portfolio/manual-investments/{row['id']}",
        json={"valued_on": "2999-01-01"},
        headers=bearer(clerk, USER_A),
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_terms"


# --------------------------------------------------------------------------- #
# 5. No database — read degrades, write refuses
# --------------------------------------------------------------------------- #
async def test_list_without_a_database_is_200_with_a_note(
    no_db_client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    response = await no_db_client.get(
        "/portfolio/manual-investments", headers=bearer(clerk, USER_A)
    )
    assert response.status_code == 200
    body = response.json()
    assert body["investments"] == []
    assert "database" in (body["note"] or "").lower()


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/portfolio/manual-investments", GOLD),
        ("PATCH", "/portfolio/manual-investments/abc", {"label": "x"}),
        ("DELETE", "/portfolio/manual-investments/abc", None),
    ],
)
async def test_writes_without_a_database_are_503(
    no_db_client: Any,
    clerk: rsa.RSAPrivateKey,
    method: str,
    path: str,
    body: Any,
) -> None:
    response = await no_db_client.request(
        method, path, json=body, headers=bearer(clerk, USER_A)
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "no_database"


# --------------------------------------------------------------------------- #
# 6. The additive merge into the dashboard
# --------------------------------------------------------------------------- #
EPF = {
    "kind": "epf",
    "label": "Old employer EPF",
    "invested_amount": None,
    "current_value": "850000",
    "valued_on": "2024-06-01",
}


async def test_holdings_epf_carries_the_manual_row(client: Any, clerk: rsa.RSAPrivateKey) -> None:
    row = await _create(client, clerk, USER_A, **EPF)
    body = (
        await client.get("/portfolio/holdings?asset_type=EPF", headers=bearer(clerk, USER_A))
    ).json()
    manual = [h for h in body["holdings"] if h["source"] == "manual"]
    assert len(manual) == 1
    assert manual[0]["external_id"] == row["id"]
    assert manual[0]["asset_type"] == "EPF"
    assert manual[0]["name"] == "Old employer EPF"
    assert manual[0]["current_value"] == "850000.00"
    assert manual[0]["invested_amount"] is None


async def test_a_new_row_appears_immediately_despite_the_holdings_cache(
    client: Any, clerk: rsa.RSAPrivateKey, db_env: Any
) -> None:
    await client.get("/portfolio/holdings?asset_type=EPF", headers=bearer(clerk, USER_A))
    await _create(client, clerk, USER_A, **EPF)
    body = (
        await client.get("/portfolio/holdings?asset_type=EPF", headers=bearer(clerk, USER_A))
    ).json()
    assert len([h for h in body["holdings"] if h["source"] == "manual"]) == 1

    async with db_env() as session:
        from db.models import PortfolioCache

        cached = (
            await session.execute(
                select(PortfolioCache).where(
                    PortfolioCache.user_id == USER_A,
                    PortfolioCache.cache_key == "holdings:EPF",
                )
            )
        ).scalars().one()
    assert all(h["source"] != "manual" for h in cached.payload["holdings"])


async def test_holdings_all_carries_the_manual_row_in_its_bucket(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    async def _epf_bucket() -> dict:
        body = (
            await client.get("/portfolio/holdings/all", headers=bearer(clerk, USER_A))
        ).json()
        return next(b for b in body["buckets"] if b["asset_type"] == "EPF")

    # Warm every bucket's cache first, so the second read takes the cached path
    # (phase 1) that also has to merge the manual row.
    await _epf_bucket()
    row = await _create(client, clerk, USER_A, **EPF)

    epf = await _epf_bucket()
    manual = [h for h in epf["holdings"] if h["source"] == "manual"]
    assert [h["external_id"] for h in manual] == [row["id"]]


class _NoUnknownConnector(StubConnector):
    """A source whose snapshot reports no UNKNOWN bucket (IND Money's usual)."""

    async def fetch_snapshot(self, user_id: str) -> Any:
        snapshot = await super().fetch_snapshot(user_id)
        return snapshot.model_copy(
            update={
                "by_asset_type": [
                    s for s in snapshot.by_asset_type if s.asset_type_raw != "US_STOCK_WALLET"
                ]
            }
        )


async def test_holdings_all_lists_manual_rows_in_buckets_the_source_never_reported(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    """Gold, unlisted equity and "other" land in UNKNOWN, and real estate in RE:
    buckets the source may not report at all. They count toward net worth, so
    they must reach the holdings table too."""
    main.app.dependency_overrides[connector_for_request] = lambda: _NoUnknownConnector()
    gold = await _create(client, clerk, USER_A)
    other = await _create(client, clerk, USER_A, kind="other", label="Art")
    flat = await _create(client, clerk, USER_A, kind="real_estate", label="Flat")

    for fresh in ("?fresh=1", ""):
        body = (
            await client.get(f"/portfolio/holdings/all{fresh}", headers=bearer(clerk, USER_A))
        ).json()
        by_type = {b["asset_type"]: b for b in body["buckets"]}
        assert by_type["UNKNOWN"]["status"] == "ok"
        assert sorted(h["external_id"] for h in by_type["UNKNOWN"]["holdings"]) == sorted(
            [gold["id"], other["id"]]
        )
        assert [h["external_id"] for h in by_type["RE"]["holdings"]] == [flat["id"]]
        # The source's own buckets come first, in the order it reported them.
        assert {b["asset_type"] for b in body["buckets"][-2:]} == {"UNKNOWN", "RE"}


async def test_holdings_all_adds_no_bucket_without_manual_rows(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    main.app.dependency_overrides[connector_for_request] = lambda: _NoUnknownConnector()
    body = (
        await client.get("/portfolio/holdings/all?fresh=1", headers=bearer(clerk, USER_A))
    ).json()
    assert "UNKNOWN" not in {b["asset_type"] for b in body["buckets"]}
    assert "RE" not in {b["asset_type"] for b in body["buckets"]}


async def test_other_asset_types_are_byte_identical(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    async def _mf() -> dict:
        body = (
            await client.get(
                "/portfolio/holdings?asset_type=MF&fresh=1", headers=bearer(clerk, USER_A)
            )
        ).json()
        for row in body["holdings"]:
            row.pop("as_of")
        return body

    before = await _mf()
    await _create(client, clerk, USER_A, **EPF)
    assert await _mf() == before


async def test_summary_gains_the_manual_investments_block(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    before = (
        await client.get("/portfolio/summary?fresh=1", headers=bearer(clerk, USER_A))
    ).json()
    assert before["manual_investments"] == {"total": "0", "count": 0}
    # B10's block is untouched by this card.
    assert before["manual"] == {"total": "0", "fd_count": 0}

    await _create(client, clerk, USER_A, **EPF)
    await _create(client, clerk, USER_A)

    after = (
        await client.get("/portfolio/summary?fresh=1", headers=bearer(clerk, USER_A))
    ).json()
    assert after["manual_investments"] == {"total": "1250000.00", "count": 2}
    assert after["manual"] == {"total": "0", "fd_count": 0}

    ignored = {"manual", "manual_investments", "as_of"}
    assert {k: v for k, v in after.items() if k not in ignored} == {
        k: v for k, v in before.items() if k not in ignored
    }


async def test_the_summary_block_is_never_served_stale_from_the_cache(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    await client.get("/portfolio/summary", headers=bearer(clerk, USER_A))
    await _create(client, clerk, USER_A, **EPF)
    cached = (
        await client.get("/portfolio/summary", headers=bearer(clerk, USER_A))
    ).json()
    assert cached["manual_investments"] == {"total": "850000.00", "count": 1}


async def test_the_summary_block_is_zero_without_a_database(
    no_db_client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    main.app.dependency_overrides[connector_for_request] = lambda: StubConnector()
    body = (
        await no_db_client.get("/portfolio/summary", headers=bearer(clerk, USER_A))
    ).json()
    assert body["manual_investments"] == {"total": "0", "count": 0}


# --------------------------------------------------------------------------- #
# 7. What the AI overview sees
# --------------------------------------------------------------------------- #
FD = {
    "label": "HDFC Bank FD",
    "principal": "100000",
    "rate_pct": "8",
    "compounding": "quarterly",
    "start_date": "2025-01-01",
    "maturity_date": "2026-01-01",
}


async def test_the_overview_metrics_see_both_manual_systems(
    client: Any, clerk: rsa.RSAPrivateKey, db_env: Any
) -> None:
    """A manual holding is a `Holding` like any other, so the metrics function
    that writes the AI narrative must receive it too."""
    await _create(client, clerk, USER_A, **EPF)
    response = await client.post(
        "/portfolio/fds", json=FD, headers=bearer(clerk, USER_A)
    )
    assert response.status_code == 201, response.text

    async with db_env() as session:
        rows = await manual_holding_models(session, USER_A)

    assert sorted((h.source, h.asset_type.value) for h in rows) == [
        ("manual", "EPF"),
        ("manual", "FD"),
    ]
    epf = next(h for h in rows if h.asset_type.value == "EPF")
    assert epf.current_value == 850000


def _complete_metrics(raw: str) -> dict[str, dict]:
    import json

    for block in raw.split("\n\n"):
        lines = block.splitlines()
        if any(line.startswith("event: complete") for line in lines):
            data = "".join(line[5:].strip() for line in lines if line.startswith("data:"))
            return {m["key"]: m for m in json.loads(data)["metrics"]}
    raise AssertionError("no complete event in stream")


async def test_the_overview_totals_include_manual_holdings_consistently(
    client: Any, clerk: rsa.RSAPrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concentration is taken over holding rows and shares off the snapshot's
    totals; both must describe one portfolio — the dashboard's, manual
    holdings included."""
    from api.routes import overview as overview_routes

    monkeypatch.setattr(overview_routes, "_llm_configured", lambda: False)

    async def _metrics() -> dict[str, dict]:
        response = await client.post(
            "/portfolio/overview?force=1", headers=bearer(clerk, USER_A)
        )
        assert response.status_code == 200, response.text
        return _complete_metrics(response.text)

    before = await _metrics()
    await _create(client, clerk, USER_A)  # gold: 400000 at a 250000 basis
    after = await _metrics()

    def _num(metric: dict) -> float:
        return float(metric["value"])

    assert _num(after["net_worth"]) == _num(before["net_worth"]) + 400000
    assert _num(after["current_value"]) == _num(before["current_value"]) + 400000
    assert _num(after["invested_total"]) == _num(before["invested_total"]) + 250000
    assert _num(after["pnl"]) == _num(before["pnl"]) + 150000
    # Equity share's denominator grew with the gold; its numerator did not.
    assert _num(after["equity_share"]) < _num(before["equity_share"])
    assert _num(after["holdings_count"]) == _num(before["holdings_count"]) + 1


async def test_a_write_discards_todays_saved_overview(
    client: Any, clerk: rsa.RSAPrivateKey, db_env: Any
) -> None:
    """The saved narrative is about the metrics as they were; a manual write
    changes them, so replaying it would describe a portfolio that no longer
    exists."""
    key = _overview_key(attributed_day(datetime.now(timezone.utc)))

    async def saved() -> Any:
        async with db_env() as session:
            return await portfolio_cache.get(session, USER_A, key)

    async def save() -> None:
        async with db_env() as session:
            await session.execute(
                text("INSERT INTO users (id, created_at) VALUES (:i, :t) ON CONFLICT DO NOTHING"),
                {"i": USER_A, "t": utcnow()},
            )
            await session.commit()
            await portfolio_cache.put(session, USER_A, key, {"narrative": []})

    await save()
    row = await _create(client, clerk, USER_A)
    assert await saved() is None

    await save()
    await client.patch(
        f"/portfolio/manual-investments/{row['id']}",
        json={"current_value": "420000"},
        headers=bearer(clerk, USER_A),
    )
    assert await saved() is None

    await save()
    await client.delete(
        f"/portfolio/manual-investments/{row['id']}", headers=bearer(clerk, USER_A)
    )
    assert await saved() is None


# --------------------------------------------------------------------------- #
# 8. The cascade
# --------------------------------------------------------------------------- #
async def test_deleting_the_user_leaves_zero_manual_investments(
    client: Any, clerk: rsa.RSAPrivateKey, db_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _no_revoke(user_id: str) -> dict:
        return {"revoked": False}

    monkeypatch.setattr("api.routes.account.revoke_only", _no_revoke)

    await _create(client, clerk, USER_A)
    await _create(client, clerk, USER_B, label="Someone else's gold")

    response = await client.request("DELETE", "/account", headers=bearer(clerk, USER_A))
    assert response.status_code == 200, response.text

    async with db_env() as session:
        remaining = (await session.execute(select(ManualInvestment))).scalars().all()
        # And the FD table is untouched by this card's rows.
        assert (await session.execute(select(ManualFd))).scalars().all() == []
    assert [row.user_id for row in remaining] == [USER_B]
