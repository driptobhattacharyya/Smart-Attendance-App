from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from ...auth.deps import Ctx
from ...core.pagination import Page
from ...integrations import service
from ...integrations.schemas import (
    ApiKeyCreated,
    ApiKeyIn,
    ApiKeyOut,
    WebhookCreated,
    WebhookDeliveryOut,
    WebhookIn,
    WebhookOut,
    WebhookUpdate,
)
from ...rbac.deps import require_permission
from ...rbac.permissions import ORG_MANAGE

router = APIRouter(prefix="/integrations", tags=["integrations"])

# Signed-in users only (no ``api_key=True``): a key can never manage keys or webhooks.
Owner = Annotated[Ctx, Depends(require_permission(ORG_MANAGE))]


@router.get("/api-keys", response_model=Page[ApiKeyOut])
async def list_api_keys(
    ctx: Owner,
    limit: int | None = Query(default=None, ge=1, le=200),
    cursor: str | None = None,
):
    keys, next_cursor = await service.list_api_keys(ctx, limit=limit, cursor=cursor)
    return Page[ApiKeyOut](
        items=[ApiKeyOut.model_validate(k) for k in keys], next_cursor=next_cursor
    )


@router.post("/api-keys", response_model=ApiKeyCreated, status_code=201)
async def create_api_key(data: ApiKeyIn, ctx: Owner):
    return await service.create_api_key(ctx, data)


@router.delete("/api-keys/{key_id}", status_code=204)
async def revoke_api_key(key_id: uuid.UUID, ctx: Owner):
    await service.revoke_api_key(ctx, key_id)
    return Response(status_code=204)


@router.get("/webhooks", response_model=Page[WebhookOut])
async def list_webhooks(
    ctx: Owner,
    limit: int | None = Query(default=None, ge=1, le=200),
    cursor: str | None = None,
):
    items, next_cursor = await service.list_webhooks(ctx, limit=limit, cursor=cursor)
    return Page[WebhookOut](
        items=[WebhookOut.model_validate(w) for w in items], next_cursor=next_cursor
    )


@router.post("/webhooks", response_model=WebhookCreated, status_code=201)
async def create_webhook(data: WebhookIn, ctx: Owner):
    return await service.create_webhook(ctx, data)


@router.patch("/webhooks/{webhook_id}", response_model=WebhookOut)
async def update_webhook(webhook_id: uuid.UUID, data: WebhookUpdate, ctx: Owner):
    return WebhookOut.model_validate(await service.update_webhook(ctx, webhook_id, data))


@router.delete("/webhooks/{webhook_id}", status_code=204)
async def delete_webhook(webhook_id: uuid.UUID, ctx: Owner):
    await service.delete_webhook(ctx, webhook_id)
    return Response(status_code=204)


@router.post("/webhooks/{webhook_id}/test", status_code=202)
async def test_webhook(webhook_id: uuid.UUID, ctx: Owner):
    await service.test_webhook(ctx, webhook_id)
    return {"queued": True}


@router.get("/webhooks/{webhook_id}/deliveries", response_model=Page[WebhookDeliveryOut])
async def list_deliveries(
    webhook_id: uuid.UUID,
    ctx: Owner,
    limit: int | None = Query(default=None, ge=1, le=200),
    cursor: str | None = None,
):
    items, next_cursor = await service.list_deliveries(ctx, webhook_id, limit=limit, cursor=cursor)
    return Page[WebhookDeliveryOut](
        items=[WebhookDeliveryOut.model_validate(d) for d in items], next_cursor=next_cursor
    )
