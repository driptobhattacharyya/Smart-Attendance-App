from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from ...attendance.store import locked_through
from ...auth.deps import Ctx, client_ip
from ...core.config import Settings
from ...core.db import Database, get_database, get_settings_dep
from ...people.schemas import UserOut
from ...rbac.deps import require_any_permission, require_permission
from ...rbac.permissions import (
    ATTENDANCE_VIEW_ORG,
    INTEGRATIONS_READ,
    ORG_MANAGE,
    POLICIES_MANAGE,
    REPORTS_EXPORT,
)
from ...tenancy import service
from ...tenancy.schemas import AttendanceLockIn, OrgOut, OrgUpdate, SignupIn, SignupOut
from ...tenancy.signup import signup_org

router = APIRouter(tags=["tenancy"])


@router.post("/orgs/signup", response_model=SignupOut, status_code=201)
async def signup(
    data: SignupIn,
    request: Request,
    db: Annotated[Database, Depends(get_database)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
):
    org, owner, tokens = await signup_org(
        db,
        settings,
        request.app.state.hasher,
        data,
        ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    return SignupOut(
        **tokens.model_dump(),
        org=OrgOut.model_validate(org),
        user=UserOut.model_validate(owner),
    )


@router.get("/org", response_model=OrgOut)
async def get_org(
    ctx: Annotated[
        Ctx, Depends(require_any_permission(ORG_MANAGE, INTEGRATIONS_READ, api_key=True))
    ],
):
    return await service.get_org(ctx.db)


@router.patch("/org", response_model=OrgOut)
async def patch_org(data: OrgUpdate, ctx: Annotated[Ctx, Depends(require_permission(ORG_MANAGE))]):
    return await service.update_org(
        ctx,
        name=data.name,
        modules=data.modules,
        settings=data.settings,
        bump_consent_version=data.bump_consent_version,
    )


@router.put("/orgs/current/attendance-lock", response_model=OrgOut)
async def put_attendance_lock(
    data: AttendanceLockIn, ctx: Annotated[Ctx, Depends(require_permission(POLICIES_MANAGE))]
):
    return await service.set_attendance_lock(ctx, data.locked_through)


@router.get("/orgs/current/attendance-lock", response_model=AttendanceLockIn)
async def get_attendance_lock(
    ctx: Annotated[
        Ctx,
        Depends(require_any_permission(POLICIES_MANAGE, REPORTS_EXPORT, ATTENDANCE_VIEW_ORG)),
    ],
):
    return {"locked_through": await locked_through(ctx.db, ctx.org_id)}
