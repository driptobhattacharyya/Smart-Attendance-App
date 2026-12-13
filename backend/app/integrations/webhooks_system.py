"""Rate limit for webhook test pings (system session: the ``auth_attempts`` ledger is not tenant
data and ``attendify_app`` has no grant on it)."""

from __future__ import annotations

import uuid
from datetime import timedelta

from ..auth import ratelimit
from ..core.db import Database

TEST_KIND = "webhook_test"
TEST_LIMIT = 5
TEST_WINDOW = timedelta(minutes=1)


async def throttle_test(database: Database, org_id: uuid.UUID) -> None:
    """429 ``rate_limited`` past ``TEST_LIMIT`` test pings per organization per minute. Counted in
    its own transaction, so a refused or rolled-back test still counts."""
    async with database.system_session() as s:
        key = str(org_id)
        await ratelimit.enforce(s, TEST_KIND, [key], limit=TEST_LIMIT, window=TEST_WINDOW)
        await ratelimit.record(s, TEST_KIND, key)
