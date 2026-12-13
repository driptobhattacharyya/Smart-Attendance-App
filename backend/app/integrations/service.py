"""API key and webhook management (tenant session; signed-in users with org.manage; every change
audited)."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select, update

from ..auth.deps import Ctx
from ..core.errors import bad_request, conflict, forbidden, not_found
from ..core.pagination import keyset_page
from ..core.security import new_token, sha256_hex, utcnow
from ..tenancy.models import Organization
from . import webhooks
from .keys_system import API_KEY_PREFIX, DISPLAY_PREFIX_LENGTH
from .models import ApiKey, WebhookDelivery, WebhookEndpoint
from .schemas import (
    ApiKeyCreated,
    ApiKeyIn,
    ApiKeyOut,
    WebhookCreated,
    WebhookIn,
    WebhookOut,
    WebhookUpdate,
)
from .webhooks_system import throttle_test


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


# ---------------------------------------------------------------------------------- webhooks

MAX_WEBHOOKS = 10


def _webhook_brief(endpoint: WebhookEndpoint) -> dict:
    return {"url": endpoint.url, "events": endpoint.events, "active": endpoint.active}


async def _webhook(ctx: Ctx, webhook_id: uuid.UUID, *, lock: bool = False) -> WebhookEndpoint:
    stmt = select(WebhookEndpoint).where(WebhookEndpoint.id == webhook_id)
    # FOR NO KEY UPDATE: emits only need KEY SHARE on the endpoint to insert deliveries for it.
    stmt = stmt.with_for_update(key_share=True) if lock else stmt
    endpoint = (await ctx.db.execute(stmt)).scalar_one_or_none()
    if endpoint is None:
        raise not_found("Webhook")
    return endpoint


async def list_webhooks(
    ctx: Ctx, *, limit: int | None, cursor: str | None
) -> tuple[list[WebhookEndpoint], str | None]:
    return await keyset_page(
        ctx.db,
        select(WebhookEndpoint),
        [WebhookEndpoint.created_at, WebhookEndpoint.id],
        limit=limit,
        cursor=cursor,
        descending=True,
    )


async def create_webhook(ctx: Ctx, data: WebhookIn) -> WebhookCreated:
    url = await webhooks.validate_url(data.url, ctx.settings)
    # The organization row lock serializes concurrent creates, so the limit holds.
    await ctx.db.execute(
        select(Organization.id).where(Organization.id == ctx.org_id).with_for_update(key_share=True)
    )
    count = (await ctx.db.execute(select(func.count()).select_from(WebhookEndpoint))).scalar_one()
    if count >= MAX_WEBHOOKS:
        raise conflict(
            "webhook_limit_reached", f"An organization can have at most {MAX_WEBHOOKS} webhooks"
        )
    secret = webhooks.new_secret()
    endpoint_id = uuid.uuid4()
    endpoint = WebhookEndpoint(
        id=endpoint_id,
        org_id=ctx.org_id,
        url=url,
        secret_enc=webhooks.encrypt_secret(ctx.settings, endpoint_id, secret),
        events=sorted(set(data.events)),
        active=True,
        created_by=ctx.user_id,  # always a person: these routes refuse API keys
        consecutive_failures=0,
    )
    ctx.db.add(endpoint)
    await ctx.db.flush()
    await ctx.db.refresh(endpoint)
    await ctx.audit("webhook.create", "webhook", endpoint.id, after=_webhook_brief(endpoint))
    return WebhookCreated(**WebhookOut.model_validate(endpoint).model_dump(), secret=secret)


async def update_webhook(ctx: Ctx, webhook_id: uuid.UUID, data: WebhookUpdate) -> WebhookEndpoint:
    changes = data.model_dump(exclude_none=True)
    if "url" in changes:  # DNS before the row lock: a slow lookup must not hold up emits
        changes["url"] = await webhooks.validate_url(changes["url"], ctx.settings)
    endpoint = await _webhook(ctx, webhook_id, lock=True)
    before = _webhook_brief(endpoint)
    if "url" in changes:
        endpoint.url = changes["url"]
    if "events" in changes:
        endpoint.events = sorted(set(changes["events"]))
    if "active" in changes and changes["active"] != endpoint.active:
        endpoint.active = changes["active"]
        if endpoint.active:  # resumed by a person: a fresh start
            endpoint.disabled_reason = None
            endpoint.consecutive_failures = 0
            endpoint.failing_since = None
        else:
            endpoint.disabled_reason = "paused"
    await ctx.db.flush()
    if _webhook_brief(endpoint) != before:
        await ctx.audit("webhook.update", "webhook", endpoint.id, before, _webhook_brief(endpoint))
    return endpoint


async def delete_webhook(ctx: Ctx, webhook_id: uuid.UUID) -> None:
    endpoint = await _webhook(ctx, webhook_id, lock=True)
    before = _webhook_brief(endpoint)
    await ctx.db.delete(endpoint)  # its deliveries go with it (ON DELETE CASCADE)
    await ctx.db.flush()
    await ctx.audit("webhook.delete", "webhook", webhook_id, before=before)


async def test_webhook(ctx: Ctx, webhook_id: uuid.UUID) -> None:
    endpoint = await _webhook(ctx, webhook_id)
    if not endpoint.active:
        raise conflict("webhook_inactive", "Resume the webhook before testing it")
    await throttle_test(ctx.database, ctx.org_id)
    await webhooks.queue(
        ctx.db, ctx.org_id, [endpoint.id], webhooks.PING, {"webhook_id": endpoint.id}
    )
    await ctx.audit("webhook.test", "webhook", endpoint.id)


async def list_deliveries(
    ctx: Ctx, webhook_id: uuid.UUID, *, limit: int | None, cursor: str | None
) -> tuple[list[WebhookDelivery], str | None]:
    await _webhook(ctx, webhook_id)
    return await keyset_page(
        ctx.db,
        select(WebhookDelivery).where(WebhookDelivery.endpoint_id == webhook_id),
        [WebhookDelivery.created_at, WebhookDelivery.id],
        limit=limit,
        cursor=cursor,
        descending=True,
    )
