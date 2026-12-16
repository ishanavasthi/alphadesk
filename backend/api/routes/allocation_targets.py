"""`/portfolio/targets` and `/portfolio/drift` -- allocation targets (issue #59).

Two read routes and one write, on the same posture as `/portfolio/fds` and
`/portfolio/exclusions`:

- **identity** is `portfolio_identity` (a verified Clerk token, or `"local"`
  under `ALPHADESK_SINGLE_TENANT=1`; 401 with neither);
- **no database**: reads degrade to an empty answer with a note, the write is
  **503 `no_database`** -- a target the reader typed and lost on restart would
  be a lie told by a success toast;
- **another user's data is a 404, never a 403.** The set is addressed by
  identity alone (there is no id in the path), and every query is scoped on
  `user_id` in its WHERE clause, so nothing of another user's is ever loaded --
  the strongest form of "indistinguishable from not existing".

`PUT /portfolio/targets` replaces the whole set in one transaction. A per-row
PATCH would leave a set that sums to 100 only by accident of which rows happened
to be written; the set is the thing the reader is describing.

`GET /portfolio/drift` compares those targets with the latest captured day and
is read-only: it never captures, never calls the source, and never guesses why a
bucket moved (`services.allocation_targets` documents all three).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.portfolio import _num, portfolio_identity
from db.models import AllocationTarget
from portfolio.models import AssetType
from services import allocation_targets as service
from services.snapshots import optional_session

router = APIRouter(prefix="/portfolio", tags=["portfolio"])

#: Served instead of a 500 when the deployment has no database. The card renders
#: its empty state and this line says why it is empty.
NO_DATABASE_NOTE = "No database is configured, so allocation targets cannot be stored."


def _no_database() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "code": "no_database",
            "message": (
                "This deployment has no database configured, so allocation "
                "targets cannot be saved."
            ),
        },
    )


class TargetBody(BaseModel):
    """One bucket's target. `extra="forbid"` so a typo is a 422, not a no-op."""

    model_config = ConfigDict(extra="forbid")

    bucket_key: str = Field(min_length=1, max_length=32)
    #: Share of the portfolio in percent. 0 is legal ("I want none of this").
    target_pct: Decimal = Field(ge=0, le=100)
    #: Percentage points of tolerated drift. Omitted (or null) = the default.
    band_pct: Optional[Decimal] = Field(default=None, ge=0, le=100)

    @field_validator("bucket_key")
    @classmethod
    def _known_bucket(cls, value: str) -> str:
        # Same rule as an exclusion's asset_type: the source's own vocabulary,
        # never a taxonomy of ours. An out-of-enum string lands on UNKNOWN,
        # exactly as it does everywhere else (M1 §2).
        if not value.strip():
            raise ValueError("bucket_key cannot be blank")
        return AssetType.coerce(value).value


class TargetsPut(BaseModel):
    """The whole set, summing to exactly 100%. An empty list clears it -- that
    is a write, not an error."""

    model_config = ConfigDict(extra="forbid")

    targets: list[TargetBody] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def _one_target_per_bucket(self) -> "TargetsPut":
        keys = [target.bucket_key for target in self.targets]
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        if duplicates:
            raise ValueError(
                f"duplicate bucket target(s): {', '.join(duplicates)} -- "
                "send each bucket once"
            )
        # A set describes the whole portfolio, so it must add up to all of it.
        # An empty set is the "clear my targets" write and is exempt.
        if self.targets:
            total = sum((target.target_pct for target in self.targets), Decimal(0))
            if total != Decimal(100):
                raise ValueError(
                    f"targets add up to {total.normalize():f}%, not 100% -- "
                    "adjust them so the whole portfolio is covered"
                )
        return self


# --------------------------------------------------------------------------- #
# Serialization
# --------------------------------------------------------------------------- #
def _target_json(row: AllocationTarget) -> dict[str, Any]:
    return {
        "bucket_key": row.bucket_key,
        "target_pct": _num(row.target_pct),
        "band_pct": _num(row.band_pct),
        "effective_band_pct": _num(
            row.band_pct if row.band_pct is not None else service.DEFAULT_BAND_PCT
        ),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _drift_json(bucket: service.DriftBucket) -> dict[str, Any]:
    return {
        "bucket_key": bucket.bucket_key,
        "target_pct": _num(bucket.target_pct),
        "band_pct": _num(bucket.band_pct),
        "current_pct": _num(bucket.current_pct),
        "current_value": _num(bucket.current_value),
        "drift_pct": _num(bucket.drift_pct),
        "status": bucket.status,
        "partial_reason": bucket.partial_reason,
        # Always "unattributed" until B1's flow series exists. A fixed string,
        # never a guess from which bucket moved.
        "cause": bucket.cause,
    }


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@router.get("/targets")
async def list_targets(
    user_id: str = Depends(portfolio_identity),
    session: Optional[AsyncSession] = Depends(optional_session),
) -> dict[str, Any]:
    """The caller's target set, bucket by bucket."""
    if session is None:
        return {"targets": [], "note": NO_DATABASE_NOTE}
    rows = await service.list_targets(session, user_id)
    return {"targets": [_target_json(row) for row in rows], "note": None}


@router.put("/targets")
async def put_targets(
    body: TargetsPut,
    user_id: str = Depends(portfolio_identity),
    session: Optional[AsyncSession] = Depends(optional_session),
) -> dict[str, Any]:
    """Replace the caller's target set atomically. 503 when there is no database."""
    if session is None:
        raise _no_database()
    rows = await service.replace_targets(
        session,
        user_id,
        [
            service.TargetEntry(
                bucket_key=target.bucket_key,
                target_pct=target.target_pct,
                band_pct=target.band_pct,
            )
            for target in body.targets
        ],
    )
    return {"targets": [_target_json(row) for row in rows], "note": None}


@router.get("/drift")
async def get_drift(
    user_id: str = Depends(portfolio_identity),
    session: Optional[AsyncSession] = Depends(optional_session),
) -> dict[str, Any]:
    """Current vs target share per bucket, against the latest captured day.

    Read-only: no source call, no capture. A bucket the day could not read is
    `unknown` with its recorded reason and is never an alert.
    """
    if session is None:
        return {
            "as_of": None,
            "buckets": [],
            "partial": [],
            "note": NO_DATABASE_NOTE,
            "attribution_note": service.ATTRIBUTION_NOTE,
        }
    report = await service.drift_report(session, user_id)
    return {
        "as_of": report.as_of.isoformat() if report.as_of else None,
        "buckets": [_drift_json(bucket) for bucket in report.buckets],
        "partial": list(report.partial),
        "note": report.note,
        "attribution_note": service.ATTRIBUTION_NOTE,
    }


__all__ = ["NO_DATABASE_NOTE", "TargetBody", "TargetsPut", "router"]
