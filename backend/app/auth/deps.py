"""The authenticated request context: one tenant transaction + the principal behind it."""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit.service import write_audit
from ..core.config import Settings
from ..core.db import Database
from ..core.email import Outbox
from ..core.errors import forbidden, unauthorized
from ..core.security import AccessClaims, PasswordHasher, decode_access_token
from ..integrations.keys_system import API_KEY_PREFIX, invalid_api_key, resolve_api_key
from ..integrations.models import ApiKey, live_key
from ..origin_auth import ORIGIN_VERIFIED
from ..people.models import User
from ..tenancy.models import Organization, Role
from .models import AuthSession, Consent

bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    """A signed-in user, or (``kind == "api_key"``) an API key: then ``user_id`` and
    ``session_id`` are the key's id, ``name`` is the key's name and ``role_key``/``email`` are
    empty. Only routes that opt in with ``require_permission(..., api_key=True)`` ever see one."""

    user_id: uuid.UUID
    org_id: uuid.UUID
    role_key: str
    permissions: frozenset[str]
    session_id: uuid.UUID
    name: str
    email: str
    kind: str = "user"


@dataclass
class Ctx:
    """What services receive: the open tenant session (``SET LOCAL app.org_id`` already run),
    the caller, and request metadata for the audit trail."""

    db: AsyncSession
    principal: Principal
    org: Organization
    settings: Settings
    hasher: PasswordHasher
    ip: str | None = None
    user_agent: str | None = None
    outbox: Outbox = field(default_factory=Outbox)
    # ``database`` lets a service write something that must survive the request's rollback (an
    # audit row for a rejected attempt); ``state`` is ``app.state`` (face provider, integrity
    # verifier). Both are None for contexts built by scripts.
    database: Database | None = None
    state: Any = None

    @property
    def org_id(self) -> uuid.UUID:
        return self.principal.org_id

    @property
    def user_id(self) -> uuid.UUID:
        return self.principal.user_id

    def has(self, permission: str) -> bool:
        return permission in self.principal.permissions

    def require(self, permission: str) -> None:
        if not self.has(permission):
            raise forbidden("You do not have permission to do this", "forbidden")

    async def audit(
        self,
        action: str,
        target_type: str | None = None,
        target_id: Any = None,
        before: Any = None,
        after: Any = None,
    ) -> None:
        await write_audit(
            self.db,
            org_id=self.org_id,
            actor_user_id=self.user_id,
            actor_kind=self.principal.kind,
            action=action,
            target_type=target_type,
            target_id=target_id,
            before=before,
            after=after,
            ip=self.ip,
            user_agent=self.user_agent,
        )


def client_ip(request: Request) -> str | None:
    """The caller's address. Behind the Cloudflare proxy the socket peer is the proxy, so the
    proxy's ``CF-Connecting-IP`` is used, but only on a request that passed origin auth (the
    middleware sets the flag); a direct caller can write any header it likes.
    Without it the fallback is the socket peer, which in the Lambda image (uvicorn with
    ``--forwarded-allow-ips "*"``) is the leftmost ``X-Forwarded-For`` entry and so
    caller-chosen; only mandatory origin auth makes that moot."""
    if request.scope.get("state", {}).get(ORIGIN_VERIFIED):
        try:
            return str(ipaddress.ip_address(request.headers.get("cf-connecting-ip", "").strip()))
        except ValueError:
            pass
    return request.client.host if request.client else None


async def _user_principal(
    session: AsyncSession, claims: AccessClaims
) -> tuple[Principal, Organization]:
    row = (
        await session.execute(
            select(User, Role.permissions, Organization)
            .join(Role, (Role.org_id == User.org_id) & (Role.key == User.role_key))
            .join(Organization, Organization.id == User.org_id)
            .where(User.id == claims.user_id)
        )
    ).first()
    if row is None:
        raise unauthorized("Invalid or expired token", "invalid_token")
    user, permissions, org = row
    if user.status != "active":
        raise unauthorized("Account is not active", "account_inactive")
    if org.status != "active":
        raise forbidden("This organization is suspended", "org_suspended")
    live = (
        await session.execute(
            select(AuthSession.id).where(
                AuthSession.family_id == claims.session_id,
                AuthSession.user_id == user.id,
                AuthSession.replaced_by.is_(None),
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > func.now(),
            )
        )
    ).first()
    if live is None:
        raise unauthorized("Session ended", "session_revoked")
    principal = Principal(
        user_id=user.id,
        org_id=user.org_id,
        role_key=user.role_key,
        permissions=frozenset(permissions),
        session_id=claims.session_id,
        name=user.name,
        email=user.email,
    )
    return principal, org


async def _key_principal(
    session: AsyncSession, key_id: uuid.UUID
) -> tuple[Principal, Organization]:
    """Re-read the key under row level security: it must be live and in this organization."""
    row = (
        await session.execute(
            select(ApiKey, Organization)
            .join(Organization, Organization.id == ApiKey.org_id)
            .where(ApiKey.id == key_id, live_key())
        )
    ).first()
    if row is None:
        raise invalid_api_key()
    key, org = row
    if org.status != "active":
        raise forbidden("This organization is suspended", "org_suspended")
    principal = Principal(
        user_id=key.id,
        org_id=key.org_id,
        role_key="",
        permissions=frozenset(key.permissions),
        session_id=key.id,
        name=key.name,
        email="",
        kind="api_key",
    )
    return principal, org


async def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> AsyncIterator[Ctx]:
    """Authenticate a user (JWT) or an API key (``atk_...``), open the tenant transaction, hand
    over a ``Ctx``.

    Routes never depend on this directly: ``CurrentCtx`` (users only) and
    ``rbac.deps.require_permission(..., api_key=True)`` (users and keys) wrap it. The transaction
    commits (or rolls back) before the response is sent, so a failed commit is a 500, never a
    lost write. Permissions are read from the database on every request; nothing is cached.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized()
    settings: Settings = request.app.state.settings
    database: Database = request.app.state.db
    token = credentials.credentials
    is_key = token.startswith(API_KEY_PREFIX)
    if is_key:
        key_id, org_id = await resolve_api_key(database, token, client_ip(request))
    else:
        claims = decode_access_token(settings, token)
        org_id = claims.org_id

    async with database.tenant_session(org_id) as session:
        if is_key:
            principal, org = await _key_principal(session, key_id)
        else:
            principal, org = await _user_principal(session, claims)
        ctx = Ctx(
            db=session,
            principal=principal,
            org=org,
            settings=settings,
            hasher=request.app.state.hasher,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
            database=database,
            state=request.app.state,
        )
        yield ctx
    # The transaction has committed here. Only now do queued emails go out.
    await ctx.outbox.flush(request.app.state.email)


AnyCtx = Annotated[Ctx, Depends(authenticate, scope="function")]
"""Users *and* API keys. Only for ``rbac.deps``; a route that takes it accepts keys."""


async def get_ctx(ctx: AnyCtx) -> Ctx:
    """The default for every route: API keys are refused, so a new route is user-only unless it
    opts in explicitly (``require_permission(..., api_key=True)``)."""
    if ctx.principal.kind != "user":
        raise forbidden("This endpoint is only available to signed-in users", "user_required")
    return ctx


CurrentCtx = Annotated[Ctx, Depends(get_ctx, scope="function")]


async def consent_required_for(
    session: AsyncSession, org: Organization, user_id: uuid.UUID
) -> bool:
    found = (
        await session.execute(
            select(Consent.id).where(
                Consent.user_id == user_id,
                Consent.version >= org.consent_version,
                Consent.withdrawn_at.is_(None),
            )
        )
    ).first()
    return found is None


async def require_consent(ctx: CurrentCtx) -> Ctx:
    """Attendance and face endpoints (steps 2 and 3) depend on this."""
    if await consent_required_for(ctx.db, ctx.org, ctx.user_id):
        raise forbidden(
            "You must accept the current consent text first",
            "consent_required",
            version=ctx.org.consent_version,
        )
    return ctx
