from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from ...auth.deps import Ctx
from ...core.pagination import Page
from ...integrations import service
from ...integrations.schemas import ApiKeyCreated, ApiKeyIn, ApiKeyOut
from ...rbac.deps import require_permission
from ...rbac.permissions import ORG_MANAGE

router = APIRouter(prefix="/integrations", tags=["integrations"])

# Signed-in users only (no ``api_key=True``): a key can never mint, list or revoke keys.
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
