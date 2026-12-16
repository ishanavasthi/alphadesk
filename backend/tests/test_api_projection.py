"""`POST /portfolio/projection` (issue #57) — the arithmetic surface over HTTP.

What is pinned here is the framing as much as the numbers: the response always
carries `basis: "arithmetic"` and the shared `label`, money is serialized as
decimal strings, and the route is behind the same identity gate as the rest of
`/portfolio/*` even though it reads no source and no database. The arithmetic
itself is pinned in `test_projection.py`.
"""

from __future__ import annotations

from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from api.main import app
from portfolio.projection import LABEL

BODY = {
    "corpus": "1000000",
    "cagr_pct": "12",
    "monthly_contribution": "10000",
    "years": 5,
}


@pytest.fixture(autouse=True)
def local_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    """Headerless requests authenticate as ``"local"`` (single-tenant dev)."""
    monkeypatch.setenv("ALPHADESK_SINGLE_TENANT", "1")


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


def test_returns_the_labelled_year_by_year_series(client: TestClient) -> None:
    response = client.post("/portfolio/projection", json=BODY)
    assert response.status_code == 200
    body = response.json()

    # The framing, not an optional decoration.
    assert body["basis"] == "arithmetic"
    assert body["label"] == LABEL
    assert "not an AI prediction" in body["label"]
    assert body["currency"] == "INR"

    assert body["assumptions"] == {
        "corpus": "1000000.00",
        "cagr_pct": "12",
        "monthly_contribution": "10000.00",
        "years": 5,
        "compounding": "monthly",
        "contribution_timing": "end_of_month",
    }
    series = body["series"]
    assert [point["year"] for point in series] == [0, 1, 2, 3, 4, 5]
    assert series[0] == {
        "year": 0,
        "value": "1000000.00",
        "contributed": "0",
        "growth": "0",
    }
    # Money is a decimal string everywhere, never a JSON float.
    for point in series:
        for field in ("value", "contributed", "growth"):
            assert isinstance(point[field], str)
    assert series[-1]["contributed"] == "600000.00"
    assert float(series[-1]["value"]) > 1600000


def test_same_body_same_answer(client: TestClient) -> None:
    assert (
        client.post("/portfolio/projection", json=BODY).json()
        == client.post("/portfolio/projection", json=BODY).json()
    )


def test_zero_corpus_and_zero_contribution_is_a_zero_line(client: TestClient) -> None:
    body = client.post(
        "/portfolio/projection",
        json={"corpus": "0", "cagr_pct": "12", "monthly_contribution": "0", "years": 1},
    ).json()
    assert [point["value"] for point in body["series"]] == ["0.00", "0.00"]


def test_negative_assumption_is_accepted_and_declines(client: TestClient) -> None:
    body = client.post(
        "/portfolio/projection",
        json={"corpus": "100000", "cagr_pct": "-10", "monthly_contribution": "0", "years": 3},
    ).json()
    values = [float(point["value"]) for point in body["series"]]
    assert values == sorted(values, reverse=True)
    assert values[-1] > 0


@pytest.mark.parametrize(
    "patch",
    [
        {"corpus": "-1"},
        {"monthly_contribution": "-1"},
        {"cagr_pct": "-100"},
        # The schema and the arithmetic agree on the floor: (-100, -99] is a
        # 422 at the boundary, not a 500 from the module's own check.
        {"cagr_pct": "-99.5"},
        {"cagr_pct": "-99"},
        {"cagr_pct": "100.01"},
        # Huge amounts are bounded rather than overflowing the paise rounding.
        {"corpus": "1e30"},
        {"monthly_contribution": "1e30"},
        {"corpus": "1000000000000.01"},
        {"years": 0},
        {"years": 41},
        {"cagr": "12"},  # extra="forbid": a typo is a 422, not a silent default
    ],
)
def test_out_of_range_assumptions_are_422(client: TestClient, patch: dict) -> None:
    response = client.post("/portfolio/projection", json={**BODY, **patch})
    assert response.status_code == 422


def test_largest_allowed_scenario_still_answers(client: TestClient) -> None:
    """The worst case the bounds allow (max amounts, 100%, 40y) computes."""
    from portfolio.projection import MAX_AMOUNT

    body = {
        "corpus": str(MAX_AMOUNT),
        "cagr_pct": "100",
        "monthly_contribution": str(MAX_AMOUNT),
        "years": 40,
    }
    response = client.post("/portfolio/projection", json=body)
    assert response.status_code == 200
    assert len(response.json()["series"]) == 41


def test_gate_rejects_anonymous(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same gate as every other /portfolio route, even though this one is pure."""
    monkeypatch.delenv("ALPHADESK_SINGLE_TENANT", raising=False)
    assert client.post("/portfolio/projection", json=BODY).status_code == 401
