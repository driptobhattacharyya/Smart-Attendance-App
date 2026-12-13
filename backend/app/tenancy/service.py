"""Organization settings, modules and plan limits (tenant-scoped; signup lives in signup.py)."""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..attendance.store import lock_period, materialise_days, open_session_query
from ..attendance.store import locked_through as current_lock
from ..auth.deps import Ctx
from ..core.errors import AppError, bad_request, conflict
from ..core.security import utcnow
from ..integrations.webhooks import emit
from ..people.models import User
from .models import Organization

# UTC-12 (POSIX sign is inverted): the last place on Earth where a date ends.
LAST_TIMEZONE = ZoneInfo("Etc/GMT+12")

DEFAULT_MODULES: dict[str, bool] = {
    "geofence": True,
    "face": True,
    "proximity": False,
    "desk_app": False,
    "wfh": False,
    "regularization": True,
    "leave": True,
}

# Settings an org owner may change, with a validator each. Everything else (desk_uuid, plan) is
# platform-controlled.
EDITABLE_SETTINGS: dict[str, Any] = {
    "block_rooted_devices": lambda v: isinstance(v, bool),
    "presence_retention_days": lambda v: (
        isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 3650
    ),
    "desk_activity_monitoring": lambda v: isinstance(v, bool),
}


def default_settings(max_employees: int, retention_days: int) -> dict[str, Any]:
    return {
        "desk_uuid": str(uuid.uuid4()),
        "plan": {"name": "trial", "max_employees": max_employees},
        "block_rooted_devices": True,
        "presence_retention_days": retention_days,
        "desk_activity_monitoring": False,
    }


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (slug or "org")[:40].strip("-") or "org"


async def get_org(session: AsyncSession) -> Organization:
    return (await session.execute(select(Organization))).scalar_one()


def org_snapshot(org: Organization) -> dict[str, Any]:
    return {
        "name": org.name,
        "modules": org.modules,
        "settings": {k: v for k, v in org.settings.items() if k != "desk_uuid"},
        "consent_version": org.consent_version,
        "attendance_locked_through": org.attendance_locked_through,
    }


async def update_org(ctx: Ctx, *, name, modules, settings, bump_consent_version) -> Organization:
    org = await get_org(ctx.db)
    before = org_snapshot(org)
    values: dict[str, Any] = {}
    if name is not None:
        values["name"] = name.strip()
    if modules:
        unknown = set(modules) - set(DEFAULT_MODULES)
        if unknown:
            raise bad_request("unknown_module", "Unknown module", modules=sorted(unknown))
        values["modules"] = {**org.modules, **modules}
    if settings:
        bad = [
            k
            for k, v in settings.items()
            if k not in EDITABLE_SETTINGS or not EDITABLE_SETTINGS[k](v)
        ]
        if bad:
            raise bad_request("invalid_setting", "Unknown or invalid setting", settings=sorted(bad))
        values["settings"] = {**org.settings, **settings}
    if bump_consent_version:
        values["consent_version"] = org.consent_version + 1
    if values:
        await ctx.db.execute(update(Organization).where(Organization.id == org.id).values(**values))
        await ctx.db.refresh(org)
        await ctx.audit("org.update", "organization", org.id, before, org_snapshot(org))
    return org


async def set_attendance_lock(ctx: Ctx, locked_through: date | None) -> Organization:
    org = await get_org(ctx.db)
    # Exclusive: no writer that read the old date is still running, none starts until commit.
    await lock_period(ctx.db, org.id, exclusive=True)
    before = await current_lock(ctx.db, org.id)
    now = utcnow()
    if locked_through is not None:
        # A locked day must be over everywhere on Earth, not only in today's offices: an office
        # added or re-zoned later, or a person moved, must never find their today locked.
        today = now.astimezone(LAST_TIMEZONE).date()
        if locked_through >= today:
            raise bad_request(
                "lock_in_future",
                "The lock date must be before today in every timezone (UTC-12)",
                latest_allowed=(today - timedelta(days=1)).isoformat(),
            )
    if locked_through is not None and (before is None or locked_through > before):
        stmt, s = open_session_query()
        still_open = (
            await ctx.db.execute(
                select(func.count()).select_from(stmt.where(s.day <= locked_through).subquery())
            )
        ).scalar_one()
        if still_open:
            raise conflict(
                "open_sessions",
                f"{still_open} session(s) on or before {locked_through.isoformat()} are still open",
                count=still_open,
            )
        # recompute_days never stores a locked day, so rows are stored before the date moves.
        await materialise_days(ctx.db, org.id, before, locked_through, now)
    if before != locked_through:
        await ctx.db.execute(
            update(Organization)
            .where(Organization.id == org.id)
            .values(attendance_locked_through=locked_through)
        )
        await ctx.db.refresh(org)
        await ctx.audit(
            "attendance.lock_moved",
            "organization",
            org.id,
            {"locked_through": before},
            {"locked_through": locked_through},
        )
        await emit(
            ctx.db,
            org.id,
            "attendance.period_locked",
            {"locked_through": locked_through, "previous_locked_through": before},
        )
    return org


async def count_seats(session: AsyncSession) -> int:
    """Users that occupy a seat: everyone not disabled (invited users count)."""
    return (
        await session.execute(
            select(func.count()).select_from(User).where(User.status != "disabled")
        )
    ).scalar_one()


async def assert_seat_available(session: AsyncSession, org: Organization) -> None:
    # Serialize concurrent user creation so two requests cannot both take the last seat. FOR NO
    # KEY UPDATE: inserts that reference the organization (check-ins, logins) only need KEY SHARE,
    # so a long bulk sync holding this does not block them.
    await session.execute(
        select(Organization.id).where(Organization.id == org.id).with_for_update(key_share=True)
    )
    limit = (org.settings.get("plan") or {}).get("max_employees")
    if limit is not None and await count_seats(session) >= limit:
        raise AppError(
            403,
            "plan_limit_reached",
            "Your plan's employee limit has been reached",
            {"max_employees": limit},
        )
