"""API key -> organization, before any tenant is known (system session, like desk devices).

Only the key's id and organization leave this module. ``auth.deps`` then opens the tenant session
for that organization and reads the key again under row level security; the permissions come from
that second read.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import and_, func, or_, select, update

from ..auth import ratelimit
from ..auth.models import AuthAttempt
from ..core.db import Database
from ..core.errors import AppError, unauthorized
from ..core.security import sha256_hex, utcnow
from .models import ApiKey, live_key

API_KEY_PREFIX = "atk_"
TOKEN_LENGTH = len(API_KEY_PREFIX) + 43  # secrets.token_urlsafe(32)
DISPLAY_PREFIX_LENGTH = 12
TOUCH_INTERVAL = timedelta(minutes=1)
KIND = "api_key"
MAX_FAILURES = 20  # failed lookups from one address per WINDOW
WINDOW = timedelta(minutes=15)


def invalid_api_key() -> AppError:
    return unauthorized("Invalid API key", "invalid_api_key")


async def resolve_api_key(
    database: Database, token: str, ip: str | None
) -> tuple[uuid.UUID, uuid.UUID]:
    """``(key_id, org_id)`` of a live key, else 401 ``invalid_api_key``.

    The lookup is one indexed equality on the SHA-256 of the token; revoked and expired keys are
    filtered in the same query, so they take the same path as unknown ones. The same statement
    counts this address's recent failures (``auth_attempts``, the ledger login uses), so the
    limit costs no extra round trip: at ``MAX_FAILURES`` in ``WINDOW`` the address gets 429 even
    for a valid key (else a guess that happens to be right would pass). A failure is recorded in
    its own committed write; a refused request records nothing, so the count stops growing.
    Another address is untouched. shortcut: an attacker on the same address as a customer (office
    NAT) can lock that customer's integration out for the window; upgrade: per-key counters.
    """
    address = f"ip:{ip or 'unknown'}"
    recent = (
        select(func.count().label("n"))
        .select_from(AuthAttempt)
        .where(
            AuthAttempt.kind == KIND,
            AuthAttempt.key == address,
            AuthAttempt.at > utcnow() - WINDOW,
        )
        .subquery()
    )
    # A wrong-length token never matches (empty hash), so it is counted like any other miss.
    token_hash = sha256_hex(token) if len(token) == TOKEN_LENGTH else ""
    async with database.system_session() as s:
        row = (
            await s.execute(
                select(recent.c.n, ApiKey.id, ApiKey.org_id, ApiKey.last_used_at).select_from(
                    recent.outerjoin(ApiKey, and_(ApiKey.token_hash == token_hash, live_key()))
                )
            )
        ).one()
        if row.n >= MAX_FAILURES:
            raise AppError(
                429,
                "rate_limited",
                "Too many failed API key attempts. Try again later.",
                headers={"Retry-After": str(int(WINDOW.total_seconds()))},
            )
        if row.id is not None:
            cutoff = utcnow() - TOUCH_INTERVAL
            if row.last_used_at is None or row.last_used_at < cutoff:
                # At most once a minute, in this short transaction that commits before the
                # request's tenant transaction starts: no row lock is held while the request
                # runs, and the repeated condition turns a concurrent duplicate into a no-op.
                await s.execute(
                    update(ApiKey)
                    .where(
                        ApiKey.id == row.id,
                        or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at < cutoff),
                    )
                    .values(last_used_at=utcnow())
                )
            return row.id, row.org_id
        await ratelimit.record(s, KIND, address)
        await s.commit()  # the failure must persist even though we raise
    raise invalid_api_key()
