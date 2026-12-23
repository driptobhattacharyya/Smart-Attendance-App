"""API key -> organization, before any tenant is known (system session, like desk devices).

Only the key's id and organization leave this module. ``auth.deps`` then opens the tenant session
for that organization and reads the key again under row level security; the permissions come from
that second read.
"""

from __future__ import annotations

import ipaddress
import math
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


def address_bucket(ip: str | None) -> str:
    """Ledger key for a client address: IPv4 per address, IPv6 per /64 (one subscriber can rotate
    through the whole /64). Anything unparsable is limited as the literal string. Truncated here
    to the ledger's key length so the count and the record always use the same key."""
    try:
        a = ipaddress.ip_address(ip or "")
        if isinstance(a, ipaddress.IPv6Address):
            a = a.ipv4_mapped or ipaddress.ip_network(f"{a}/64", strict=False)
        bucket = str(a)
    except ValueError:
        bucket = ip or "unknown"
    return f"ip:{bucket}"[:300]


async def resolve_api_key(
    database: Database, token: str, ip: str | None
) -> tuple[uuid.UUID, uuid.UUID]:
    """``(key_id, org_id)`` of a live key, else 401 ``invalid_api_key`` or 429 ``rate_limited``.

    The lookup is one indexed equality on the SHA-256 of the token; revoked and expired keys are
    filtered in the same query, so they take the same path as unknown ones. The same statement
    counts and dates this address's recent failures (``auth_attempts``, the ledger login uses),
    so the limit costs no extra round trip. A valid key always works, whatever the address's
    count. An invalid key from an address with ``MAX_FAILURES`` in ``WINDOW`` gets 429 and is not
    recorded, so the table gains at most ``MAX_FAILURES`` rows per address per window; below the
    limit it gets 401 and is recorded in its own committed write. ``Retry-After`` is when the
    address's oldest counted failure leaves the window (once it does the count is below the
    limit); under concurrency a few extra rows can exist, then it is a slight underestimate.
    The 429 reveals nothing a 401 would not: it depends on the address's history, not on the token.
    shortcut: the count is read and written in separate statements, so parallel requests from one
    address can overshoot by the number in flight; upgrade: an advisory lock per address, if
    that ever matters (tokens carry 256 bits, so extra guesses are harmless).
    """
    address = address_bucket(ip)
    recent = (
        select(func.count().label("n"), func.min(AuthAttempt.at).label("oldest"))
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
                select(
                    recent.c.n, recent.c.oldest, ApiKey.id, ApiKey.org_id, ApiKey.last_used_at
                ).select_from(
                    recent.outerjoin(ApiKey, and_(ApiKey.token_hash == token_hash, live_key()))
                )
            )
        ).one()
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
        if row.n >= MAX_FAILURES:
            wait = row.oldest + WINDOW - utcnow()
            raise AppError(
                429,
                "rate_limited",
                "Too many failed API key attempts. Try again later.",
                headers={"Retry-After": str(max(1, math.ceil(wait.total_seconds())))},
            )
        await ratelimit.record(s, KIND, address)
        await s.commit()  # the failure must persist even though we raise
    raise invalid_api_key()
