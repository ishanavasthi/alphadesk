"""`/portfolio/targets` and `/portfolio/drift` over HTTP, against the real Postgres.

Pinned here:

1. **Round trip and replace.** PUT returns the set it stored, a second PUT
   replaces it (never merges), and an empty list clears it.
2. **Per-user, in the 404-not-403 posture.** The set has no id in its path, so
   another user's target is not addressable at all: B's reads never show A's
   rows and B's write never touches them.
3. **Durable or an error.** No database: both reads degrade with a note, the
   write is 503 `no_database`.
4. **Validation is the schema's.** Percent bounds, duplicate buckets, blank
   keys and unknown fields are 422s before any row is written.
5. **Drift reads the latest snapshot**, suppresses a failed bucket, and never
   guesses a cause.
6. **It cascades** with the user.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterator

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from api import main
from db.models import AllocationTarget, SnapshotDay, SnapshotHolding, User, utcnow
from tests.clerk_stub import bearer, clerk, clerk_key  # noqa: F401

USER_A = "user_2ccccccccccccccccccccccccca"
USER_B = "user_2cccccccccccccccccccccccccb"
DAY = date(2026, 12, 1)


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ALPHADESK_SINGLE_TENANT", raising=False)
    yield
    main.app.dependency_overrides.clear()


@pytest.fixture
async def client(db_env: Any) -> Any:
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


async def _put(
    client: Any, key: rsa.RSAPrivateKey, user: str, targets: list[dict[str, Any]]
) -> Any:
    return await client.put(
        "/portfolio/targets", json={"targets": targets}, headers=bearer(key, user)
    )


async def _seed_day(
    maker: Any,
    user: str,
    holdings: dict[str, str],
    *,
    buckets_failed: list | None = None,
    captured_on: date = DAY,
) -> None:
    async with maker() as session:
        await session.execute(
            text("INSERT INTO users (id, created_at) VALUES (:i, :t) ON CONFLICT DO NOTHING"),
            {"i": user, "t": utcnow()},
        )
        day = SnapshotDay(
            user_id=user,
            captured_on=captured_on,
            total_value=sum(Decimal(v) for v in holdings.values()),
            buckets_failed=buckets_failed,
            captured_at=datetime(2026, 12, 1, 18, tzinfo=timezone.utc),
        )
        session.add(day)
        await session.flush()
        for asset_type, value in holdings.items():
            session.add(
                SnapshotHolding(
                    snapshot_id=day.id,
                    source="ind_money",
                    external_id=f"{asset_type}:X",
                    asset_type=asset_type,
                    current_value=Decimal(value),
                )
            )
        await session.commit()


# --------------------------------------------------------------------------- #
# 1. Round trip and replace
# --------------------------------------------------------------------------- #
async def test_put_get_round_trip(client: Any, clerk: rsa.RSAPrivateKey) -> None:
    written = await _put(
        client,
        clerk,
        USER_A,
        [
            {"bucket_key": "MF", "target_pct": "40", "band_pct": "3"},
            {"bucket_key": "FD", "target_pct": "60"},
        ],
    )
    assert written.status_code == 200, written.text
    assert written.json()["note"] is None
    rows = {row["bucket_key"]: row for row in written.json()["targets"]}
    assert rows["MF"]["target_pct"] == "40.00"
    assert rows["FD"]["target_pct"] == "60.00"
    assert rows["MF"]["band_pct"] == "3.00"
    assert rows["FD"]["band_pct"] is None
    assert rows["FD"]["effective_band_pct"] == "5.00"

    listed = await client.get("/portfolio/targets", headers=bearer(clerk, USER_A))
    assert listed.json() == written.json()


async def test_put_replaces_and_empty_clears(
    client: Any, db_env: Any, clerk: rsa.RSAPrivateKey
) -> None:
    await _put(client, clerk, USER_A, [{"bucket_key": "MF", "target_pct": "100"}])
    await _put(client, clerk, USER_A, [{"bucket_key": "FD", "target_pct": "100"}])
    listed = await client.get("/portfolio/targets", headers=bearer(clerk, USER_A))
    assert [row["bucket_key"] for row in listed.json()["targets"]] == ["FD"]

    cleared = await _put(client, clerk, USER_A, [])
    assert cleared.status_code == 200
    assert cleared.json()["targets"] == []

    async with db_env() as session:
        count = await session.scalar(select(func.count()).select_from(AllocationTarget))
    assert count == 0


async def test_bucket_keys_normalize_like_asset_types(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    written = await _put(client, clerk, USER_A, [{"bucket_key": " mf ", "target_pct": "100"}])
    assert written.status_code == 200, written.text
    assert written.json()["targets"][0]["bucket_key"] == "MF"


# --------------------------------------------------------------------------- #
# 2. Per-user (404-not-403 posture)
# --------------------------------------------------------------------------- #
async def test_targets_are_per_user_and_never_addressable_by_another(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    await _put(client, clerk, USER_A, [{"bucket_key": "MF", "target_pct": "100"}])

    # B cannot see A's set: there is no id to ask for, so it is not a 403 and
    # not even a 404 -- it simply does not exist from B's side.
    b_listed = await client.get("/portfolio/targets", headers=bearer(clerk, USER_B))
    assert b_listed.json()["targets"] == []

    # And B's write replaces B's set only.
    await _put(client, clerk, USER_B, [{"bucket_key": "FD", "target_pct": "100"}])
    a_listed = await client.get("/portfolio/targets", headers=bearer(clerk, USER_A))
    assert [row["bucket_key"] for row in a_listed.json()["targets"]] == ["MF"]


async def test_every_method_requires_an_identity(client: Any) -> None:
    assert (await client.get("/portfolio/targets")).status_code == 401
    assert (
        await client.put("/portfolio/targets", json={"targets": []})
    ).status_code == 401
    assert (await client.get("/portfolio/drift")).status_code == 401


# --------------------------------------------------------------------------- #
# 3. No database
# --------------------------------------------------------------------------- #
async def test_without_a_database_reads_degrade_and_the_write_is_503(
    no_db_client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    listed = await no_db_client.get("/portfolio/targets", headers=bearer(clerk, USER_A))
    assert listed.status_code == 200
    assert listed.json()["targets"] == []
    assert listed.json()["note"]

    drift = await no_db_client.get("/portfolio/drift", headers=bearer(clerk, USER_A))
    assert drift.status_code == 200
    assert drift.json()["buckets"] == []
    assert drift.json()["note"]

    written = await _put(
        no_db_client, clerk, USER_A, [{"bucket_key": "MF", "target_pct": "100"}]
    )
    assert written.status_code == 503
    assert written.json()["detail"]["code"] == "no_database"


# --------------------------------------------------------------------------- #
# 4. Validation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "targets",
    [
        pytest.param([{"bucket_key": "MF", "target_pct": "-1"}], id="target-below-zero"),
        pytest.param([{"bucket_key": "MF", "target_pct": "100.01"}], id="target-over-100"),
        pytest.param(
            [{"bucket_key": "MF", "target_pct": "100", "band_pct": "-0.01"}], id="band-below-zero"
        ),
        pytest.param(
            [{"bucket_key": "MF", "target_pct": "100", "band_pct": "100.01"}], id="band-over-100"
        ),
        pytest.param(
            [
                {"bucket_key": "MF", "target_pct": "40"},
                {"bucket_key": "MF", "target_pct": "20"},
            ],
            id="duplicate-bucket",
        ),
        pytest.param([{"bucket_key": "  ", "target_pct": "100"}], id="blank-bucket"),
        pytest.param([{"bucket_key": "MF", "target_pct": "40"}], id="sums-under-100"),
        pytest.param(
            [
                {"bucket_key": "MF", "target_pct": "60"},
                {"bucket_key": "FD", "target_pct": "40.01"},
            ],
            id="sums-over-100",
        ),
        pytest.param(
            [{"bucket_key": "MF", "target_pct": "100", "colour": "red"}], id="unknown-field"
        ),
    ],
)
async def test_put_rejects_invalid_targets(
    client: Any, clerk: rsa.RSAPrivateKey, targets: list[dict[str, Any]]
) -> None:
    response = await _put(client, clerk, USER_A, targets)
    assert response.status_code == 422, response.text


# --------------------------------------------------------------------------- #
# 5. Drift
# --------------------------------------------------------------------------- #
async def test_drift_reports_current_vs_target_and_alerts_outside_the_band(
    client: Any, db_env: Any, clerk: rsa.RSAPrivateKey
) -> None:
    await _seed_day(db_env, USER_A, {"MF": "60000", "FD": "40000"})
    await _put(
        client,
        clerk,
        USER_A,
        [
            {"bucket_key": "MF", "target_pct": "50"},
            {"bucket_key": "FD", "target_pct": "35", "band_pct": "10"},
            {"bucket_key": "IND_STOCK", "target_pct": "15"},
        ],
    )

    response = await client.get("/portfolio/drift", headers=bearer(clerk, USER_A))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["as_of"] == DAY.isoformat()
    rows = {row["bucket_key"]: row for row in body["buckets"]}
    assert rows["MF"]["current_pct"] == "60.00"
    assert rows["MF"]["drift_pct"] == "10.00"
    assert rows["MF"]["status"] == "alert"
    assert rows["FD"]["drift_pct"] == "5.00"
    assert rows["FD"]["status"] == "within"
    # Cause is never guessed: the same fixed statement on every row.
    assert {row["cause"] for row in body["buckets"]} == {"unattributed"}
    assert "flow-aware net worth" in body["attribution_note"]


async def test_a_partial_day_with_no_complete_day_is_unknown_and_never_alerts(
    client: Any, db_env: Any, clerk: rsa.RSAPrivateKey
) -> None:
    """The FD bucket throttled, so MF reads as 100% of what was readable. A
    40% MF target must not turn that into a +60 point alert."""
    await _seed_day(
        db_env,
        USER_A,
        {"MF": "100000"},
        buckets_failed=[{"asset_type": "FD", "reason": "throttled"}],
    )
    await _put(
        client,
        clerk,
        USER_A,
        [{"bucket_key": "MF", "target_pct": "40"}, {"bucket_key": "FD", "target_pct": "60"}],
    )

    body = (
        await client.get("/portfolio/drift", headers=bearer(clerk, USER_A))
    ).json()
    rows = {row["bucket_key"]: row for row in body["buckets"]}
    for key in ("MF", "FD"):
        assert (rows[key]["status"], rows[key]["current_pct"], rows[key]["drift_pct"]) == (
            "unknown",
            None,
            None,
        )
        assert rows[key]["partial_reason"] == "partial_day"
    assert body["partial"] == [{"asset_type": "FD", "reason": "throttled"}]
    assert body["note"]


async def test_a_partial_day_falls_back_to_the_latest_complete_day(
    client: Any, db_env: Any, clerk: rsa.RSAPrivateKey
) -> None:
    earlier = DAY - timedelta(days=1)
    await _seed_day(db_env, USER_A, {"MF": "40000", "FD": "60000"}, captured_on=earlier)
    await _seed_day(
        db_env,
        USER_A,
        {"MF": "40000"},
        buckets_failed=[{"asset_type": "FD", "reason": "throttled"}],
    )
    await _put(
        client,
        clerk,
        USER_A,
        [{"bucket_key": "MF", "target_pct": "40"}, {"bucket_key": "FD", "target_pct": "60"}],
    )

    body = (
        await client.get("/portfolio/drift", headers=bearer(clerk, USER_A))
    ).json()
    assert body["as_of"] == earlier.isoformat()
    rows = {row["bucket_key"]: row for row in body["buckets"]}
    assert rows["MF"]["drift_pct"] == "0.00"
    assert rows["FD"]["drift_pct"] == "0.00"
    assert {row["status"] for row in body["buckets"]} == {"within"}
    # The skipped day's failures are still on the response, and the note names
    # the day that was compared.
    assert body["partial"] == [{"asset_type": "FD", "reason": "throttled"}]
    assert earlier.isoformat() in body["note"]


async def test_drift_counts_manual_holdings_and_respects_exclusions(
    client: Any, db_env: Any, clerk: rsa.RSAPrivateKey
) -> None:
    """#65's re-entry flow: the vendor FD row is excluded and entered by hand.
    The FD bucket must hold the manual figure, not the vendor's or both."""
    await _seed_day(db_env, USER_A, {"MF": "50000", "FD": "999999"})
    excluded = await client.post(
        "/portfolio/exclusions",
        json={"source": "ind_money", "external_id": "FD:X", "asset_type": "FD"},
        headers=bearer(clerk, USER_A),
    )
    assert excluded.status_code in (200, 201), excluded.text
    fd = await client.post(
        "/portfolio/fds",
        json={
            "label": "Re-entered FD",
            "principal": "30000",
            "rate_pct": "7",
            "compounding": "quarterly",
            "start_date": (DAY - timedelta(days=10)).isoformat(),
            "maturity_date": (DAY + timedelta(days=355)).isoformat(),
        },
        headers=bearer(clerk, USER_A),
    )
    assert fd.status_code == 201, fd.text
    gold = await client.post(
        "/portfolio/manual-investments",
        json={
            "kind": "gold",
            "label": "Gold",
            "current_value": "20000",
            "valued_on": (DAY - timedelta(days=30)).isoformat(),
        },
        headers=bearer(clerk, USER_A),
    )
    assert gold.status_code == 201, gold.text
    # Valued after the compared day: it did not exist yet on that day.
    late = await client.post(
        "/portfolio/manual-investments",
        json={
            "kind": "real_estate",
            "label": "Flat",
            "current_value": "5000000",
            "valued_on": (DAY + timedelta(days=1)).isoformat(),
        },
        headers=bearer(clerk, USER_A),
    )
    assert late.status_code == 201, late.text
    await _put(
        client,
        clerk,
        USER_A,
        [
            {"bucket_key": "MF", "target_pct": "50"},
            {"bucket_key": "FD", "target_pct": "30"},
            {"bucket_key": "UNKNOWN", "target_pct": "20"},
        ],
    )

    body = (
        await client.get("/portfolio/drift", headers=bearer(clerk, USER_A))
    ).json()
    rows = {row["bucket_key"]: row for row in body["buckets"]}
    fd_value = Decimal(rows["FD"]["current_value"])
    # 30000 principal plus ten days of accrual — nowhere near the vendor's 999999.
    assert Decimal("30000") <= fd_value < Decimal("30100")
    assert Decimal(rows["UNKNOWN"]["current_value"]) == Decimal("20000")
    assert "RE" not in rows
    assert {rows[k]["status"] for k in ("MF", "FD", "UNKNOWN")} == {"within"}


async def test_nothing_to_measure_is_no_drift_not_minus_target(
    client: Any, db_env: Any, clerk: rsa.RSAPrivateKey
) -> None:
    await _seed_day(db_env, USER_A, {})
    await _put(client, clerk, USER_A, [{"bucket_key": "MF", "target_pct": "100"}])

    body = (
        await client.get("/portfolio/drift", headers=bearer(clerk, USER_A))
    ).json()
    mf = body["buckets"][0]
    assert (mf["status"], mf["current_pct"], mf["drift_pct"]) == ("unknown", None, None)
    assert mf["partial_reason"] == "nothing_to_measure"


async def test_drift_without_a_snapshot_is_empty_with_a_note(
    client: Any, clerk: rsa.RSAPrivateKey
) -> None:
    await _put(client, clerk, USER_A, [{"bucket_key": "MF", "target_pct": "100"}])
    body = (
        await client.get("/portfolio/drift", headers=bearer(clerk, USER_A))
    ).json()
    assert body["as_of"] is None
    assert body["note"]
    assert body["buckets"][0]["status"] == "unknown"


# --------------------------------------------------------------------------- #
# 6. Cascade
# --------------------------------------------------------------------------- #
async def test_deleting_the_user_leaves_zero_targets(
    client: Any, db_env: Any, clerk: rsa.RSAPrivateKey
) -> None:
    await _put(client, clerk, USER_A, [{"bucket_key": "MF", "target_pct": "100"}])
    async with db_env() as session:
        await session.execute(User.__table__.delete().where(User.id == USER_A))
        await session.commit()
        count = await session.scalar(select(func.count()).select_from(AllocationTarget))
    assert count == 0
