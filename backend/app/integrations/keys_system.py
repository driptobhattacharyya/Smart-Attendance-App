"""API key -> organization, before any tenant is known (system session, like desk devices).

Only the key's id and organization leave this module. ``auth.deps`` then opens the tenant session
for that organization and reads the key again under row level security; the permissions come from
that second read.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import or_, select, update

from ..core.db import Database
from ..core.errors import AppError, unauthorized
from ..core.security import sha256_hex, utcnow
from .models import ApiKey, live_key

API_KEY_PREFIX = "atk_"
TOKEN_LENGTH = len(API_KEY_PREFIX) + 43  # secrets.token_urlsafe(32)
DISPLAY_PREFIX_LENGTH = 12
TOUCH_INTERVAL = timedelta(minutes=1)


def invalid_api_key() -> AppError:
    return unauthorized("Invalid API key", "invalid_api_key")


async def resolve_api_key(database: Database, token: str) -> tuple[uuid.UUID, uuid.UUID]:
    """``(key_id, org_id)`` of a live key, else 401 ``invalid_api_key``.

    The lookup is one indexed equality on the SHA-256 of the token; revoked and expired keys are
    filtered in the same query, so they take the same path as unknown ones.
    """
    if len(token) != TOKEN_LENGTH:
        raise invalid_api_key()
    async with database.system_session() as s:
        row = (
            await s.execute(
                select(ApiKey.id, ApiKey.org_id, ApiKey.last_used_at).where(
                    ApiKey.token_hash == sha256_hex(token), live_key()
                )
            )
        ).first()
        if row is None:
            raise invalid_api_key()
        cutoff = utcnow() - TOUCH_INTERVAL
        if row.last_used_at is None or row.last_used_at < cutoff:
            # At most once a minute, in this short transaction that commits before the request's
            # tenant transaction starts: no row lock is held while the request runs, and the
            # repeated condition turns a concurrent duplicate into a no-op.
            await s.execute(
                update(ApiKey)
                .where(
                    ApiKey.id == row.id,
                    or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at < cutoff),
                )
                .values(last_used_at=utcnow())
            )
    return row.id, row.org_id
