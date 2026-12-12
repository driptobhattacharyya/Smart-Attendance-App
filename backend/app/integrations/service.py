"""API key management (tenant session; signed-in users with org.manage; every change audited)."""

from __future__ import annotations

import uuid

from sqlalchemy import select, update

from ..auth.deps import Ctx
from ..core.errors import bad_request, forbidden, not_found
from ..core.pagination import keyset_page
from ..core.security import new_token, sha256_hex, utcnow
from .keys_system import API_KEY_PREFIX, DISPLAY_PREFIX_LENGTH
from .models import ApiKey
from .schemas import ApiKeyCreated, ApiKeyIn, ApiKeyOut


def _brief(key: ApiKey) -> dict:
    return {
        "name": key.name,
        "prefix": key.prefix,
        "permissions": key.permissions,
        "expires_at": key.expires_at,
    }


async def list_api_keys(
    ctx: Ctx, *, limit: int | None, cursor: str | None
) -> tuple[list[ApiKey], str | None]:
    return await keyset_page(
        ctx.db,
        select(ApiKey),
        [ApiKey.created_at, ApiKey.id],
        limit=limit,
        cursor=cursor,
        descending=True,
    )


async def create_api_key(ctx: Ctx, data: ApiKeyIn) -> ApiKeyCreated:
    permissions = sorted(set(data.permissions))
    if not set(permissions) <= ctx.principal.permissions:
        raise forbidden("You cannot grant a permission you do not hold")
    if data.expires_at is not None and data.expires_at <= utcnow():
        raise bad_request("invalid_expiry", "expires_at must be in the future")
    token = new_token(API_KEY_PREFIX)
    key = ApiKey(
        id=uuid.uuid4(),
        org_id=ctx.org_id,
        name=data.name,
        prefix=token[:DISPLAY_PREFIX_LENGTH],
        token_hash=sha256_hex(token),
        permissions=permissions,
        created_by=ctx.user_id,  # always a person: these routes refuse API keys
        expires_at=data.expires_at,
    )
    ctx.db.add(key)
    await ctx.db.flush()
    await ctx.audit("api_key.create", "api_key", key.id, after=_brief(key))
    return ApiKeyCreated(**ApiKeyOut.model_validate(key).model_dump(), token=token)


async def revoke_api_key(ctx: Ctx, key_id: uuid.UUID) -> None:
    key = (
        await ctx.db.execute(select(ApiKey).where(ApiKey.id == key_id).with_for_update())
    ).scalar_one_or_none()
    if key is None:
        raise not_found("API key")
    if key.revoked_at is not None:
        return
    key.revoked_at = utcnow()
    await ctx.db.flush()
    await ctx.audit("api_key.revoke", "api_key", key.id, _brief(key), {"reason": "manual"})


async def revoke_keys_created_by(ctx: Ctx, user_id: uuid.UUID, reason: str) -> None:
    """A key never outlives its creator's authority: revoked (visibly, audited) in the caller's
    transaction when the creator is disabled or loses org.manage."""
    keys = (
        await ctx.db.execute(
            update(ApiKey)
            .where(ApiKey.created_by == user_id, ApiKey.revoked_at.is_(None))
            .values(revoked_at=utcnow())
            .returning(ApiKey)
        )
    ).scalars()
    for key in list(keys):
        await ctx.audit("api_key.revoke", "api_key", key.id, _brief(key), {"reason": reason})
