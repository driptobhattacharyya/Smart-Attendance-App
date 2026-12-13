"""Webhook delivery job (``POST /internal/jobs/deliver-webhooks``, every minute).

Rows are claimed with ``FOR UPDATE SKIP LOCKED`` in a short transaction that also moves
``next_attempt_at`` forward by ``LEASE``: no row lock or connection is held while posting, two
overlapping runs never take the same row, and a row whose run died mid-flight is due again once
the lease ends. Results are written in a second short transaction.

Up to ``CONCURRENCY`` posts run at once, refilled as each finishes, and one endpoint never has more
than ``PER_ENDPOINT`` of them in flight, so a slow receiver cannot starve the others. The run stops
claiming after ``CLAIM_BUDGET_SECONDS``, so it ends well inside the 30 s Lambda timeout even when
every receiver is slow (each post adds at most the 10 s send timeout).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, text, update

from ..audit.service import write_audit
from ..core.config import Settings
from ..core.crypto import DecryptionError
from ..core.db import Database
from ..core.email import EmailSender, Outbox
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
FAILING_FOR = timedelta(hours=24)  # and the streak's first failure at least this old
CONCURRENCY = 10
MAX_PER_RUN = 500
CLAIM_BUDGET_SECONDS = 15
LEASE = timedelta(minutes=2)
PER_ENDPOINT = 2

# Only active endpoints of active organizations are walked, so rows held for a paused endpoint or a
# suspended organization are never looked at. For each, its oldest due rows (at most PER_ENDPOINT
# less what this run already has in flight for it) come from the (endpoint_id, next_attempt_at)
# index; the oldest of those overall are then locked and re-checked one level up.
_CLAIM = text(
    """WITH candidates AS (
           SELECT c.id, c.next_attempt_at
           FROM webhook_endpoints e
           JOIN organizations o ON o.id = e.org_id
           LEFT JOIN unnest(CAST(:busy_ids AS uuid[]), CAST(:busy_counts AS integer[]))
               AS b (endpoint_id, n) ON b.endpoint_id = e.id
           CROSS JOIN LATERAL (
               SELECT d.id, d.next_attempt_at
               FROM webhook_deliveries d
               WHERE d.endpoint_id = e.id AND d.status = 'pending'
                 AND d.next_attempt_at <= now()
               ORDER BY d.next_attempt_at, d.id
               LIMIT greatest(:per_endpoint - coalesce(b.n, 0), 0)
           ) c
           WHERE e.active AND o.status = 'active'
           ORDER BY c.next_attempt_at
           LIMIT :n
       ), due AS (
           SELECT d.id
           FROM webhook_deliveries d
           JOIN candidates c ON c.id = d.id
           WHERE d.status = 'pending' AND d.next_attempt_at <= now()
           FOR UPDATE OF d SKIP LOCKED
       )
       UPDATE webhook_deliveries d
       SET next_attempt_at = now() + CAST(:lease AS interval)
       FROM due, webhook_endpoints e
       WHERE d.id = due.id AND e.id = d.endpoint_id
       RETURNING d.id, d.org_id, d.endpoint_id, d.event_type, d.payload, d.attempts,
                 e.url, e.secret_enc"""
)


async def claim(
    database: Database, n: int, busy: Mapping[uuid.UUID, int] | None = None
) -> list[Any]:
    """Lease up to ``n`` due rows; ``busy`` counts this run's in-flight posts per endpoint."""
    busy = busy or {}
    params = {
        "n": n,
        "lease": LEASE,
        "per_endpoint": PER_ENDPOINT,
        "busy_ids": list(busy),
        "busy_counts": list(busy.values()),
    }
    async with database.system_session() as s:
        return list((await s.execute(_CLAIM, params)).all())


async def _attempt(settings: Settings, row: Any) -> tuple[int | None, str | None]:
    try:
        secret = webhooks.decrypt_secret(settings, row.endpoint_id, row.secret_enc)
        body = webhooks.encode_body(row.payload)
        headers = {
            "X-Attendify-Signature": webhooks.signature(secret, int(time.time()), body),
            "X-Attendify-Event": row.event_type,
            "X-Attendify-Delivery": str(row.id),
        }
    except DecryptionError:
        return None, "secret unreadable"
    except Exception as exc:  # a counted attempt; the class only (a message may quote data)
        return None, f"delivery error ({type(exc).__name__})"
    return await webhooks.send(row.url, body, headers, strict=settings.webhook_urls_strict)


_DEACTIVATED = (
    f"Deactivated after {DEACTIVATE_AFTER} or more consecutive failed deliveries "
    "over at least 24 hours"
)


def _queue_deactivation_mail(
    outbox: Outbox, settings: Settings, owners: list[Any], url: str, failures: int, since: datetime
) -> None:
    """Plain text to each owner: which URL, why, and where to turn it back on (no payload or
    secret)."""
    link = f"{settings.public_app_url.rstrip('/')}/integrations"
    url = url.split("?", 1)[0].split("#", 1)[0]  # a query string may carry the receiver's token
    for owner in owners:
        outbox.add(
            owner.email,
            "Attendify switched off one of your webhooks",
            f"Hi {owner.name},\n\nAttendify switched off the webhook {url} of {owner.org_name}. "
            f"Its last {failures} deliveries failed, the first of them on "
            f"{since.astimezone(UTC):%Y-%m-%d %H:%M} UTC, so no new events are queued for it.\n\n"
            "Once the receiver works again, turn the webhook back on under Integrations, "
            f"Webhooks in the Attendify admin console:\n{link}\n",
        )


async def _record(
    database: Database,
    row: Any,
    status: int | None,
    error: str | None,
    *,
    settings: Settings,
    outbox: Outbox,
) -> str | None:
    """The attempt's outcome, or None when the endpoint was deleted meanwhile. A deactivation
    queues its owner e-mail in ``outbox``, to be sent once this commits."""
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
                .values(consecutive_failures=0, failing_since=None)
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
        # A burst of failures during a short outage must not switch the endpoint off: it takes
        # DEACTIVATE_AFTER failures in a row *and* a streak at least FAILING_FOR old.
        since = func.coalesce(WebhookEndpoint.failing_since, func.now())
        counted = (
            await s.execute(
                update(WebhookEndpoint)
                .where(WebhookEndpoint.id == row.endpoint_id)
                .values(
                    consecutive_failures=WebhookEndpoint.consecutive_failures + 1,
                    failing_since=since,
                )
                .returning(
                    WebhookEndpoint.consecutive_failures,
                    WebhookEndpoint.active,
                    WebhookEndpoint.failing_since,
                    WebhookEndpoint.failing_since <= func.now() - FAILING_FOR,
                    WebhookEndpoint.url,
                )
            )
        ).one_or_none()
        if counted is None:
            return None  # deleted between claim and record; its deliveries went with it
        failures, active, failing_since, long_enough, url = counted
        if active and failures >= DEACTIVATE_AFTER and long_enough:
            await s.execute(
                update(WebhookEndpoint)
                .where(WebhookEndpoint.id == row.endpoint_id)
                .values(active=False, disabled_reason=_DEACTIVATED)
            )
            await write_audit(
                s,
                org_id=row.org_id,
                actor_kind="system",
                action="webhook.deactivated",
                target_type="webhook",
                target_id=row.endpoint_id,
                after={
                    "reason": _DEACTIVATED,
                    "consecutive_failures": failures,
                    "failing_since": failing_since.isoformat(),
                },
            )
            owners = (
                await s.execute(
                    text(
                        """SELECT u.email, u.name, o.name AS org_name
                           FROM users u JOIN organizations o ON o.id = u.org_id
                           WHERE u.org_id = :org AND u.role_key = 'owner'
                             AND u.status = 'active'"""
                    ),
                    {"org": row.org_id},
                )
            ).all()
            _queue_deactivation_mail(outbox, settings, owners, url, failures, failing_since)
    return outcome


async def _deliver(
    settings: Settings, database: Database, email: EmailSender | None, row: Any
) -> str | None:
    status, error = await _attempt(settings, row)
    outbox = Outbox()
    try:
        outcome = await _record(database, row, status, error, settings=settings, outbox=outbox)
    except Exception as exc:
        # Whatever the receiver sent must not keep the attempt from being counted (else the row
        # is re-sent every lease for 30 days): record it again with the error class only.
        logger.error("webhook delivery %s: recording failed: %s", row.id, type(exc).__name__)
        outbox = Outbox()
        fallback = None if error is None else f"unrecordable response ({type(exc).__name__})"
        outcome = await _record(database, row, status, fallback, settings=settings, outbox=outbox)
    if email is not None:
        await outbox.flush(email)
    return outcome


async def deliver_webhooks(
    database: Database, settings: Settings, email: EmailSender | None = None
) -> dict[str, Any]:
    started = time.monotonic()
    totals = {"delivered": 0, "retrying": 0, "failed": 0}
    claimed = 0
    running: dict[asyncio.Task, Any] = {}
    exhausted = False  # the last claim found nothing more to take
    while True:
        free = CONCURRENCY - len(running)
        if (
            free > 0
            and not exhausted
            and claimed < MAX_PER_RUN
            and time.monotonic() - started < CLAIM_BUDGET_SECONDS
        ):
            busy = Counter(row.endpoint_id for row in running.values())
            rows = await claim(database, min(free, MAX_PER_RUN - claimed), busy)
            claimed += len(rows)
            exhausted = not rows
            for row in rows:
                running[asyncio.create_task(_deliver(settings, database, email, row))] = row
        if not running:
            break
        finished, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
        for task in finished:
            row = running.pop(task)
            if task.exception() is not None:
                # The lease makes the row due again; never log the payload or the secret.
                logger.error(
                    "webhook delivery %s failed: %s", row.id, type(task.exception()).__name__
                )
            elif task.result() is not None:
                totals[task.result()] += 1
        exhausted = False  # a slot or an endpoint's share was freed: look again
    return totals
