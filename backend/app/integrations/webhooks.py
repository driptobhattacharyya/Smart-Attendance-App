"""Outgoing webhooks (docs/integration-v1.md section 5): the outbox writer, the URL guard and the
signed HTTP send. Management lives in ``service.py``; the delivery job in ``jobs/webhooks.py``.

``emit`` writes one ``webhook_deliveries`` row per subscribed active endpoint in the caller's
transaction, so a rollback (or a savepoint rollback, as in bulk sync) takes the event with it.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import socket
import ssl
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic_core import to_jsonable_python
from sqlalchemy import any_, insert, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..core import crypto
from ..core.config import Settings
from ..core.errors import bad_request
from ..core.security import new_token, utcnow
from ..people.models import Department, User
from ..places.models import Office
from .models import WebhookDelivery, WebhookEndpoint

EVENT_TYPES = (
    "person.created",
    "person.updated",
    "person.disabled",
    "attendance.checked_in",
    "attendance.checked_out",
    "attendance.day_corrected",
    "request.decided",
    "attendance.period_locked",
)
PING = "ping"
TIMEOUT_SECONDS = 10
RESOLVE_TIMEOUT_SECONDS = 5  # save-time lookup, so a slow DNS server cannot stall the request
MAX_RESPONSE_BYTES = 4096
MAX_ERROR_CHARS = 200
USER_AGENT = "Attendify-Webhooks/1"

Data = dict[str, Any] | Callable[[], Awaitable[dict[str, Any]]]


# ----------------------------------------------------------------------------------- outbox


def envelope(event_id: uuid.UUID, event_type: str, org_id: uuid.UUID, data: dict) -> dict:
    return to_jsonable_python(
        {
            "id": event_id,
            "type": event_type,
            "created_at": utcnow(),
            "org_id": org_id,
            "data": data,
        }
    )


async def queue(
    db: AsyncSession,
    org_id: uuid.UUID,
    endpoint_ids: Iterable[uuid.UUID],
    event_type: str,
    data: dict[str, Any],
) -> None:
    """One delivery row per endpoint, all sharing one event id."""
    event_id = uuid.uuid4()
    payload = envelope(event_id, event_type, org_id, data)
    rows = [
        {
            "id": uuid.uuid4(),
            "org_id": org_id,
            "endpoint_id": endpoint_id,
            "event_id": event_id,
            "event_type": event_type,
            "payload": payload,
        }
        for endpoint_id in endpoint_ids
    ]
    if rows:
        await db.execute(insert(WebhookDelivery), rows)


_SUBSCRIBERS = "webhook_subscribers"


@contextmanager
def cached_subscribers(db: AsyncSession) -> Iterator[None]:
    """Inside the block ``subscribed`` asks the database once per (org, event type), as bulk sync
    does for its many rows. The cache lives in the session's ``info`` and is gone afterwards."""
    db.info[_SUBSCRIBERS] = {}
    try:
        yield
    finally:
        db.info.pop(_SUBSCRIBERS, None)


async def subscribed(db: AsyncSession, org_id: uuid.UUID, event_type: str) -> list[uuid.UUID]:
    cache = db.info.get(_SUBSCRIBERS)
    if cache is not None and (org_id, event_type) in cache:
        return cache[org_id, event_type]
    endpoints = list(
        (
            await db.execute(
                select(WebhookEndpoint.id).where(
                    WebhookEndpoint.org_id == org_id,
                    WebhookEndpoint.active,
                    literal(event_type) == any_(WebhookEndpoint.events),
                )
            )
        ).scalars()
    )
    if cache is not None:
        cache[org_id, event_type] = endpoints
    return endpoints


async def emit(db: AsyncSession, org_id: uuid.UUID, event_type: str, data: Data) -> None:
    """Queue ``event_type`` for every active endpoint of the org subscribed to it. One query when
    nobody listens; ``data`` may be an async builder so its queries run only when someone does."""
    endpoints = await subscribed(db, org_id, event_type)
    if not endpoints:
        return
    await queue(db, org_id, endpoints, event_type, data if isinstance(data, dict) else await data())


# ---------------------------------------------------------------------------------- payloads


async def person_data(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    manager = aliased(User)
    row = (
        await db.execute(
            select(
                User.id,
                User.employee_code,
                User.external_id,
                User.name,
                User.email,
                User.status,
                User.role_key,
                Department.name.label("department"),
                Office.name.label("office"),
                manager.external_id.label("manager_external_id"),
            )
            .outerjoin(Department, Department.id == User.department_id)
            .outerjoin(Office, Office.id == User.office_id)
            .outerjoin(manager, manager.id == User.manager_id)
            .where(User.id == user_id)
        )
    ).one()
    data = dict(row._mapping)
    data["user_id"] = data.pop("id")
    return data


async def _identity(db: AsyncSession, user_id: uuid.UUID) -> dict[str, Any]:
    row = (
        await db.execute(
            select(User.id, User.employee_code, User.external_id, Office.name)
            .outerjoin(Office, Office.id == User.office_id)
            .where(User.id == user_id)
        )
    ).one()
    return {
        "user_id": row[0],
        "employee_code": row[1],
        "external_id": row[2],
        "office": row[3],
    }


def emit_person(db: AsyncSession, org_id: uuid.UUID, event_type: str, user_id: uuid.UUID):
    return emit(db, org_id, event_type, lambda: person_data(db, user_id))


async def emit_attendance_event(
    db: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    type: str,
    day: date,
    at: datetime,
    session_id: uuid.UUID | None,
    reason: str | None,
) -> None:
    """``attendance.checked_in`` / ``checked_out`` for a session start or close event."""
    checked_in = type in ("check_in", "remote_check_in")

    async def build() -> dict[str, Any]:
        data = {**await _identity(db, user_id), "day": day, "at": at, "session_id": session_id}
        if checked_in:
            data["remote"] = type == "remote_check_in"
        else:
            data["automatic"] = type == "auto_check_out"
            data["reason"] = reason
        return data

    event = "attendance.checked_in" if checked_in else "attendance.checked_out"
    await emit(db, org_id, event, build)


async def emit_days_corrected(
    db: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, records: dict, cause: str
) -> None:
    """One ``attendance.day_corrected`` per day, carrying the day's recomputed (stored) totals.
    ``records`` is what ``recompute_days`` returned; ``cause`` is correction | void | request."""
    endpoints = await subscribed(db, org_id, "attendance.day_corrected")
    if not endpoints:
        return
    who = await _identity(db, user_id)
    for day, r in sorted(records.items()):
        data = {
            **who,
            "day": day,
            "cause": cause,
            "status": r.status,
            "first_in": r.first_in,
            "last_out": r.last_out,
            "worked_minutes": r.worked_minutes,
            "away_minutes": r.away_minutes,
            "break_minutes": r.break_minutes,
            "late_minutes": r.late_minutes,
            "early_leave_minutes": r.early_leave_minutes,
            "overtime_minutes": r.overtime_minutes,
            "flags": r.flags,
        }
        await queue(db, org_id, endpoints, "attendance.day_corrected", data)


async def emit_request_decided(db: AsyncSession, org_id: uuid.UUID, request: Any) -> None:
    async def build() -> dict[str, Any]:
        return {
            **await _identity(db, request.user_id),
            "request_id": request.id,
            "kind": request.kind,
            "start_date": request.start_date,
            "end_date": request.end_date,
            "status": request.status,
            "decided_at": request.decided_at,
        }

    await emit(db, org_id, "request.decided", build)


# --------------------------------------------------------------------------------- secrets


def new_secret() -> str:
    return new_token("whsec_")


def secret_aad(endpoint_id: uuid.UUID) -> bytes:
    return b"webhook_endpoint:" + endpoint_id.bytes


def encrypt_secret(settings: Settings, endpoint_id: uuid.UUID, secret: str) -> bytes:
    return crypto.encrypt(settings.data_key_bytes, secret.encode(), secret_aad(endpoint_id))


def decrypt_secret(settings: Settings, endpoint_id: uuid.UUID, blob: bytes) -> str:
    return crypto.decrypt(settings.data_key_bytes, blob, secret_aad(endpoint_id)).decode()


def signature(secret: str, timestamp: int, body: bytes) -> str:
    """``X-Attendify-Signature``: ``t=<unix seconds>,v1=<hex HMAC-SHA256 of "t.body">``."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


# ---------------------------------------------------------------------------- URL guard

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_METADATA = {ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def address_allowed(address: str) -> bool:
    """Only global unicast addresses; IPv6 forms that embed an IPv4 address are judged by it."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None and not address_allowed(str(embedded)):
            return False
    return not (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or ip in _METADATA
        or (ip.version == 4 and ip in _CGNAT)
    )


class BlockedAddress(Exception):
    pass


async def resolve(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to (tests replace this to simulate DNS)."""
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return list(dict.fromkeys(info[4][0] for info in infos))


def _parts(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("bad url")
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


async def vetted_address(url: str, strict: bool) -> str:
    """Resolve the URL's host once and return the address to connect to. With ``strict`` every
    resolved address must be public (one bad record rejects the host)."""
    _, host, port = _parts(url)
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        addresses = await resolve(host, port)
    if not addresses:
        raise BlockedAddress("no address")
    if strict and not all(address_allowed(a) for a in addresses):
        raise BlockedAddress("address not allowed")
    return addresses[0]


def _invalid(message: str):
    return bad_request("invalid_webhook_url", message)


async def validate_url(url: str, settings: Settings) -> str:
    """Checked when an endpoint is saved (and ``vetted_address`` again at every delivery)."""
    url = url.strip()
    try:
        scheme, _, _ = _parts(url)
        parts = urlsplit(url)
    except ValueError as exc:
        raise _invalid("The URL must be an absolute http(s) URL") from exc
    if parts.username is not None or parts.password is not None:
        raise _invalid("The URL must not contain credentials")
    strict = settings.webhook_urls_strict
    if strict and scheme != "https":
        raise _invalid("The URL must use https")
    try:
        async with asyncio.timeout(RESOLVE_TIMEOUT_SECONDS):
            await vetted_address(url, strict)
    except BlockedAddress as exc:
        raise _invalid("The URL's host must resolve only to public addresses") from exc
    except TimeoutError as exc:
        raise _invalid("The URL's host did not resolve in time") from exc
    except OSError as exc:
        if strict:
            raise _invalid("The URL's host does not resolve") from exc
    return url


# ------------------------------------------------------------------------------------ send


def tls_context() -> ssl.SSLContext:
    """Verifies the certificate chain and that it names the URL's host (tests replace this)."""
    return ssl.create_default_context()


def printable(text: str) -> str:
    """Only printable characters: a NUL byte cannot be stored in a text column at all."""
    return "".join(c for c in text if c.isprintable())


async def read_capped(chunks: AsyncIterator[bytes], limit: int = MAX_RESPONSE_BYTES) -> bytes:
    """At most ``limit`` bytes of a response body; the rest is never read."""
    received = b""
    async for chunk in chunks:
        received += chunk
        if len(received) >= limit:
            break
    return received[:limit]


async def send(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    strict: bool,
    timeout: float = TIMEOUT_SECONDS,
) -> tuple[int | None, str | None]:
    """POST ``body`` once; ``(status, error)``. Connects to the address vetted here, never to a
    second resolution of the name (DNS rebinding), while the Host header, TLS SNI and certificate
    check still use the hostname. No redirects, no proxies, 10 s for the whole exchange, and at
    most a few KB of the response are read."""
    try:
        async with asyncio.timeout(timeout):
            address = await vetted_address(url, strict)
            target = httpx.URL(url)
            extensions = {"sni_hostname": target.host} if target.scheme == "https" else {}
            request_headers = {
                **headers,
                "Host": target.netloc.decode("ascii"),
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json",
            }
            async with httpx.AsyncClient(
                verify=tls_context(),
                follow_redirects=False,
                trust_env=False,
                timeout=timeout,
            ) as client:
                async with client.stream(
                    "POST",
                    target.copy_with(host=address),
                    content=body,
                    headers=request_headers,
                    extensions=extensions,
                ) as response:
                    if 200 <= response.status_code < 300:
                        return response.status_code, None
                    received = await read_capped(response.aiter_raw())
                    text = printable(received.decode("utf-8", "replace")).strip()
                    error = f"HTTP {response.status_code}" + (f": {text}" if text else "")
                    return response.status_code, error[:MAX_ERROR_CHARS]
    except BlockedAddress as exc:
        return None, str(exc)
    except TimeoutError:
        return None, "timeout"
    except OSError:
        return None, "DNS lookup failed"
    except httpx.HTTPError as exc:
        return None, f"connection failed ({type(exc).__name__})"
    except Exception as exc:  # still a counted attempt, so a bad row cannot retry forever
        return None, f"delivery error ({type(exc).__name__})"


def encode_body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
