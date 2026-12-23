"""Limit on mail sent to an address a caller chose (system session: the ``auth_attempts`` ledger
is not tenant data and ``attendify_app`` has no grant on it)."""

from __future__ import annotations

import uuid
from datetime import timedelta

from ..auth import ratelimit
from ..core.db import Database

KIND = "invite_mail"
PERSON_LIMIT = 5  # one invite plus a few re-sends; a lost invite is re-sent once or twice
ORG_LIMIT = 500  # a whole company imported in a few bulk calls stays well under
WINDOW = timedelta(hours=1)


async def throttle_invite_mail(database: Database, org_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """429 ``rate_limited`` (with ``Retry-After``) past ``PERSON_LIMIT`` mails per person or
    ``ORG_LIMIT`` per organization per hour. Counted in its own transaction, so a request that
    rolls back afterwards still counts."""
    async with database.system_session() as s:
        person, org = f"user:{user_id}", f"org:{org_id}"
        await ratelimit.enforce(s, KIND, [person], limit=PERSON_LIMIT, window=WINDOW)
        await ratelimit.enforce(s, KIND, [org], limit=ORG_LIMIT, window=WINDOW)
        await ratelimit.record(s, KIND, person)
        await ratelimit.record(s, KIND, org)
