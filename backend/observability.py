"""Third-party error tracking (issue #62) — Sentry, gated and scrubbed.

**Privacy is the point of this module, not an add-on.** AlphaDesk's requests
carry somebody's net worth, their broker tokens and their holdings, and Sentry
captures request context by default. So nothing leaves this process without
passing :func:`scrub_event` / :func:`scrub_breadcrumb` first, and those two
functions are written as a deny-by-default policy rather than a list of known
bad fields:

- **Request context** keeps only the method, the URL with its query string
  removed, and non-credential headers. Query strings, request bodies, cookies
  and the WSGI/ASGI environment are dropped entirely, never inspected.
- **Headers** that carry credentials (``Authorization``, ``Cookie``,
  ``x-cron-secret``, Clerk/session headers, anything named like a token or a
  key) are replaced with ``[redacted]``.
- **Structured payloads** (``extra``, ``contexts``, ``tags``, breadcrumb data,
  exception frame locals) are walked and any key that names a token, a secret,
  a holding, a portfolio figure or an account identifier has its value
  replaced. This is why a new field added later is redacted by *name* even
  though nobody remembered to add it here.
- **Free text** (exception messages, log entries, breadcrumb messages) is
  pattern-scrubbed: bearer/basic credentials, JWTs, token-like strings,
  ``?token=`` style query pairs, cookie headers, currency amounts and
  comma-grouped numbers all become ``[redacted]``.

**No DSN, no Sentry.** :func:`init_sentry` returns immediately when
``SENTRY_DSN`` is unset: it does not import the SDK, does not touch the network
and cannot raise. A deployment without error tracking behaves exactly as it did
before this module existed. ``SENTRY_TRACES_SAMPLE_RATE`` (default
:data:`DEFAULT_TRACES_SAMPLE_RATE`) tunes performance tracing independently.

The FastAPI/Starlette integration is enabled so unhandled backend exceptions are
reported with their route context (scrubbed). ``send_default_pii=False`` is a
second belt on top of the scrubber, never a substitute for it.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit, urlunsplit

log = logging.getLogger(__name__)

SENTRY_DSN_ENV = "SENTRY_DSN"
TRACES_SAMPLE_RATE_ENV = "SENTRY_TRACES_SAMPLE_RATE"
ENVIRONMENT_ENV = "SENTRY_ENVIRONMENT"

#: Modest on purpose: this is a personal-scale app, and tracing every request
#: would both cost money and put far more request context through the scrubber
#: than is needed to find a slow route.
DEFAULT_TRACES_SAMPLE_RATE = 0.05

#: What a redacted value is replaced with. One spelling everywhere so a reader
#: of a Sentry event can tell "we removed this" from "it was empty".
REDACTED = "[redacted]"

#: Key *fragments* (lower-cased, `-` normalised to `_`) that mark a value as
#: private. Matched as substrings so `access_token`, `token_enc`,
#: `broker_link_token` and `Authorization` all hit without an exhaustive list.
_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "authorization",
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "credential",
    "dsn",
    "session",
    "holding",
    "net_worth",
    "networth",
    "portfolio",
    "invested",
    "current_value",
    "avg_cost",
    "pnl",
    "isin",
    "broker",
    "account_number",
    "user_id",
    "userid",
    "email",
    "phone",
)

#: Exact key names that carry a person's money or identity but do not contain
#: one of the fragments above (`{"value": 123456.78}`).
_SENSITIVE_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "value",
        "units",
        "quantity",
        "price",
        "amount",
        "balance",
        "symbol",
        "cookies",
        "body",
        "data",
    }
)

#: Credential-carrying header names, same substring rule as the keys above.
_SENSITIVE_HEADER_FRAGMENTS: tuple[str, ...] = (
    "authorization",
    "cookie",
    "token",
    "secret",
    "api-key",
    "apikey",
    "session",
    "clerk",
    "cron",
)

# --------------------------------------------------------------------------- #
# Free-text scrubbers
# --------------------------------------------------------------------------- #
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{4,}")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_QUERY_PAIR = re.compile(
    r"(?i)([?&](?:access_token|refresh_token|id_token|token|code|state|secret|"
    r"key|api_key|apikey|authorization|password|session|cookie)=)[^&\s#\"']+"
)
_URL_QUERY = re.compile(r"(https?://[^\s?#\"']+)\?[^\s#\"']*")
_CREDENTIAL_HEADER = re.compile(
    r"(?i)\b(authorization|x-api-key|x-cron-secret)\s*[:=]\s*"
    r"(?:bearer\s+|basic\s+)?[^\s,;\"']+"
)
_COOKIE_HEADER = re.compile(r"(?i)\b((?:set-)?cookie)\s*[:=]\s*[^\n\"']+")
_KV_SECRET = re.compile(
    r"(?i)\b(token|secret|password|api[_-]?key|session)\s*[:=]\s*[\"']?[^\s\"',;)]+"
)
_PATH_QUERY = re.compile(r"(/[\w\-./{}%:]+)\?[^\s#\"']*")
_CURRENCY = re.compile(r"₹\s?-?[\d,]+(?:\.\d+)?")
_GROUPED_NUMBER = re.compile(r"\b\d{1,3}(?:,\d{2,3}){2,}(?:\.\d+)?\b")
_LONG_OPAQUE = re.compile(r"\b[A-Za-z0-9_-]{40,}\b")


def _redact_bearer(match: re.Match[str]) -> str:
    return f"{match.group(1)} {REDACTED}"


def _redact_prefixed(match: re.Match[str]) -> str:
    return f"{match.group(1)}{REDACTED}"


def _redact_url(match: re.Match[str]) -> str:
    return f"{match.group(1)}?{REDACTED}"


def _redact_header(match: re.Match[str]) -> str:
    return f"{match.group(1)}: {REDACTED}"


def scrub_text(value: str) -> str:
    """Strip credentials and money-looking values out of one free-text string.

    Order matters: a cookie header can contain a URL with a query string, so
    the header pattern runs before the URL one, and the bearer pattern runs
    before the generic long-opaque-token one (which would otherwise eat the
    whole ``Bearer <jwt>`` phrase and lose the word "Bearer").
    """
    if not value:
        return value
    out = _CREDENTIAL_HEADER.sub(_redact_header, value)
    out = _KV_SECRET.sub(_redact_prefixed, out)
    out = _COOKIE_HEADER.sub(_redact_header, out)
    out = _BEARER.sub(_redact_bearer, out)
    out = _JWT.sub(REDACTED, out)
    out = _PATH_QUERY.sub(_redact_url, out)
    out = _QUERY_PAIR.sub(_redact_prefixed, out)
    out = _URL_QUERY.sub(_redact_url, out)
    out = _CURRENCY.sub(f"₹{REDACTED}", out)
    out = _GROUPED_NUMBER.sub(REDACTED, out)
    out = _LONG_OPAQUE.sub(REDACTED, out)
    return out


# --------------------------------------------------------------------------- #
# Structural scrubbers
# --------------------------------------------------------------------------- #
def _is_sensitive_key(key: str) -> bool:
    normalised = key.strip().lower().replace("-", "_")
    if normalised in _SENSITIVE_EXACT_KEYS:
        return True
    return any(fragment in normalised for fragment in _SENSITIVE_KEY_FRAGMENTS)


def _is_sensitive_header(name: str) -> bool:
    lowered = name.lower()
    return any(fragment in lowered for fragment in _SENSITIVE_HEADER_FRAGMENTS)


def _scrub_mapping(value: Any, depth: int = 0) -> Any:
    """Walk a JSON-ish structure, redacting sensitive keys and scrubbing text.

    Depth- and length-capped because Sentry events are attacker-influenced in
    shape (a raised exception can carry anything) and this runs on the error
    path, where a second failure would be worst.
    """
    if depth > 8:
        return REDACTED
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in list(value.items())[:100]:
            name = str(key)
            out[name] = (
                REDACTED if _is_sensitive_key(name) else _scrub_mapping(item, depth + 1)
            )
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub_mapping(item, depth + 1) for item in list(value)[:50]]
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    # Anything else is not JSON-serialisable anyway; name it rather than risk
    # repr() printing an object's private fields.
    return f"<{type(value).__name__}>"


def _strip_query(url: str) -> str:
    """Drop the query string and fragment from a URL, keeping scheme/host/path."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return scrub_text(url)
    if not parts.query and not parts.fragment:
        return scrub_text(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _scrub_request(request: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only the method, a query-free URL and non-credential headers.

    ``query_string``, ``data`` (the body), ``cookies`` and ``env`` are not
    scanned and passed on: they are **dropped**, because a body can hold anything
    and a scrubber that has to be right about every shape of it will eventually
    be wrong.
    """
    out: dict[str, Any] = {}
    method = request.get("method")
    if isinstance(method, str) and method:
        out["method"] = method[:16]
    url = request.get("url")
    if isinstance(url, str) and url:
        out["url"] = _strip_query(url)[:2048]
    headers = request.get("headers")
    if isinstance(headers, Mapping):
        clean_headers: dict[str, str] = {}
        for key, val in list(headers.items())[:60]:
            name = str(key)
            clean_headers[name] = (
                REDACTED if _is_sensitive_header(name) else scrub_text(str(val))[:512]
            )
        if clean_headers:
            out["headers"] = clean_headers
    return out


def _scrub_exception(exception: Mapping[str, Any]) -> dict[str, Any]:
    """Scrub exception messages and stack frames, including frame locals.

    Frame locals (``vars``) are the quiet leak: the SDK captures them by
    default, and a local named ``token`` or ``summary`` is exactly the data this
    issue forbids leaving. They go through the same key-based walk as ``extra``.
    """
    out = dict(exception)
    values = out.get("values")
    if not isinstance(values, list):
        return out
    scrubbed: list[Any] = []
    for item in values[:10]:
        if not isinstance(item, Mapping):
            continue
        entry = dict(item)
        if isinstance(entry.get("value"), str):
            entry["value"] = scrub_text(entry["value"])[:2000]
        stack = entry.get("stacktrace")
        if isinstance(stack, Mapping):
            stack_copy = dict(stack)
            frames = stack_copy.get("frames")
            if isinstance(frames, list):
                new_frames = []
                for frame in frames[:100]:
                    if not isinstance(frame, Mapping):
                        continue
                    frame_copy = dict(frame)
                    for key in ("context_line",):
                        if isinstance(frame_copy.get(key), str):
                            frame_copy[key] = scrub_text(frame_copy[key])[:500]
                    for key in ("pre_context", "post_context"):
                        if isinstance(frame_copy.get(key), list):
                            frame_copy[key] = [
                                scrub_text(str(line))[:500] for line in frame_copy[key][:20]
                            ]
                    if "vars" in frame_copy:
                        frame_copy["vars"] = _scrub_mapping(frame_copy["vars"])
                    new_frames.append(frame_copy)
                stack_copy["frames"] = new_frames
            entry["stacktrace"] = stack_copy
        scrubbed.append(entry)
    out["values"] = scrubbed
    return out


def scrub_breadcrumb(crumb: Mapping[str, Any], hint: Any = None) -> dict[str, Any]:
    """Scrub one breadcrumb: its message as text, its data structurally.

    Also drops the ``http`` crumbs' response bodies by construction: the
    httpx/requests integrations put only method/url/status in ``data``, but any
    key named like a body is redacted by :func:`_scrub_mapping` anyway.
    """
    if not isinstance(crumb, Mapping):
        return {"message": REDACTED}
    out = dict(crumb)
    if isinstance(out.get("message"), str):
        out["message"] = scrub_text(out["message"])[:1000]
    if "data" in out:
        out["data"] = _scrub_mapping(out["data"])
    return out


def scrub_event(event: Mapping[str, Any], hint: Any = None) -> dict[str, Any]:
    """``before_send``: the last gate before an event leaves the process."""
    if not isinstance(event, Mapping):
        return {"message": REDACTED}
    clean = dict(event)

    request = clean.get("request")
    if isinstance(request, Mapping):
        clean["request"] = _scrub_request(request)
    # Identity: the event is about a crash, not a person. Nothing user-shaped
    # is needed to fix it, so it is removed rather than redacted field by field.
    clean.pop("user", None)

    for key in ("extra", "contexts", "tags"):
        if key in clean:
            clean[key] = _scrub_mapping(clean[key])

    if isinstance(clean.get("message"), str):
        clean["message"] = scrub_text(clean["message"])[:2000]
    if isinstance(clean.get("logentry"), Mapping):
        clean["logentry"] = _scrub_mapping(clean["logentry"])
    if isinstance(clean.get("transaction"), str):
        clean["transaction"] = scrub_text(clean["transaction"])[:500]

    exception = clean.get("exception")
    if isinstance(exception, Mapping):
        clean["exception"] = _scrub_exception(exception)

    crumbs = clean.get("breadcrumbs")
    if isinstance(crumbs, Mapping) and isinstance(crumbs.get("values"), list):
        clean["breadcrumbs"] = {
            "values": [scrub_breadcrumb(c) for c in crumbs["values"][:100]]
        }
    elif isinstance(crumbs, list):
        clean["breadcrumbs"] = [scrub_breadcrumb(c) for c in crumbs[:100]]

    # Transaction events (tracing) carry spans, which the SDK does not route
    # through `before_send`; `before_send_transaction` points here too, so the
    # same policy covers them.
    spans = clean.get("spans")
    if isinstance(spans, list):
        clean["spans"] = [_scrub_mapping(span) for span in spans[:200]]

    return clean


# --------------------------------------------------------------------------- #
# Initialisation
# --------------------------------------------------------------------------- #
def traces_sample_rate() -> float:
    """Tracing rate from the environment, clamped to [0, 1], modest by default."""
    raw = (os.environ.get(TRACES_SAMPLE_RATE_ENV) or "").strip()
    if not raw:
        return DEFAULT_TRACES_SAMPLE_RATE
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TRACES_SAMPLE_RATE
    return min(max(value, 0.0), 1.0)


def dsn_configured() -> bool:
    """Whether this deployment has a Sentry DSN at all."""
    return bool((os.environ.get(SENTRY_DSN_ENV) or "").strip())


def init_sentry() -> bool:
    """Initialise Sentry if ``SENTRY_DSN`` is set; otherwise do nothing.

    Returns True when the SDK was initialised. **Strictly no-op without a DSN**:
    the SDK is not even imported, so an install without ``SENTRY_DSN`` behaves
    exactly as if this module did not exist. A failure to initialise is logged,
    never raised: error tracking being down is not a reason for the API to be.
    """
    dsn = (os.environ.get(SENTRY_DSN_ENV) or "").strip()
    if not dsn:
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        kwargs: dict[str, Any] = {
            "dsn": dsn,
            "integrations": [StarletteIntegration(), FastApiIntegration()],
            "traces_sample_rate": traces_sample_rate(),
            # Belt, not substitute: the scrubber in this module is the policy.
            "send_default_pii": False,
            # Stack frames would otherwise carry every local's value — a
            # handler's `holdings`, a token, a request body. Never send them.
            "include_local_variables": False,
            "before_send": scrub_event,
            "before_breadcrumb": scrub_breadcrumb,
            # `before_send` does not see transaction (tracing) events; the same
            # scrubber covers them, spans included.
            "before_send_transaction": scrub_event,
        }
        environment = (os.environ.get(ENVIRONMENT_ENV) or "").strip()
        if environment:
            kwargs["environment"] = environment
        sentry_sdk.init(**kwargs)
    except Exception:  # noqa: BLE001 - error tracking must never break the app
        log.warning("Sentry could not be initialised; continuing without it", exc_info=True)
        return False
    log.info("Sentry error tracking initialised")
    return True


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _log_safe(value: str, limit: int) -> str:
    """Make a caller-supplied string safe for a single log line.

    Every control character (CR, LF, ESC, NUL, the Unicode line/paragraph
    separators...) is replaced by its escaped form, so injected text cannot
    start a new, forged log record or emit terminal escapes, and the result is
    capped at ``limit`` characters.
    """
    escaped = _CONTROL_CHARS.sub(
        lambda m: m.group().encode("unicode_escape").decode("ascii"), value
    )
    if len(escaped) > limit:
        escaped = escaped[:limit] + "...[truncated]"
    return escaped


def report_client_error(payload: Mapping[str, Any]) -> bool:
    """Forward one sanitized browser error report to Sentry, or log it.

    Called by ``POST /internal/client-error``. The client already sanitizes,
    but the client is not trusted: every field is scrubbed again here, then
    truncated. Returns True when it reached Sentry and False when there is no
    Sentry configured (the report is logged instead).
    """
    clean = {
        "message": scrub_text(str(payload.get("message") or ""))[:2000],
        "stack": scrub_text(str(payload.get("stack") or ""))[:8000],
        "route": _strip_query(str(payload.get("route") or ""))[:500],
        "source": str(payload.get("source") or "unknown")[:40],
    }
    try:
        import sentry_sdk
    except Exception:  # noqa: BLE001 - optional dependency at runtime
        sentry_sdk = None  # type: ignore[assignment]

    if sentry_sdk is None or not sentry_sdk.is_initialized():
        # No DSN in this deployment: the report is still useful in the server
        # log, and the fields are already scrubbed.
        # The fields are caller-controlled: `_log_safe` escapes CR/LF and other
        # control characters so a report cannot forge extra log lines.
        log.warning(
            "client error (Sentry not configured): source=%s route=%s message=%s",
            _log_safe(clean["source"], 40),
            _log_safe(clean["route"], 200),
            _log_safe(clean["message"], 500),
        )
        return False

    try:
        with sentry_sdk.new_scope() as scope:
            scope.set_context("browser", clean)
            scope.set_tag("source", clean["source"])
            sentry_sdk.capture_message(clean["message"] or "Client error", level="error")
    except Exception:  # noqa: BLE001 - reporting must never break the request
        log.warning("could not forward client error to Sentry", exc_info=True)
        return False
    return True


__all__ = [
    "DEFAULT_TRACES_SAMPLE_RATE",
    "REDACTED",
    "SENTRY_DSN_ENV",
    "TRACES_SAMPLE_RATE_ENV",
    "dsn_configured",
    "init_sentry",
    "report_client_error",
    "scrub_breadcrumb",
    "scrub_event",
    "scrub_text",
    "traces_sample_rate",
]
