"""Bulk people sync (docs/integration-v1.md section 3): each row goes through the single-person
service paths inside its own savepoint, so every guard there applies unchanged.

Pass 1 creates or updates every row without its manager; pass 2 sets managers, so the order of
rows in the batch does not matter."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select

from ..attendance.store import lock_period
from ..auth.deps import Ctx
from ..core.errors import AppError, bad_request, conflict
from ..core.nul import has_nul
from ..integrations import webhooks
from ..places.models import Office
from . import service
from .models import Department, User
from .schemas import BulkError, BulkPeopleIn, BulkPerson, BulkResult, UserCreate, UserUpdate


async def _by_name(ctx: Ctx, model: Any, name: str) -> Any:
    return (
        (
            await ctx.db.execute(
                select(model).where(
                    model.org_id == ctx.org_id, func.lower(model.name) == func.lower(name)
                )
            )
        )
        .scalars()
        .first()
    )


async def _wanted(ctx: Ctx, row: BulkPerson) -> dict[str, Any]:
    """The stored columns this row asks for, except the manager (errors raise before any write)."""
    sent = row.model_fields_set
    want: dict[str, Any] = {
        "external_id": row.external_id,
        "name": row.name,
        "email": row.email.lower(),
    }
    if row.employee_code is not None:
        want["employee_code"] = row.employee_code
    if "phone" in sent:
        want["phone"] = row.phone
    if row.role_key is not None:
        if row.role_key == "owner":
            raise bad_request("role_not_allowed", "The owner role cannot be set through bulk sync")
        want["role_key"] = row.role_key
    if "office" in sent:
        office = await _by_name(ctx, Office, row.office) if row.office else None
        if row.office and office is None:
            raise bad_request("unknown_office", f"Unknown office: {row.office}")
        want["office_id"] = office.id if office else None
    if "department" in sent:
        dept = await _by_name(ctx, Department, row.department) if row.department else None
        if row.department and dept is None:
            dept = await service.create_department(ctx, row.department)
        want["department_id"] = dept.id if dept else None
    if "manager_external_id" in sent and row.manager_external_id is None:
        want["manager_id"] = None  # an explicit null clears it
    return want


async def _apply(ctx: Ctx, row: BulkPerson, send_invites: bool) -> tuple[str, uuid.UUID | None]:
    if has_nul(row.model_dump()):  # before any lookup: Postgres text cannot hold NUL
        raise bad_request("invalid_row", "The row has an invalid value")
    user = (
        await ctx.db.execute(
            select(User).where(User.org_id == ctx.org_id, User.external_id == row.external_id)
        )
    ).scalar_one_or_none()
    email = row.email.lower()
    if user is None:
        user = (
            await ctx.db.execute(
                select(User).where(User.org_id == ctx.org_id, func.lower(User.email) == email)
            )
        ).scalar_one_or_none()
        if user is not None and user.external_id is not None:
            raise conflict(
                "external_id_conflict", "That e-mail belongs to a person with another external ID"
            )
    if user is None and row.active is False:
        return "unchanged", None  # inactive people who never had an account are not imported
    want = await _wanted(ctx, row)
    if user is None:
        created = await service.create_user(ctx, UserCreate(**want), send_invite=send_invites)
        return "created", created.id

    await service.assert_caller_may_manage(ctx, user.role_key, want.get("role_key"))
    changes = {k: v for k, v in want.items() if getattr(user, k) != v}
    changed = bool(changes)
    if changes:
        await service.update_user(ctx, user.id, UserUpdate(**changes))
    if row.active is False and user.status != "disabled":
        await service.disable_user(ctx, user.id)
        changed = True
    elif row.active and user.status == "disabled":
        await service.enable_user(ctx, user.id, send_invite=send_invites)
        changed = True
    return ("updated" if changed else "unchanged"), user.id


async def _set_manager(ctx: Ctx, user_id: uuid.UUID, manager_external_id: str) -> bool:
    manager_id = (
        await ctx.db.execute(
            select(User.id).where(
                User.org_id == ctx.org_id, User.external_id == manager_external_id
            )
        )
    ).scalar_one_or_none()
    if manager_id is None:
        raise bad_request("unknown_manager", "No person has that manager_external_id")
    user = (await ctx.db.execute(select(User).where(User.id == user_id))).scalar_one()
    if user.manager_id == manager_id:
        return False
    await service.update_user(ctx, user_id, UserUpdate(manager_id=manager_id))
    return True


def _error(exc: AppError | ValidationError) -> BulkError:
    if isinstance(exc, ValidationError):
        return BulkError(code="invalid_row", message="The row has an invalid value")
    return BulkError(code=exc.code, message=exc.message)


async def sync_people(ctx: Ctx, body: BulkPeopleIn) -> list[BulkResult]:
    # Before any row lock: a disabled person takes this lock shared anyway, and the payroll lock
    # move takes it exclusively and then the organization row, so both must take it first.
    await lock_period(ctx.db, ctx.org_id)
    with webhooks.cached_subscribers(ctx.db):
        return await _sync(ctx, body)


async def _sync(ctx: Ctx, body: BulkPeopleIn) -> list[BulkResult]:
    rows = body.people
    results: list[BulkResult] = []
    for row in rows:
        mailed = len(ctx.outbox.messages)
        try:
            async with ctx.db.begin_nested():
                status, user_id = await _apply(ctx, row, body.send_invites)
            results.append(BulkResult(external_id=row.external_id, status=status, user_id=user_id))
        except (AppError, ValidationError) as exc:
            del ctx.outbox.messages[mailed:]  # the row rolled back; its mail must not go out
            results.append(
                BulkResult(external_id=row.external_id, status="error", error=_error(exc))
            )

    for row, result in zip(rows, results, strict=True):
        if result.status == "error" or result.user_id is None or not row.manager_external_id:
            continue
        mailed = len(ctx.outbox.messages)
        try:
            async with ctx.db.begin_nested():
                if await _set_manager(ctx, result.user_id, row.manager_external_id):
                    if result.status == "unchanged":
                        result.status = "updated"
        except (AppError, ValidationError) as exc:
            del ctx.outbox.messages[mailed:]
            result.status, result.error = "error", _error(exc)
    return results
