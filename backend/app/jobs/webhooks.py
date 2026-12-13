"""Webhook delivery job (``POST /internal/jobs/deliver-webhooks``, every minute).

Rows are claimed with ``FOR UPDATE SKIP LOCKED`` in a short transaction that also moves
``next_attempt_at`` forward by ``LEASE``: no row lock or connection is held while posting, two
overlapping runs never take the same row, and a row whose run died mid-flight is due again once
the lease ends. Results are written in a second short transaction. The run stops claiming after
``CLAIM_BUDGET_SECONDS``, so it ends well inside the 30 s Lambda timeout even when every receiver
is slow (one batch at most adds the 10 s send timeout).
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from sqlalchemy import text, update

from ..audit.service import write_audit
from ..core.config import Settings
from ..core.crypto import DecryptionError
from ..core.db import Database
from ..integrations import webhooks
from ..integrations.models import WebhookEndpoint

logger = logging.getLogger("attendify.webhooks")

BACKOFF = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=6),
    timedelta(hours=12),
    timedelta(hours=24),
)
MAX_ATTEMPTS = len(BACKOFF) + 1
DEACTIVATE_AFTER = 50
CONCURRENCY = 10
MAX_PER_RUN = 500
CLAIM_BUDGET_SECONDS = 15
LEASE = timedelta(minutes=2)

_CLAIM = text(
    """WITH due AS (
           SELECT d.id
           FROM webhook_deliveries d
           JOIN webhook_endpoints e ON e.id = d.endpoint_id
           JOIN organizations o ON o.id = d.org_id
           WHERE d.status = 'pending' AND d.next_attempt_at <= now()
             AND e.active AND o.status = 'active'
           ORDER BY d.next_attempt_at
           LIMIT :n
           FOR UPDATE OF d SKIP LOCKED
       )
       UPDATE webhook_deliveries d
       SET next_attempt_at = now() + CAST(:lease AS interval)
       FROM due, webhook_endpoints e
       WHERE d.id = due.id AND e.id = d.endpoint_id
       RETURNING d.id, d.org_id, d.endpoint_id, d.event_type, d.payload, d.attempts,
                 e.url, e.secret_enc"""
)


async def claim(database: Database, n: int) -> list[Any]:
    async with database.system_session() as s:
        return list((await s.execute(_CLAIM, {"n": n, "lease": LEASE})).all())


async def _attempt(settings: Settings, row: Any) -> tuple[int | None, str | None]:
    try:
        secret = webhooks.decrypt_secret(settings, row.endpoint_id, row.secret_enc)
    except DecryptionError:
        return None, "secret unreadable"
    body = webhooks.encode_body(row.payload)
    headers = {
        "X-Attendify-Signature": webhooks.signature(secret, int(time.time()), body),
        "X-Attendify-Event": row.event_type,
        "X-Attendify-Delivery": str(row.id),
    }
    return await webhooks.send(row.url, body, headers, strict=settings.webhook_urls_strict)


async def _record(database: Database, row: Any, status: int | None, error: str | None) -> str:
    ok = error is None and status is not None and 200 <= status < 300
    attempts = row.attempts + 1
    async with database.system_session() as s:
        if ok:
            outcome = "delivered"
            await s.execute(
                text(
                    """UPDATE webhook_deliveries SET status = 'delivered', attempts = :a,
                           last_status = :st, last_error = NULL, delivered_at = now()
                       WHERE id = :id AND status = 'pending'"""
                ),
                {"a": attempts, "st": status, "id": row.id},
            )
            await s.execute(
                update(WebhookEndpoint)
                .where(WebhookEndpoint.id == row.endpoint_id)
                .values(consecutive_failures=0)
            )
            return outcome
        final = attempts >= MAX_ATTEMPTS
        outcome = "failed" if final else "retrying"
        delay = timedelta(0) if final else BACKOFF[attempts - 1]
        await s.execute(
            text(
                """UPDATE webhook_deliveries SET status = :status, attempts = :a,
                       last_status = :st, last_error = :err,
                       next_attempt_at = now() + CAST(:delay AS interval)
                   WHERE id = :id AND status = 'pending'"""
            ),
            {
                "status": "failed" if final else "pending",
                "a": attempts,
                "st": status,
                "err": error,
                "delay": delay,
                "id": row.id,
            },
        )
        failures, active = (
            await s.execute(
                update(WebhookEndpoint)
                .where(WebhookEndpoint.id == row.endpoint_id)
                .values(consecutive_failures=WebhookEndpoint.consecutive_failures + 1)
                .returning(WebhookEndpoint.consecutive_failures, WebhookEndpoint.active)
            )
        ).one()
        if active and failures >= DEACTIVATE_AFTER:
            reason = f"Deactivated after {DEACTIVATE_AFTER} consecutive failed deliveries"
            await s.execute(
                update(WebhookEndpoint)
                .where(WebhookEndpoint.id == row.endpoint_id)
                .values(active=False, disabled_reason=reason)
            )
            await write_audit(
                s,
                org_id=row.org_id,
                actor_kind="system",
                action="webhook.deactivated",
                target_type="webhook",
                target_id=row.endpoint_id,
                after={"reason": reason, "consecutive_failures": failures},
            )
    return outcome


async def _deliver(settings: Settings, database: Database, row: Any) -> str:
    status, error = await _attempt(settings, row)
    return await _record(database, row, status, error)


async def deliver_webhooks(database: Database, settings: Settings) -> dict[str, Any]:
    started = time.monotonic()
    totals = {"delivered": 0, "retrying": 0, "failed": 0}
    done = 0
    while done < MAX_PER_RUN and time.monotonic() - started < CLAIM_BUDGET_SECONDS:
        rows = await claim(database, min(CONCURRENCY, MAX_PER_RUN - done))
        if not rows:
            break
        results = await asyncio.gather(
            *(_deliver(settings, database, row) for row in rows), return_exceptions=True
        )
        for row, result in zip(rows, results, strict=True):
            if isinstance(result, BaseException):
                # The lease makes the row due again; never log the payload or the secret.
                logger.error("webhook delivery %s failed: %s", row.id, type(result).__name__)
                continue
            totals[result] += 1
        done += len(rows)
    return totals
