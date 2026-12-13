"""Bulk people sync (docs/integration-v1.md section 3): each row goes through the single-person
service paths inside its own savepoint, so every guard there applies unchanged."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select

from ..auth.deps import Ctx
from ..core.errors import AppError, bad_request, conflict
from ..places.models import Office
from . import service
from .models import Department, User
from .schemas import BulkError, BulkPeopleIn, BulkPerson, BulkResult, UserCreate, UserUpdate


async def _by_name(ctx: Ctx, model: Any, name: str) -> Any:
    return (
        (await ctx.db.execute(select(model).where(func.lower(model.name) == name.strip().lower())))
        .scalars()
        .first()
    )


async def _wanted(ctx: Ctx, row: BulkPerson) -> dict[str, Any]:
    """The stored columns this row asks for, references resolved (errors raise before any write)."""
    sent = row.model_fields_set
    want: dict[str, Any] = {
        "external_id": row.external_id,
        "name": row.name.strip(),
        "email": row.email.lower(),
    }
    if row.employee_code is not None:
        want["employee_code"] = row.employee_code.strip()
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
    if "manager_external_id" in sent:
        manager_id = None
        if row.manager_external_id:
            manager_id = (
                await ctx.db.execute(
                    select(User.id).where(User.external_id == row.manager_external_id)
                )
            ).scalar_one_or_none()
            if manager_id is None:
                raise bad_request("unknown_manager", "No person has that manager_external_id")
        want["manager_id"] = manager_id
    if "department" in sent:
        dept = await _by_name(ctx, Department, row.department) if row.department else None
        if row.department and dept is None:
            dept = await service.create_department(ctx, row.department)
        want["department_id"] = dept.id if dept else None
    return want


async def _apply(ctx: Ctx, row: BulkPerson, send_invites: bool) -> tuple[str, uuid.UUID]:
    want = await _wanted(ctx, row)
    user = (
        await ctx.db.execute(select(User).where(User.external_id == row.external_id))
    ).scalar_one_or_none()
    if user is None:
        user = (
            await ctx.db.execute(select(User).where(User.email == want["email"]))
        ).scalar_one_or_none()
        if user is not None and user.external_id is not None:
            raise conflict(
                "external_id_conflict", "That e-mail belongs to a person with another external ID"
            )
    if user is None:
        created = await service.create_user(
            ctx,
            UserCreate(**want),
            send_invite=send_invites and row.active is not False,
        )
        if row.active is False:
            await service.disable_user(ctx, created.id)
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
        await service.enable_user(ctx, user.id)
        changed = True
    return ("updated" if changed else "unchanged"), user.id


def _order(rows: list[BulkPerson]) -> list[int]:
    """Row indexes with in-batch managers first, so a manager exists before the report is applied.
    Rows stuck in a reporting cycle keep input order and fail normally."""
    ids = {r.external_id for r in rows}
    done: set[str] = set()
    order: list[int] = []
    pending = list(range(len(rows)))
    while pending:
        ready = [
            i
            for i in pending
            if rows[i].manager_external_id not in ids or rows[i].manager_external_id in done
        ]
        batch = ready or pending
        order += batch
        done |= {rows[i].external_id for i in batch}
        pending = [i for i in pending if i not in batch]
    return order


async def sync_people(ctx: Ctx, body: BulkPeopleIn) -> list[BulkResult]:
    results: dict[int, BulkResult] = {}
    for i in _order(body.people):
        row = body.people[i]
        mailed = len(ctx.outbox.messages)
        try:
            async with ctx.db.begin_nested():
                status, user_id = await _apply(ctx, row, body.send_invites)
            results[i] = BulkResult(external_id=row.external_id, status=status, user_id=user_id)
        except AppError as exc:
            del ctx.outbox.messages[mailed:]  # the row rolled back; its mail must not go out
            results[i] = BulkResult(
                external_id=row.external_id,
                status="error",
                error=BulkError(code=exc.code, message=exc.message),
            )
    return [results[i] for i in range(len(body.people))]
