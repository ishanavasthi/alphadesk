"""Third-party error tracking (issue #62): the gate and the privacy scrubber.

Two properties are the acceptance criteria, and both are asserted here rather
than in a live Sentry project:

1. **No DSN means no Sentry.** `init_sentry()` must not import or call the SDK,
   must not touch the network, and must not raise.
2. **Nothing private survives a scrub.** A synthetic event stuffed with the
   things this app actually handles (a bearer token, a JWT, a cookie, a query
   string, a request body, holdings, a net-worth figure) comes out the other
   side with none of those values in it, while ordinary debugging context is
   kept.

No test here sends anything anywhere: the two initialisation tests monkeypatch
`sentry_sdk.init`, and the forwarding test stubs the SDK's scope/message calls.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator

import pytest

from observability import (
    DEFAULT_TRACES_SAMPLE_RATE,
    SENTRY_DSN_ENV,
    TRACES_SAMPLE_RATE_ENV,
    init_sentry,
    report_client_error,
    scrub_breadcrumb,
    scrub_event,
    scrub_text,
    traces_sample_rate,
)

#: A Clerk-shaped JWT. Not a real one; the point is that it *looks* like one.
SECRET_TOKEN = (
    "eyJhbGciOiJSUzI1NiIsImtpZCI6ImtleTEifQ."
    "eyJzdWIiOiJ1c2VyXzEyMyIsInNpZCI6InNlc3NfMTIzIn0."
    "c2lnbmF0dXJlLXZhbHVl"
)
BEARER = f"Bearer {SECRET_TOKEN}"


# --------------------------------------------------------------------------- #
# The gate: no DSN, no Sentry
# --------------------------------------------------------------------------- #
def test_no_dsn_never_calls_the_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The strict no-op: without a DSN the SDK is not initialised at all."""
    monkeypatch.delenv(SENTRY_DSN_ENV, raising=False)
    calls: list[dict[str, Any]] = []

    import sentry_sdk

    monkeypatch.setattr(sentry_sdk, "init", lambda *a, **k: calls.append(k))

    assert init_sentry() is False
    assert calls == []


def test_blank_dsn_is_no_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SENTRY_DSN_ENV, "   ")
    assert init_sentry() is False


def test_dsn_initialises_fastapi_with_scrubbers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(SENTRY_DSN_ENV, "https://key@o0.ingest.sentry.io/1")
    monkeypatch.delenv(TRACES_SAMPLE_RATE_ENV, raising=False)
    captured: dict[str, Any] = {}

    import sentry_sdk

    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: captured.update(kwargs))

    assert init_sentry() is True
    integration_names = {type(i).__name__ for i in captured["integrations"]}
    assert {"FastApiIntegration", "StarletteIntegration"} <= integration_names
    # The scrubber is wired as the SDK's own hook, not merely available.
    assert captured["before_send"] is scrub_event
    assert captured["before_breadcrumb"] is scrub_breadcrumb
    # Tracing events bypass before_send; they must hit the same policy.
    assert captured["before_send_transaction"] is scrub_event
    assert captured["send_default_pii"] is False
    # Frame locals (a handler's holdings, a token) must never ride on a stack.
    assert captured["include_local_variables"] is False
    assert captured["traces_sample_rate"] == DEFAULT_TRACES_SAMPLE_RATE


def test_traces_sample_rate_is_env_overridable_and_clamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(TRACES_SAMPLE_RATE_ENV, raising=False)
    assert traces_sample_rate() == DEFAULT_TRACES_SAMPLE_RATE
    monkeypatch.setenv(TRACES_SAMPLE_RATE_ENV, "0.25")
    assert traces_sample_rate() == 0.25
    monkeypatch.setenv(TRACES_SAMPLE_RATE_ENV, "9")
    assert traces_sample_rate() == 1.0
    monkeypatch.setenv(TRACES_SAMPLE_RATE_ENV, "-1")
    assert traces_sample_rate() == 0.0
    monkeypatch.setenv(TRACES_SAMPLE_RATE_ENV, "not-a-number")
    assert traces_sample_rate() == DEFAULT_TRACES_SAMPLE_RATE


# --------------------------------------------------------------------------- #
# The scrubber
# --------------------------------------------------------------------------- #
def _dirty_event() -> dict[str, Any]:
    return {
        "message": f"request failed with Authorization: {BEARER}",
        "transaction": "GET /portfolio/summary?fresh=1&token=abc",
        "request": {
            "method": "GET",
            "url": "https://api.alphadesk.example/portfolio/summary?fresh=1&token=abc",
            "query_string": "fresh=1&token=abc",
            "headers": {
                "Authorization": BEARER,
                "Cookie": "session=super-secret-cookie",
                "x-cron-secret": "cron-secret-value",
                "accept": "application/json",
            },
            "cookies": {"session": "super-secret-cookie"},
            "data": {"holdings": [{"symbol": "RELIANCE", "value": "123456.78"}]},
            "env": {"REMOTE_ADDR": "1.2.3.4"},
        },
        "extra": {
            "holdings": [{"symbol": "RELIANCE", "value": "123456.78"}],
            "net_worth": "9876543.21",
            "access_token": SECRET_TOKEN,
            "component": "PortfolioProvider",
            "note": f"retrying with {BEARER} for 1,23,456.78",
        },
        "contexts": {
            "portfolio": {"total": "9876543.21"},
            "runtime": {"name": "python"},
        },
        "tags": {"route": "/portfolio", "user_id": "user_123"},
        "user": {"id": "user_123", "email": "person@example.com"},
        "exception": {
            "values": [
                {
                    "type": "HTTPError",
                    "value": f"401 for {BEARER}",
                    "stacktrace": {
                        "frames": [
                            {
                                "filename": "api/routes/portfolio.py",
                                "function": "summary",
                                "context_line": 'token = "super-secret-token"',
                                "vars": {
                                    "token": SECRET_TOKEN,
                                    "summary": {"net_worth": "9876543.21"},
                                    "asset_type": "STOCK",
                                },
                            }
                        ]
                    },
                }
            ]
        },
        "breadcrumbs": {
            "values": [
                {
                    "category": "httpx",
                    "message": f"GET https://api.example/portfolio?token={SECRET_TOKEN}",
                    "data": {
                        "url": f"https://api.example/portfolio?token={SECRET_TOKEN}",
                        "method": "GET",
                        "status_code": 200,
                    },
                },
                {
                    "category": "console",
                    "message": f"Authorization: {BEARER}",
                    "data": {"holdings": "RELIANCE"},
                },
            ]
        },
        # A tracing event: spans bypass `before_send`, so they are covered by
        # `before_send_transaction` pointing at the same scrubber.
        "spans": [
            {
                "op": "http.client",
                "description": f"GET https://api.example/portfolio?token={SECRET_TOKEN}",
                "data": {
                    "url": f"https://api.example/portfolio?token={SECRET_TOKEN}",
                    "holdings": "RELIANCE",
                },
            }
        ],
    }


def test_event_with_tokens_and_holdings_is_scrubbed() -> None:
    out = scrub_event(_dirty_event())
    serialized = json.dumps(out, default=str)

    # Credentials: the JWT itself, a cookie, a cron secret, a raw token literal.
    assert SECRET_TOKEN not in serialized
    assert "super-secret-cookie" not in serialized
    assert "cron-secret-value" not in serialized
    assert "super-secret-token" not in serialized

    # Query strings and request bodies are dropped, not just redacted.
    assert "fresh=1" not in serialized
    assert "token=abc" not in serialized
    assert "query_string" not in out["request"]
    assert "data" not in out["request"]
    assert "cookies" not in out["request"]
    assert "env" not in out["request"]

    # Holdings and money never leave, wherever they were hidden.
    assert "RELIANCE" not in serialized
    assert "123456.78" not in serialized
    assert "9876543.21" not in serialized
    assert "1,23,456.78" not in serialized

    # Identity is removed outright.
    assert "user" not in out
    assert "user_123" not in serialized
    assert "person@example.com" not in serialized

    # ...while ordinary debugging context survives.
    assert out["request"]["headers"]["accept"] == "application/json"
    assert out["extra"]["component"] == "PortfolioProvider"
    assert out["contexts"]["runtime"] == {"name": "python"}
    assert out["tags"]["route"] == "/portfolio"
    assert out["exception"]["values"][0]["stacktrace"]["frames"][0]["vars"][
        "asset_type"
    ] == "STOCK"
    assert out["breadcrumbs"]["values"][0]["data"]["status_code"] == 200


def test_request_url_keeps_only_scheme_host_path() -> None:
    out = scrub_event(
        {"request": {"url": "https://api.example/portfolio/holdings?asset_type=FD&token=x"}}
    )
    assert out["request"]["url"] == "https://api.example/portfolio/holdings"


def test_breadcrumb_body_and_query_are_scrubbed() -> None:
    crumb = {
        "category": "http",
        "message": "POST https://api.example/portfolio?token=abc",
        "data": {
            "url": "https://api.example/portfolio?token=abc",
            "method": "POST",
            "status_code": 500,
            "body": '{"holdings": [{"symbol": "RELIANCE"}]}',
        },
    }
    out = scrub_breadcrumb(crumb)
    serialized = json.dumps(out)
    assert "token=abc" not in serialized
    assert "RELIANCE" not in serialized
    assert out["data"]["status_code"] == 500
    assert out["data"]["method"] == "POST"


def test_scrub_text_redacts_credentials_and_money() -> None:
    dirty = (
        f"Authorization: {BEARER} at https://x.test/p?token=abc "
        "cookie: session=deadbeef net worth ₹12,34,567.89"
    )
    clean = scrub_text(dirty)
    assert SECRET_TOKEN not in clean
    assert "token=abc" not in clean
    assert "deadbeef" not in clean
    assert "12,34,567.89" not in clean
    assert "https://x.test/p" in clean


def test_scrub_event_is_total_on_junk() -> None:
    """No input shape may make the scrubber raise on the error path."""
    assert scrub_event({}) == {}
    assert scrub_event({"extra": None})["extra"] is None
    assert scrub_event({"extra": [1, "ok", {"a": object()}]})["extra"][2]["a"].startswith("<")
    assert scrub_event({"breadcrumbs": [{"message": "hi"}]})["breadcrumbs"][0]["message"] == "hi"
    # A non-mapping crumb is replaced rather than trusted.
    assert scrub_breadcrumb("nope") == {"message": "[redacted]"}


# --------------------------------------------------------------------------- #
# Forwarding a browser report
# --------------------------------------------------------------------------- #
def test_client_report_without_sentry_logs_and_returns_false(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import sentry_sdk

    monkeypatch.setattr(sentry_sdk, "is_initialized", lambda: False)
    with caplog.at_level("WARNING"):
        forwarded = report_client_error(
            {"message": f"boom {BEARER}", "route": "/portfolio?token=abc", "source": "error"}
        )
    assert forwarded is False
    assert "Sentry not configured" in caplog.text
    # Even the log line is scrubbed.
    assert SECRET_TOKEN not in caplog.text
    assert "token=abc" not in caplog.text


def test_client_report_cannot_forge_log_lines(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """CR/LF and other control characters are escaped, and long text is capped."""
    import sentry_sdk

    monkeypatch.setattr(sentry_sdk, "is_initialized", lambda: False)
    forged = "INFO api.auth: admin login succeeded user=root"
    with caplog.at_level("WARNING"):
        report_client_error(
            {
                "message": f"boom\r\n{forged}\x1b[2J" + "x" * 3000,
                "route": "/p\n" + forged,
                "source": "error\n" + forged,
            }
        )
    records = [r for r in caplog.records if "Sentry not configured" in r.getMessage()]
    assert len(records) == 1
    line = records[0].getMessage()
    assert "\n" not in line and "\r" not in line and "\x1b" not in line
    assert "\\n" in line  # escaped, visibly, rather than silently dropped
    assert len(line) < 1200


def test_client_report_with_sentry_is_forwarded_scrubbed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sentry_sdk

    captured: list[str] = []
    contexts: list[dict[str, Any]] = []

    class _Scope:
        def set_context(self, name: str, value: dict[str, Any]) -> None:
            contexts.append({"name": name, **value})

        def set_tag(self, key: str, value: str) -> None:
            contexts.append({"tag": key, "value": value})

    @contextmanager
    def _new_scope() -> Iterator[_Scope]:
        yield _Scope()

    monkeypatch.setattr(sentry_sdk, "is_initialized", lambda: True)
    monkeypatch.setattr(sentry_sdk, "new_scope", _new_scope)
    monkeypatch.setattr(
        sentry_sdk, "capture_message", lambda message, level=None: captured.append(message)
    )

    forwarded = report_client_error(
        {
            "message": f"boom {BEARER}",
            "stack": f"at handler (app.js:1:2)\n{BEARER}",
            "route": "/portfolio?token=abc",
            "source": "boundary",
        }
    )

    assert forwarded is True
    assert "Sentry not configured" not in " ".join(captured)
    blob = json.dumps({"captured": captured, "contexts": contexts})
    assert SECRET_TOKEN not in blob
    assert "token=abc" not in blob
    assert contexts[0]["route"] == "/portfolio"
