"""Scheduled-job endpoints, called by EventBridge with a shared secret (not a user token)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, model_validator

from ...core.config import Settings
from ...core.db import Database, get_database, get_settings_dep
from ...core.errors import AppError, bad_request, unauthorized
from ...core.security import constant_time_equal, utcnow
from ...jobs import service, webhooks

SECRET_HEADER = "X-Internal-Job-Secret"


async def require_job_secret(
    settings: Annotated[Settings, Depends(get_settings_dep)],
    secret: Annotated[str | None, Header(alias=SECRET_HEADER)] = None,
) -> None:
    if not settings.internal_job_secret:
        raise AppError(503, "jobs_disabled", "INTERNAL_JOB_SECRET is not configured")
    if not secret or not constant_time_equal(secret, settings.internal_job_secret):
        raise unauthorized("Invalid job secret", "invalid_job_secret")


router = APIRouter(
    prefix="/internal/jobs",
    tags=["internal"],
    dependencies=[Depends(require_job_secret)],
    include_in_schema=True,
)

Db = Annotated[Database, Depends(get_database)]


# The scheduled run sends a fixed `{}` (EventBridge cannot compute dates), so the range defaults
# to the last 3 UTC days: every office's just-ended day, plus one missed run of slack.
# shortcut: one request for all orgs must finish inside Lambda's 30 s, split per org_id when it
# does not.
DEFAULT_RECOMPUTE_DAYS = 3


class RecomputeIn(BaseModel):
    start: date | None = None
    end: date | None = None
    org_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def start_and_end_together(self):
        if (self.start is None) != (self.end is None):
            raise ValueError("start and end must be given together or not at all")
        return self


@router.post("/close-stale-sessions")
async def close_stale_sessions(db: Db):
    return await service.close_stale_sessions(db)


@router.post("/retention")
async def retention(db: Db, request: Request):
    return await service.retention(db, request.app.state.settings)


@router.post("/deliver-webhooks")
async def deliver_webhooks(db: Db, request: Request):
    return await webhooks.deliver_webhooks(db, request.app.state.settings, request.app.state.email)


@router.post("/recompute")
async def recompute(db: Db, data: RecomputeIn = RecomputeIn()):
    end = data.end or utcnow().date()
    start = data.start or end - timedelta(days=DEFAULT_RECOMPUTE_DAYS - 1)
    try:
        return await service.recompute(
            db, start=start, end=end, org_id=data.org_id, user_id=data.user_id
        )
    except ValueError as exc:
        raise bad_request("invalid_range", str(exc)) from exc
