"""``POST /internal/client-error`` (issue #62): the intake contract.

A public, anonymous write has exactly three jobs here, and each is asserted:

- **cap the body** — 413 on the declared length *and* on a chunked body with no
  ``Content-Length``;
- **validate the schema** — 422 for malformed JSON, a missing/blank message, an
  over-long field, or an unknown field (the anti-smuggling rule);
- **never echo the request** — every rejection carries a fixed code and a
  generic message, so a secret in a rejected body cannot come back in the
  response (pydantic's own error details quote the input; ours do not).

No database is involved, and no Sentry: the suite runs with ``SENTRY_DSN``
scrubbed, so the real forwarding path logs and returns ``forwarded: false``.
"""

from __future__ import annotations

import json
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.ratelimit import reset_rate_limits
from api.routes import client_errors
from api.routes.client_errors import MAX_CLIENT_ERROR_BYTES

URL = "/internal/client-error"
SECRET = "sk-live-super-secret-value"


@pytest.fixture(autouse=True)
def _reset_rate_limits() -> Iterator[None]:
    reset_rate_limits()
    yield
    reset_rate_limits()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def _valid(**overrides: object) -> dict[str, object]:
    return {
        "message": "TypeError: cannot read properties of undefined",
        "stack": "at PortfolioProvider (portfolio-provider.tsx:120:9)",
        "route": "/portfolio",
        "source": "error",
        **overrides,
    }


def test_valid_report_is_accepted_and_logged_without_sentry(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        response = client.post(URL, json=_valid())
    assert response.status_code == 202
    assert response.json() == {"accepted": True, "forwarded": False}
    assert "client error" in caplog.text


def test_valid_report_is_forwarded_when_sentry_is_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[dict[str, object]] = []
    monkeypatch.setattr(
        client_errors, "report_client_error", lambda payload: received.append(payload) or True
    )
    response = client.post(URL, json=_valid())
    assert response.status_code == 202
    assert response.json() == {"accepted": True, "forwarded": True}
    assert received and received[0]["route"] == "/portfolio"


def test_oversized_body_by_content_length_is_413(client: TestClient) -> None:
    body = json.dumps(_valid(message=f"boot {SECRET} " + "x" * MAX_CLIENT_ERROR_BYTES)).encode()
    response = client.post(URL, content=body, headers={"content-type": "application/json"})
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "report_too_large"
    assert SECRET not in response.text


def test_oversized_chunked_body_is_413(client: TestClient) -> None:
    """No Content-Length: the cap is enforced while streaming, not just declared."""
    chunks = iter([b"x" * (MAX_CLIENT_ERROR_BYTES // 2), b"x" * (MAX_CLIENT_ERROR_BYTES // 2 + 1)])
    response = client.post(URL, content=chunks, headers={"content-type": "application/json"})
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "report_too_large"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"{}",
        b'{"message": ""}',
        b'{"message": "ok", "source": "unknown-source"}',
        json.dumps({"message": "x" * 2001}).encode(),
        json.dumps({"message": "ok", "stack": "x" * 8001}).encode(),
    ],
)
def test_invalid_reports_are_422(client: TestClient, body: bytes) -> None:
    response = client.post(URL, content=body, headers={"content-type": "application/json"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_report"


def test_unknown_fields_are_rejected_and_never_echoed(client: TestClient) -> None:
    """A holdings blob cannot be smuggled in, and a token cannot bounce back."""
    body = {"message": "boom", "holdings": [{"symbol": "RELIANCE"}], "token": SECRET}
    response = client.post(URL, json=body)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_report"
    assert "RELIANCE" not in response.text
    assert SECRET not in response.text


def test_a_secret_in_an_accepted_message_is_scrubbed_before_it_is_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    token = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyXzEyMyJ9.c2lnbmF0dXJlLXZhbHVl"
    with caplog.at_level("WARNING"):
        response = client.post(
            URL,
            json=_valid(
                message=f"failed with Bearer {token}",
                route="/portfolio?token=abc",
            ),
        )
    assert response.status_code == 202
    assert token not in response.text
    assert token not in caplog.text
    assert "token=abc" not in caplog.text


def test_the_intake_is_rate_limited(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The public write is capped by the rate-limit middleware, in its own
    IP-keyed counter (separation from the paid surfaces is in test_ratelimit)."""
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SECONDS", "3600")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_PER_IP_MAX", "2")
    monkeypatch.setenv("CLIENT_ERROR_RATE_LIMIT_GLOBAL_MAX", "1000")

    statuses = [client.post(URL, json=_valid()).status_code for _ in range(5)]
    assert statuses.count(429) >= 1
    assert statuses[0] == 202
