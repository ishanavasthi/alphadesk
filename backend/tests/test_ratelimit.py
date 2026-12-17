"""Request rate limits on the expensive surfaces (card L1).

The middleware answers **429** past two ceilings — a per-caller cap and a global
cap — on `/analyze`, `/portfolio/overview` and `/auth/login`, and separately (its
own IP-keyed counter) on the browser error intake `/internal/client-error`. This
is the request-rate limit; it is distinct from the overview's daily *spend* cap
(`test_overview_api.py::test_overview_over_spend_cap_degrades`), which degrades
rather than erroring because A1 forbids an error there.

Every request here is stopped **at the middleware**, before any auth or DB work,
so the tests need no database and no token: a guarded path with the caps set low
429s on its own.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from api.main import app
from api.ratelimit import CLIENT_ERROR_PATH, GUARDED_PATHS, reset_rate_limits


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # A generous window so a whole test lands inside one bucket.
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "3600")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    reset_rate_limits()
    yield
    reset_rate_limits()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def _post(client: TestClient, path: str, **kw):
    # A GET on /portfolio/overview is a 405, but the limiter runs first, so for
    # counting we hit the real method each endpoint takes.
    return client.post(path, **kw)


def test_per_caller_cap_returns_429(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the per-caller ceiling, the same caller gets 429 with Retry-After."""
    monkeypatch.setenv("RATE_LIMIT_PER_CALLER_MAX", "3")
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_MAX", "1000")

    seen_429 = False
    for _ in range(10):
        resp = _post(client, "/auth/login")
        if resp.status_code == 429:
            seen_429 = True
            assert resp.json()["detail"]["code"] == "rate_limited"
            assert int(resp.headers["retry-after"]) >= 1
            break
        # Below the cap the request passes the limiter (and then 401s on auth —
        # the point is it was *not* a 429).
        assert resp.status_code != 429
    assert seen_429, "the per-caller cap never tripped"


def test_global_cap_returns_429(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The global ceiling trips even across distinct callers (distinct tokens)."""
    monkeypatch.setenv("RATE_LIMIT_PER_CALLER_MAX", "1000")
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_MAX", "3")

    seen_429 = False
    for i in range(10):
        # A different bearer per request → a different per-caller key, so only
        # the *global* cap can stop these.
        resp = _post(client, "/auth/login", headers={"Authorization": f"Bearer tok-{i}"})
        if resp.status_code == 429:
            seen_429 = True
            break
    assert seen_429, "the global cap never tripped"


def test_unguarded_paths_are_never_rate_limited(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path outside the guarded set is untouched no matter how low the cap."""
    monkeypatch.setenv("RATE_LIMIT_PER_CALLER_MAX", "1")
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_MAX", "1")
    for _ in range(20):
        assert client.get("/").status_code == 200


def test_the_limiter_can_be_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "0")
    monkeypatch.setenv("RATE_LIMIT_PER_CALLER_MAX", "1")
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_MAX", "1")
    for _ in range(10):
        # No 429 — every one reaches the endpoint (and 401s on missing auth).
        assert _post(client, "/auth/login").status_code != 429


def test_429_carries_cors_headers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cross-origin 429 must still carry `Access-Control-Allow-Origin`.

    CORS is the **outermost** middleware (added last), so it wraps the limiter's
    429 on the way out. If it did not — if the limiter sat outside CORS — a
    browser would receive the 429 with no CORS header and surface it as an opaque
    network error instead of the 429 + `Retry-After` we sent.
    """
    monkeypatch.setenv("RATE_LIMIT_PER_CALLER_MAX", "1")
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_MAX", "1000")
    origin = "http://localhost:3000"

    seen = None
    for _ in range(5):
        resp = _post(client, "/auth/login", headers={"Origin": origin})
        if resp.status_code == 429:
            seen = resp
            break
    assert seen is not None, "the per-caller cap never tripped"
    assert seen.headers.get("access-control-allow-origin") == origin


def test_options_is_exempt_from_the_count(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preflight must not burn a slot — otherwise N real calls cost 2N.

    A plain `OPTIONS` (no CORS-preflight headers) passes through CORS to the
    limiter, which exempts it: any number of them never 429s, and the one real
    slot the cap allows is still there afterward.
    """
    monkeypatch.setenv("RATE_LIMIT_PER_CALLER_MAX", "1")
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_MAX", "1")

    for _ in range(10):
        assert client.options("/auth/login").status_code != 429
    # The single allowed request still gets through — the OPTIONS did not count.
    assert _post(client, "/auth/login").status_code != 429


def test_a_preflight_answer_is_reusable_for_two_hours(client: TestClient) -> None:
    """Every dashboard read carries `Authorization`, so each URL is preflighted.

    From India each preflight is a full round trip to us-east-1 (~230 ms) in
    front of the real request. 7200 s is Chromium's ceiling for reusing the
    answer; the old 600 s default re-paid it on any visit after ten minutes.
    """
    resp = client.options(
        "/portfolio/summary",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-max-age") == "7200"


def test_guarded_surfaces() -> None:
    """Every guarded path is named here; adding one is a deliberate edit.

    The browser error intake (issue #62) is deliberately *not* in this set: it
    has its own counter (see the client-error tests below).
    """
    assert set(GUARDED_PATHS) == {"/analyze", "/portfolio/overview", "/auth/login"}
    assert CLIENT_ERROR_PATH == "/internal/client-error"


_REPORT = {"message": "boom", "source": "error"}


def test_flooding_the_error_intake_does_not_lock_out_paid_surfaces(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An anonymous flood of error reports cannot 429 `/analyze` or `/auth/login`.

    Same IP, same Authorization header and tiny caps on both counters: the
    intake trips its own cap, and the shared budget is untouched by it.
    """
    monkeypatch.setenv("RATE_LIMIT_PER_CALLER_MAX", "2")
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_MAX", "2")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_PER_IP_MAX", "3")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_GLOBAL_MAX", "1000")

    statuses = [
        client.post(CLIENT_ERROR_PATH, json=_REPORT).status_code for _ in range(20)
    ]
    assert statuses[:3] == [202, 202, 202]
    assert set(statuses[3:]) == {429}

    assert _post(client, "/auth/login").status_code != 429
    assert _post(client, "/analyze", json={}).status_code != 429


def test_paid_surface_traffic_does_not_consume_the_error_intake_cap(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RATE_LIMIT_PER_CALLER_MAX", "1000")
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_MAX", "1000")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_PER_IP_MAX", "1")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_GLOBAL_MAX", "1")
    for _ in range(5):
        _post(client, "/auth/login")
    assert client.post(CLIENT_ERROR_PATH, json=_REPORT).status_code == 202


def test_rotating_authorization_does_not_bypass_the_error_intake_cap(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The intake keys on client IP: a fresh bearer per request is the same caller."""
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_PER_IP_MAX", "3")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_GLOBAL_MAX", "1000")

    statuses = [
        client.post(
            CLIENT_ERROR_PATH,
            json=_REPORT,
            headers={"Authorization": f"Bearer rotated-{i}"},
        ).status_code
        for i in range(10)
    ]
    assert statuses[:3] == [202, 202, 202]
    assert set(statuses[3:]) == {429}


def test_error_intake_global_cap_trips_across_ips(monkeypatch: pytest.MonkeyPatch) -> None:
    """Distinct IPs each get their own slot, but the intake's global cap still binds."""
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_PER_IP_MAX", "1000")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_GLOBAL_MAX", "2")
    statuses = []
    for i in range(4):
        with TestClient(app, client=(f"203.0.113.{i}", 50000)) as c:
            statuses.append(c.post(CLIENT_ERROR_PATH, json=_REPORT).status_code)
    assert statuses == [202, 202, 429, 429]


# --- behind the Space's proxy (#111 follow-up) -------------------------------
#
# Uvicorn rewrites ``scope["client"]`` from X-Forwarded-For *outside* the whole
# app, so the limiter only sees real client IPs if the deployed start command
# trusts the proxy. These tests wrap the app in uvicorn's own middleware,
# configured from the value the Dockerfile actually ships, so a change to the
# image's trust list is caught here.

_DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile"
_PROXY = ("10.20.30.40", 50000)  # the proxy hop, on the pod network


def _dockerfile_forwarded_allow_ips() -> str:
    match = re.search(r'^ENV FORWARDED_ALLOW_IPS="([^"]*)"', _DOCKERFILE.read_text(), re.M)
    assert match, "Dockerfile must set ENV FORWARDED_ALLOW_IPS"
    return match.group(1)


def _behind_proxy(peer: tuple[str, int]) -> TestClient:
    wrapped = ProxyHeadersMiddleware(app, trusted_hosts=_dockerfile_forwarded_allow_ips())
    return TestClient(wrapped, client=peer)


def test_start_command_passes_the_trust_list_to_uvicorn() -> None:
    cmd = next(l for l in _DOCKERFILE.read_text().splitlines() if l.startswith("CMD"))
    assert "--proxy-headers" in cmd
    assert '--forwarded-allow-ips \\"${FORWARDED_ALLOW_IPS}\\"' in cmd
    assert "'*'" not in cmd and "=*" not in cmd and " * " not in cmd


def test_two_forwarded_clients_get_separate_error_intake_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same proxy peer, different X-Forwarded-For: each caller has its own budget."""
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_PER_IP_MAX", "2")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_GLOBAL_MAX", "1000")
    with _behind_proxy(_PROXY) as c:
        noisy = [
            c.post(
                CLIENT_ERROR_PATH, json=_REPORT, headers={"X-Forwarded-For": "198.51.100.7"}
            ).status_code
            for _ in range(4)
        ]
        quiet = c.post(
            CLIENT_ERROR_PATH, json=_REPORT, headers={"X-Forwarded-For": "203.0.113.9"}
        ).status_code
    assert noisy == [202, 202, 429, 429]
    assert quiet == 202  # not charged for the noisy client


def test_a_spoofed_leftmost_forwarded_entry_does_not_buy_a_fresh_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The proxy appends the address it saw; a caller-written prefix is ignored."""
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_PER_IP_MAX", "2")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_GLOBAL_MAX", "1000")
    with _behind_proxy(_PROXY) as c:
        statuses = [
            c.post(
                CLIENT_ERROR_PATH,
                json=_REPORT,
                headers={"X-Forwarded-For": f"192.0.2.{i}, 198.51.100.7"},
            ).status_code
            for i in range(4)
        ]
    assert statuses == [202, 202, 429, 429]


def test_forwarded_header_from_an_untrusted_peer_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct caller (public address) cannot pick its own identity."""
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_PER_IP_MAX", "2")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_GLOBAL_MAX", "1000")
    with _behind_proxy(("198.51.100.200", 50000)) as c:
        statuses = [
            c.post(
                CLIENT_ERROR_PATH, json=_REPORT, headers={"X-Forwarded-For": f"192.0.2.{i}"}
            ).status_code
            for i in range(4)
        ]
    assert statuses == [202, 202, 429, 429]
