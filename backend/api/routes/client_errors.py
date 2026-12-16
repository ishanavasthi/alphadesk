"""``POST /internal/client-error`` — the browser's error report intake (#62).

The frontend has no error-tracking SDK (no npm dependency is added for this):
``frontend/lib/errorReporter.ts`` runs an error boundary plus
``window`` ``error`` / ``unhandledrejection`` listeners and POSTs a small,
already-sanitized JSON report here. This route is the one place that report
enters the backend, and it is the boundary that decides whether it is safe to
forward.

**Not behind ``CRON_SECRET``.** That gate exists because a scheduled runner must
not hold a key that can read holdings; this route reads nothing and acts on
nothing, it accepts a crash description from an anonymous browser. Guarding it
with a secret would mean shipping the secret to every browser. What it gets
instead is the three cheap defences that actually apply to a public write:

- **rate-limited** by ``api.ratelimit`` in its own IP-keyed counter (separate
  from ``/analyze`` and ``/auth/login``, so a flood here cannot lock users out
  there), so a loop cannot flood the log or the Sentry quota;
- **body-size-capped** at :data:`MAX_CLIENT_ERROR_BYTES`, enforced on the
  declared ``Content-Length`` *and* while streaming the body, so a chunked
  request cannot sneak past it;
- **schema-validated** with ``extra="forbid"``, so a caller cannot smuggle a
  holdings blob in a field the schema does not name.

**The response never echoes the request.** Validation details can quote the
offending input (pydantic's ``input_value=...``), so the error bodies here are
fixed strings with no field values in them. An oversized or invalid report gets
a status code and a generic code, nothing else.

Forwarding: :func:`observability.report_client_error` re-scrubs every field
server-side (the client is not trusted) and either sends the report to Sentry
or logs it. With no ``SENTRY_DSN`` configured this route still accepts and logs,
so the frontend never has to know whether error tracking is on.
"""

from __future__ import annotations

import logging
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from observability import report_client_error

log = logging.getLogger(__name__)

#: Hard cap on a report body. A real one is well under 2 KB (a message, a
#: stack, a route); 16 KB leaves room for a long stack while keeping the
#: endpoint useless as a general-purpose write.
MAX_CLIENT_ERROR_BYTES = 16 * 1024

#: Where the report came from in the browser. A closed set, because this is the
#: only free-form-ish field that gets a tag in Sentry.
ErrorSource = Literal["boundary", "error", "unhandledrejection"]


class ClientErrorReport(BaseModel):
    """The whole accepted schema. Anything else is a 422, by construction.

    ``extra="forbid"`` is the anti-smuggling rule: a caller cannot attach a
    ``holdings`` or ``token`` field and have it reach the log or Sentry.
    """

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=2000)
    stack: Optional[str] = Field(default=None, max_length=8000)
    route: Optional[str] = Field(default=None, max_length=500)
    source: ErrorSource = "error"


router = APIRouter(prefix="/internal", tags=["internal"])


async def _read_capped_body(request: Request) -> bytes:
    """Read the body, refusing anything over :data:`MAX_CLIENT_ERROR_BYTES`.

    Checks the declared length first (a cheap rejection before buffering), then
    counts while streaming so a chunked body with no ``Content-Length`` is
    capped too. Raises 413 without ever including the body in the response.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_len = int(declared)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail={"code": "bad_content_length", "message": "Malformed Content-Length."},
            )
        if declared_len > MAX_CLIENT_ERROR_BYTES:
            raise HTTPException(
                status_code=413,
                detail={
                    "code": "report_too_large",
                    "message": f"Error reports are capped at {MAX_CLIENT_ERROR_BYTES} bytes.",
                },
            )

    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_CLIENT_ERROR_BYTES:
            raise HTTPException(
                status_code=413,
                detail={
                    "code": "report_too_large",
                    "message": f"Error reports are capped at {MAX_CLIENT_ERROR_BYTES} bytes.",
                },
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _invalid_report() -> HTTPException:
    """A 422 that describes the contract without quoting the request.

    Deliberately hand-written rather than FastAPI's default handler: pydantic's
    error entries can embed the offending input value, and the input is exactly
    what may not be echoed.
    """
    return HTTPException(
        status_code=422,
        detail={
            "code": "invalid_report",
            "message": (
                "Expected JSON with message (1-2000 chars), optional stack "
                "(<=8000) and route (<=500), a source of boundary|error|"
                "unhandledrejection, and no other fields."
            ),
        },
    )


@router.post("/client-error")
async def client_error(request: Request) -> JSONResponse:
    """Accept one browser error report, validate it, and forward-or-log it."""
    body = await _read_capped_body(request)
    try:
        report = ClientErrorReport.model_validate_json(body)
    except ValidationError:
        raise _invalid_report()

    forwarded = report_client_error(report.model_dump())
    return JSONResponse(
        status_code=202, content={"accepted": True, "forwarded": forwarded}
    )


__all__ = ["MAX_CLIENT_ERROR_BYTES", "ClientErrorReport", "router"]
