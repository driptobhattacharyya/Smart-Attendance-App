"""API keys (docs/integration-v1.md section 2): management, authentication, tenant isolation, the
closed permission set, and the default-deny rule that keeps keys off user-only routes."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.routing import APIRoute, iter_route_contexts

from app.auth.deps import authenticate, get_ctx
from app.rbac.permissions import API_KEY_PERMISSIONS

from .attendance.helpers import check_in, make_office, ready

API = "/api/v1"
JOB = {"X-Internal-Job-Secret": "job-secret-for-tests"}

# Every route an API key may call. Adding one is a security decision: audit the code path for
# ``ctx.user_id`` / "the caller's own record" first (see rbac.deps), then list it here.
KEY_ROUTES = {
    ("GET", "/api/v1/org"),
    ("GET", "/api/v1/people"),
    ("POST", "/api/v1/people"),
    ("PUT", "/api/v1/people/bulk"),
    ("PATCH", "/api/v1/people/{user_id}"),
    ("POST", "/api/v1/people/{user_id}/disable"),
    ("POST", "/api/v1/people/{user_id}/enable"),
    ("POST", "/api/v1/departments"),
    ("PATCH", "/api/v1/departments/{department_id}"),
    ("DELETE", "/api/v1/departments/{department_id}"),
    ("GET", "/api/v1/reports/dashboard"),
    ("GET", "/api/v1/reports/timesheet"),
    ("GET", "/api/v1/reports/export.csv"),
}

# Routes with no request context at all (public, refresh-token, device-token or job-secret auth).
# A new one must be added here on purpose, so nobody grows a second way to authenticate unseen.
NO_CTX_ROUTES = {
    ("GET", "/api/v1/health"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/auth/logout"),
    ("POST", "/api/v1/auth/password/forgot"),
    ("POST", "/api/v1/auth/password/reset"),
    ("POST", "/api/v1/auth/invite/accept"),
    ("POST", "/api/v1/orgs/signup"),
    ("POST", "/api/v1/desk/pair"),
    ("POST", "/api/v1/desk/heartbeat"),
    ("POST", "/api/v1/internal/jobs/close-stale-sessions"),
    ("POST", "/api/v1/internal/jobs/retention"),
    ("POST", "/api/v1/internal/jobs/recompute"),
    ("POST", "/api/v1/internal/jobs/deliver-webhooks"),
}


async def make_key(org, client, permissions=API_KEY_PERMISSIONS, **extra) -> dict:
    r = await client.post(
        f"{API}/integrations/api-keys",
        json={"name": "HRMS", "permissions": list(permissions), **extra},
        headers=org.owner_headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def auth(key_or_token) -> dict[str, str]:
    token = key_or_token if isinstance(key_or_token, str) else key_or_token["token"]
    return {"Authorization": f"Bearer {token}"}


def error_code(r) -> str:
    return r.json()["error"]["code"]


# ------------------------------------------------------------------------------ management


async def test_create_list_revoke_and_token_shown_once(org, client, owner_conn):
    key = await make_key(org, client, ["reports.export", "people.manage", "people.manage"])
    token = key["token"]
    assert re.fullmatch(r"atk_[A-Za-z0-9_-]{43}", token)
    assert key["prefix"] == token[:12]
    assert key["permissions"] == ["people.manage", "reports.export"]  # deduplicated, sorted
    assert key["created_by"] == org.users["owner"]["id"]
    assert key["last_used_at"] is None and key["revoked_at"] is None

    listed = await client.get(f"{API}/integrations/api-keys", headers=org.owner_headers)
    assert listed.status_code == 200
    assert [k["id"] for k in listed.json()["items"]] == [key["id"]]
    assert "token" not in listed.json()["items"][0]
    assert token not in listed.text and token[12:] not in listed.text

    # Only the hash is stored.
    row = await owner_conn.fetchrow("SELECT * FROM api_keys WHERE id = $1::uuid", key["id"])
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token[12:] not in str(dict(row))

    assert (await client.get(f"{API}/people", headers=auth(key))).status_code == 200

    r = await client.delete(f"{API}/integrations/api-keys/{key['id']}", headers=org.owner_headers)
    assert r.status_code == 204
    r = await client.get(f"{API}/people", headers=auth(key))
    assert r.status_code == 401 and error_code(r) == "invalid_api_key"
    listed = (await client.get(f"{API}/integrations/api-keys", headers=org.owner_headers)).json()
    assert listed["items"][0]["revoked_at"] is not None  # the row is kept
    r = await client.delete(f"{API}/integrations/api-keys/{key['id']}", headers=org.owner_headers)
    assert r.status_code == 204  # revoking twice is harmless
    r = await client.delete(
        f"{API}/integrations/api-keys/{uuid.uuid4()}", headers=org.owner_headers
    )
    assert r.status_code == 404

    actions = await owner_conn.fetch(
        "SELECT action, actor_kind, actor_user_id FROM audit_log "
        "WHERE target_type = 'api_key' ORDER BY at"
    )
    assert [a["action"] for a in actions] == ["api_key.create", "api_key.revoke"]
    assert {(a["actor_kind"], str(a["actor_user_id"])) for a in actions} == {
        ("user", org.users["owner"]["id"])
    }


async def test_creation_rejects_anything_outside_the_closed_permission_set(
    team_org, client, owner_conn
):
    h = team_org.owner_headers
    url = f"{API}/integrations/api-keys"
    for bad in (
        ["org.manage"],
        ["attendance.self"],
        ["attendance.view.team"],
        ["people.view.team"],
        ["audit.view"],
        ["people.manage", "requests.approve.org"],
        ["nonsense"],
        [],
    ):
        r = await client.post(url, json={"name": "K", "permissions": bad}, headers=h)
        assert r.status_code == 422 and error_code(r) == "validation_error", bad
    for body in (
        {"name": "  ", "permissions": ["people.manage"]},
        {"name": "K", "permissions": ["people.manage"], "expires_at": "2030-01-01T00:00:00"},
    ):
        r = await client.post(url, json=body, headers=h)
        assert r.status_code == 422, body  # blank name; naive datetime
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    r = await client.post(
        url, json={"name": "K", "permissions": ["people.manage"], "expires_at": past}, headers=h
    )
    assert r.status_code == 400 and error_code(r) == "invalid_expiry"
    assert await owner_conn.fetchval("SELECT count(*) FROM api_keys") == 0

    # The database refuses it too, whatever the application does.
    with pytest.raises(Exception, match="api_keys_permissions_check"):
        await owner_conn.execute(
            "INSERT INTO api_keys (org_id, name, prefix, token_hash, permissions, created_by) "
            "VALUES ($1::uuid, 'x', 'atk_x', 'h', ARRAY['org.manage'], $2::uuid)",
            team_org.id,
            team_org.users["owner"]["id"],
        )

    # Only org.manage holders manage keys; nobody grants what they do not hold.
    r = await client.post(
        url, json={"name": "K", "permissions": ["people.manage"]}, headers=team_org.headers["admin"]
    )
    assert r.status_code == 403 and error_code(r) == "forbidden"
    assert (await client.get(url, headers=team_org.headers["admin"])).status_code == 403
    await owner_conn.execute(
        "UPDATE roles SET permissions = array_remove(permissions, 'people.manage') "
        "WHERE key = 'owner'"
    )
    r = await client.post(url, json={"name": "K", "permissions": ["people.manage"]}, headers=h)
    assert r.status_code == 403 and error_code(r) == "forbidden"


# --------------------------------------------------------------------------- authentication


async def test_revoked_expired_unknown_and_malformed_keys_are_401(org, client, owner_conn):
    good = await make_key(org, client)
    expired = await make_key(
        org, client, expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat()
    )
    assert (await client.get(f"{API}/people", headers=auth(expired))).status_code == 200
    await owner_conn.execute(
        "UPDATE api_keys SET expires_at = now() - interval '1 second' WHERE id = $1::uuid",
        expired["id"],
    )
    revoked = await make_key(org, client)
    await client.delete(f"{API}/integrations/api-keys/{revoked['id']}", headers=org.owner_headers)

    tampered = good["token"][:-1] + ("A" if good["token"][-1] != "A" else "B")
    answers = []
    for token in (
        expired["token"],
        revoked["token"],
        tampered,
        "atk_" + "A" * 43,
        "atk_short",
        "atk_",
    ):
        r = await client.get(f"{API}/people", headers=auth(token))
        assert r.status_code == 401, token
        answers.append((r.json(), r.headers["www-authenticate"]))
    # Revoked, expired and unknown cannot be told apart.
    assert all(a == answers[0] for a in answers)
    assert answers[0][0]["error"]["code"] == "invalid_api_key"

    r = await client.get(f"{API}/people", headers=auth("xtk_" + good["token"][4:]))
    assert r.status_code == 401 and error_code(r) == "invalid_token"  # not a key: JWT path
    assert (await client.get(f"{API}/people", headers=auth(good))).status_code == 200


async def test_a_suspended_organization_refuses_its_keys(org, client, owner_conn):
    key = await make_key(org, client)
    await owner_conn.execute("UPDATE organizations SET status = 'suspended'")
    r = await client.get(f"{API}/people", headers=auth(key))
    assert r.status_code == 403 and error_code(r) == "org_suspended"


async def test_a_key_sees_only_its_own_organization(make_org, client, owner_conn):
    a, b = await make_org("Alpha"), await make_org("Beta")
    amy = await a.add_user("amy", external_id="HR-1")
    bob = await b.add_user("bob", external_id="HR-1")
    await owner_conn.execute("UPDATE users SET created_at = now() - interval '30 days'")
    key = await make_key(a, client)
    h = auth(key)

    people = (await client.get(f"{API}/people", headers=h)).json()["items"]
    assert {p["id"] for p in people} == {a.users["owner"]["id"], amy["id"]}
    found = (await client.get(f"{API}/people?external_id=HR-1", headers=h)).json()["items"]
    assert [p["id"] for p in found] == [amy["id"]]
    assert (await client.get(f"{API}/org", headers=h)).json()["id"] == a.id

    # Org B's rows are invisible, so writes to them are 404 and change nothing.
    r = await client.patch(f"{API}/people/{bob['id']}", json={"name": "Hacked"}, headers=h)
    assert r.status_code == 404
    assert (await client.post(f"{API}/people/{bob['id']}/disable", headers=h)).status_code == 404
    bob_now = (await client.get(f"{API}/people/{bob['id']}", headers=b.owner_headers)).json()
    assert bob_now["name"] == "Bob" and bob_now["status"] == "active"

    day = (datetime.now(UTC) - timedelta(days=3)).date().isoformat()
    sheet = (await client.get(f"{API}/reports/timesheet?start={day}&end={day}", headers=h)).json()
    assert {row["user_id"] for row in sheet["rows"]} <= {a.users["owner"]["id"], amy["id"]}
    assert amy["id"] in {row["user_id"] for row in sheet["rows"]}
    csv = await client.get(f"{API}/reports/export.csv?start={day}&end={day}", headers=h)
    assert csv.status_code == 200 and "Amy" in csv.text and "Bob" not in csv.text


async def test_a_key_is_limited_to_its_own_permissions(org, client):
    reader = auth(await make_key(org, client, ["integrations.read"]))
    assert (await client.get(f"{API}/org", headers=reader)).status_code == 200
    for method, path in (("GET", "/people"), ("POST", "/departments")):
        r = await client.request(method, API + path, json={"name": "D"}, headers=reader)
        assert r.status_code == 403 and error_code(r) == "forbidden", path

    people = auth(await make_key(org, client, ["people.manage"]))
    for path in ("/org", "/reports/dashboard"):
        r = await client.get(API + path, headers=people)
        assert r.status_code == 403 and error_code(r) == "forbidden", path

    # reports.export alone has no attendance scope to export from.
    exporter = auth(await make_key(org, client, ["reports.export"]))
    r = await client.get(
        f"{API}/reports/export.csv?start=2026-01-01&end=2026-01-02", headers=exporter
    )
    assert r.status_code == 403


async def test_user_only_routes_refuse_keys(org, client):
    h = auth(await make_key(org, client))
    for method, path in (
        ("GET", "/people/me"),
        ("GET", f"/people/{org.users['owner']['id']}"),
        ("GET", "/auth/sessions"),
        ("GET", "/integrations/api-keys"),
        ("POST", "/integrations/api-keys"),
        ("DELETE", f"/integrations/api-keys/{uuid.uuid4()}"),
        ("PATCH", "/org"),
        ("GET", "/reports/presence"),  # live monitoring data stays with people
    ):
        r = await client.request(
            method, API + path, json={"name": "K", "permissions": ["people.manage"]}, headers=h
        )
        assert r.status_code == 403 and error_code(r) == "user_required", (method, path)


def _key_reachable(dependant, parent=None) -> tuple[bool, bool]:
    """(uses a request context, reaches it other than through the user-only ``get_ctx``)."""
    uses = reaches = False
    for sub in dependant.dependencies:
        if sub.call is authenticate:
            uses = True
            reaches = reaches or parent is not get_ctx
        u, r = _key_reachable(sub, sub.call)
        uses, reaches = uses or u, reaches or r
    return uses, reaches


async def test_every_route_not_opted_in_refuses_keys(app, org, client):
    """Walks the live route table: new routes are covered without editing this test."""
    ctx_routes, key_routes, no_ctx = set(), set(), set()
    for route in iter_route_contexts(app.routes):
        if not isinstance(route.original_route, APIRoute):
            continue
        uses, reaches = _key_reachable(route.dependant)
        for method in route.methods:
            entry = (method, route.path)
            (ctx_routes if uses else no_ctx).add(entry)
            if reaches:
                key_routes.add(entry)
    assert key_routes == KEY_ROUTES
    assert no_ctx == NO_CTX_ROUTES
    assert len(ctx_routes) > len(KEY_ROUTES)

    h = auth(await make_key(org, client))
    for method, path in sorted(ctx_routes):
        url = re.sub(r"\{day\}", "2026-01-05", path)
        url = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), url)
        r = await client.request(method, url, headers=h)
        if (method, path) in KEY_ROUTES:
            assert r.status_code != 401, (method, path, r.text)
            assert r.status_code != 403 or error_code(r) != "user_required", (method, path)
        else:
            assert r.status_code == 403, (method, path, r.status_code, r.text)
            assert error_code(r) == "user_required", (method, path)


# -------------------------------------------------------------------- what a key writes


async def test_changes_made_with_a_key_are_attributed_to_the_key(org, client, owner_conn):
    key = await make_key(org, client)
    h = auth(key)
    await org.add_user("emp")
    office = await make_office(client, org)
    await ready(client, org, "emp", office)
    assert (await check_in(client, org, "emp")).status_code == 201

    created = await client.post(
        f"{API}/people", json={"name": "New", "email": "new@example.com"}, headers=h
    )
    assert created.status_code == 201, created.text
    emp = org.users["emp"]["id"]
    assert (await client.patch(f"{API}/people/{emp}", json={"phone": "1"}, headers=h)).is_success
    assert (await client.post(f"{API}/people/{emp}/disable", headers=h)).is_success
    assert (await client.post(f"{API}/people/{emp}/enable", headers=h)).is_success
    dept = await client.post(f"{API}/departments", json={"name": "Ops"}, headers=h)
    assert dept.status_code == 201
    await client.get(f"{API}/reports/export.csv?start=2026-01-01&end=2026-01-01", headers=h)

    rows = await owner_conn.fetch(
        "SELECT action, actor_kind, actor_user_id FROM audit_log "
        "WHERE actor_kind = 'api_key' ORDER BY at"
    )
    assert [r["action"] for r in rows][:5] == [
        "people.create",
        "people.update",
        "people.disable",
        "people.enable",
        "department.create",
    ]
    assert len(rows) >= 6  # plus the export
    assert {str(r["actor_user_id"]) for r in rows} == {key["id"]}

    # Disabling checked the person out; the event names no person as the actor.
    event = await owner_conn.fetchrow(
        "SELECT source, actor_user_id, payload FROM attendance_events "
        "WHERE user_id = $1::uuid AND type = 'check_out'",
        emp,
    )
    assert event["source"] == "system" and event["actor_user_id"] is None


async def test_last_used_at_is_written_at_most_once_a_minute(org, client, owner_conn):
    key = await make_key(org, client)
    used = "SELECT last_used_at FROM api_keys WHERE id = $1::uuid"
    await client.get(f"{API}/org", headers=auth(key))
    first = await owner_conn.fetchval(used, key["id"])
    assert first is not None
    xmin = await owner_conn.fetchval(
        "SELECT xmin::text FROM api_keys WHERE id = $1::uuid", key["id"]
    )
    for _ in range(3):
        await client.get(f"{API}/org", headers=auth(key))
    assert await owner_conn.fetchval(used, key["id"]) == first
    # No new row version either: a fresh key is not rewritten on every request.
    assert (
        await owner_conn.fetchval("SELECT xmin::text FROM api_keys WHERE id = $1::uuid", key["id"])
        == xmin
    )

    await owner_conn.execute(
        "UPDATE api_keys SET last_used_at = now() - interval '61 seconds' WHERE id = $1::uuid",
        key["id"],
    )
    stale = await owner_conn.fetchval(used, key["id"])
    await client.get(f"{API}/org", headers=auth(key))
    assert await owner_conn.fetchval(used, key["id"]) > stale

    # A failed request still counts as use; the touch is not part of its transaction.
    await owner_conn.execute(
        "UPDATE api_keys SET last_used_at = now() - interval '61 seconds' WHERE id = $1::uuid",
        key["id"],
    )
    stale = await owner_conn.fetchval(used, key["id"])
    r = await client.patch(f"{API}/people/{uuid.uuid4()}", json={"name": "X"}, headers=auth(key))
    assert r.status_code == 404
    assert await owner_conn.fetchval(used, key["id"]) > stale


# ------------------------------------------------------------------------------ migration


async def test_migration_gives_existing_owner_roles_integrations_read(
    team_org, cluster, owner_conn
):
    from alembic.config import Config

    from alembic import command

    from .conftest import BACKEND

    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.attributes["url"] = cluster.owner_url
    holders = (
        "SELECT key FROM roles WHERE org_id = $1::uuid "
        "AND 'integrations.read' = ANY (permissions) ORDER BY key"
    )
    assert [r["key"] for r in await owner_conn.fetch(holders, team_org.id)] == ["owner"]
    await asyncio.to_thread(command.downgrade, cfg, "0004")
    assert await owner_conn.fetch(holders, team_org.id) == []
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert [r["key"] for r in await owner_conn.fetch(holders, team_org.id)] == ["owner"]


# ------------------------------------------------------- a key is weaker than any administrator


async def test_a_key_cannot_take_over_or_mint_an_administrator(team_org, client, mailbox):
    h = auth(await make_key(team_org, client))
    attacker = "attacker@evil.example.com"
    admin = team_org.users["admin"]

    # A: create an admin with the attacker's address (the invite would go there).
    r = await client.post(
        f"{API}/people", json={"name": "X", "email": attacker, "role_key": "admin"}, headers=h
    )
    assert r.status_code == 403 and error_code(r) == "role_not_manageable"
    # B: move an admin's address to the attacker, then ask for a reset link.
    r = await client.patch(f"{API}/people/{admin['id']}", json={"email": attacker}, headers=h)
    assert r.status_code == 403 and error_code(r) == "role_not_manageable"
    await client.post(f"{API}/auth/password/forgot", json={"email": attacker})
    # C: promote someone the attacker controls.
    emp = team_org.users["emp1"]["id"]
    r = await client.patch(f"{API}/people/{emp}", json={"role_key": "admin"}, headers=h)
    assert r.status_code == 403 and error_code(r) == "role_not_manageable"
    assert mailbox.to(attacker) == []

    # Nor touch administrators or owners in any other way.
    for target in (admin["id"], team_org.users["owner"]["id"]):
        for action in ("disable", "enable"):
            r = await client.post(f"{API}/people/{target}/{action}", headers=h)
            assert r.status_code == 403 and error_code(r) == "role_not_manageable", action
        r = await client.patch(f"{API}/people/{target}", json={"phone": "1"}, headers=h)
        assert r.status_code == 403
    me = (await client.get(f"{API}/people/{admin['id']}", headers=team_org.owner_headers)).json()
    assert me["email"] == admin["email"] and me["status"] == "active"
    assert (await client.get(f"{API}/people/{emp}", headers=team_org.owner_headers)).json()[
        "role_key"
    ] == "employee"


async def test_a_key_manages_employees_and_managers_judged_by_stored_roles(
    team_org, client, owner_conn
):
    h = auth(await make_key(team_org, client))
    for role in ("employee", "manager"):
        r = await client.post(
            f"{API}/people",
            json={"name": role, "email": f"{role}@new.example.com", "role_key": role},
            headers=h,
        )
        assert r.status_code == 201, r.text
    boss = team_org.users["boss"]["id"]  # a manager
    assert (await client.patch(f"{API}/people/{boss}", json={"phone": "9"}, headers=h)).is_success
    emp = team_org.users["emp1"]["id"]
    r = await client.patch(f"{API}/people/{emp}", json={"role_key": "manager"}, headers=h)
    assert r.status_code == 200, r.text
    assert (await client.post(f"{API}/people/{boss}/disable", headers=h)).is_success
    assert (await client.post(f"{API}/people/{boss}/enable", headers=h)).is_success

    # Custom roles count by what they hold, not by name.
    await owner_conn.execute(
        "INSERT INTO roles (org_id, key, name, permissions) VALUES "
        "($1::uuid, 'auditor', 'Auditor', ARRAY['attendance.self', 'audit.view']), "
        "($1::uuid, 'helper', 'Helper', ARRAY['attendance.self'])",
        team_org.id,
    )
    r = await client.patch(f"{API}/people/{emp}", json={"role_key": "auditor"}, headers=h)
    assert r.status_code == 403 and error_code(r) == "role_not_manageable"
    r = await client.patch(f"{API}/people/{emp}", json={"role_key": "helper"}, headers=h)
    assert r.status_code == 200
    # Strengthening the manager role puts every manager out of a key's reach.
    await owner_conn.execute(
        "UPDATE roles SET permissions = permissions || ARRAY['people.manage'] WHERE key = 'manager'"
    )
    r = await client.patch(f"{API}/people/{boss}", json={"phone": "8"}, headers=h)
    assert r.status_code == 403 and error_code(r) == "role_not_manageable"


async def test_an_email_change_tells_the_old_address_and_kills_its_links(team_org, client, mailbox):
    emp = team_org.users["emp1"]
    old = emp["email"]
    await client.post(f"{API}/auth/password/forgot", json={"email": old})
    reset = re.search(r"Token: (\S+)", mailbox.to(old)[-1].body).group(1)

    r = await client.patch(
        f"{API}/people/{emp['id']}",
        json={"email": "moved@example.com"},
        headers=team_org.owner_headers,
    )
    assert r.status_code == 200, r.text
    notice = mailbox.to(old)[-1]
    assert "e-mail address on your Attendify account was changed" in notice.body
    assert "http" not in notice.body and "Token" not in notice.body
    assert mailbox.to("moved@example.com") == []
    r = await client.post(
        f"{API}/auth/password/reset", json={"token": reset, "new_password": "another-password!"}
    )
    assert r.status_code == 400  # the link mailed to the old address is dead
    # An update that does not change the address sends nothing.
    before = len(mailbox.outbox)
    await client.patch(
        f"{API}/people/{emp['id']}",
        json={"email": "MOVED@example.com"},
        headers=team_org.owner_headers,
    )
    assert len(mailbox.outbox) == before


async def test_keys_are_revoked_when_their_creator_is_disabled_or_demoted(org, client, owner_conn):
    for who in ("first", "second"):
        await org.add_user(who, role="owner")
    keys = {}
    for who in ("first", "second"):
        r = await client.post(
            f"{API}/integrations/api-keys",
            json={"name": who, "permissions": ["people.manage"]},
            headers=org.headers[who],
        )
        keys[who] = r.json()
    other = await make_key(org, client)  # the original owner's: untouched

    h = org.owner_headers
    first, second = org.users["first"]["id"], org.users["second"]["id"]
    assert (await client.post(f"{API}/people/{first}/disable", headers=h)).is_success
    r = await client.patch(f"{API}/people/{second}", json={"role_key": "admin"}, headers=h)
    assert r.status_code == 200, r.text

    for who in ("first", "second"):
        r = await client.get(f"{API}/people", headers=auth(keys[who]))
        assert r.status_code == 401 and error_code(r) == "invalid_api_key", who
    assert (await client.get(f"{API}/people", headers=auth(other))).status_code == 200
    listed = (await client.get(f"{API}/integrations/api-keys", headers=h)).json()["items"]
    revoked = {k["name"] for k in listed if k["revoked_at"]}
    assert revoked == {"first", "second"}
    reasons = await owner_conn.fetch(
        "SELECT target_id, after->>'reason' AS reason FROM audit_log "
        "WHERE action = 'api_key.revoke' ORDER BY at"
    )
    assert [(r["target_id"], r["reason"]) for r in reasons] == [
        (keys["first"]["id"], "creator_disabled"),
        (keys["second"]["id"], "creator_lost_org_manage"),
    ]


async def test_requests_can_revoke_a_key_but_never_rewrite_one(org, client, cluster):
    import asyncpg

    key = await make_key(org, client)
    conn = await asyncpg.connect(cluster.app_url.replace("+asyncpg", ""))
    try:
        for column, value in (
            ("permissions", "ARRAY['people.manage']"),
            ("token_hash", "'x'"),
            ("last_used_at", "now()"),
        ):
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.org_id = '{org.id}'")
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.execute(f"UPDATE api_keys SET {column} = {value}")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL app.org_id = '{org.id}'")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("DELETE FROM api_keys")
    finally:
        await conn.close()
    r = await client.delete(f"{API}/integrations/api-keys/{key['id']}", headers=org.owner_headers)
    assert r.status_code == 204


# ------------------------------------------------------------------------- guessed tokens

BAD = "atk_" + "x" * 43


async def _guess(c, n, ip=None, token=BAD):
    headers = {"Authorization": f"Bearer {token}"}
    if ip:
        headers["CF-Connecting-IP"] = ip
    return [(await c.get(f"{API}/org", headers=headers)).status_code for _ in range(n)]


async def _proxied_client(cluster, monkeypatch, secret="s3cret-value"):
    from app.main import create_app

    from .conftest import make_settings

    monkeypatch.setenv("ORIGIN_SECRET", secret)
    application = create_app(make_settings(cluster))
    return application, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://t"
    )


async def test_over_the_limit_a_valid_key_works_and_a_bad_one_is_refused_unrecorded(
    org, client, owner_conn
):
    key = await make_key(org, client)
    assert await _guess(client, 20) == [401] * 20
    count = "SELECT count(*) FROM auth_attempts WHERE kind = 'api_key'"
    assert await owner_conn.fetchval(count) == 20
    # Over the limit: a bad token (even a wrong-length one) is refused and adds no row.
    for token in (BAD, "atk_short"):
        r = await client.get(f"{API}/org", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 429 and error_code(r) == "rate_limited"
        assert 1 <= int(r.headers["Retry-After"]) <= 900
    assert await owner_conn.fetchval(count) == 20
    # The same address with a valid key still succeeds, and writes nothing.
    assert (await client.get(f"{API}/org", headers=auth(key))).status_code == 200
    assert await owner_conn.fetchval(count) == 20
    # Users' tokens are not limited by this.
    assert (await client.get(f"{API}/org", headers=org.owner_headers)).status_code == 200


async def test_failures_are_recorded_under_the_limit_wrong_length_included(org, client, owner_conn):
    assert await _guess(client, 1, token="atk_short") == [401]
    assert await _guess(client, 1) == [401]
    assert (
        await owner_conn.fetchval("SELECT count(*) FROM auth_attempts WHERE kind = 'api_key'") == 2
    )


async def test_retry_after_is_the_time_until_the_oldest_failure_ages_out(client, owner_conn):
    await owner_conn.execute(
        "INSERT INTO auth_attempts (kind, key, at) VALUES ('api_key', 'ip:127.0.0.1', "
        "now() - interval '10 minutes')"
    )
    await owner_conn.execute(
        "INSERT INTO auth_attempts (kind, key) SELECT 'api_key', 'ip:127.0.0.1' "
        "FROM generate_series(1, 19)"
    )
    r = await client.get(f"{API}/org", headers={"Authorization": f"Bearer {BAD}"})
    assert r.status_code == 429
    assert 280 <= int(r.headers["Retry-After"]) <= 300


async def test_ipv6_failures_are_counted_per_64_network(org, cluster, monkeypatch, owner_conn):
    application, c = await _proxied_client(cluster, monkeypatch)
    async with c:
        proxy = {"X-Origin-Auth": "s3cret-value", "Authorization": f"Bearer {BAD}"}
        for i in range(20):  # a different address in the same /64 each time
            h = {**proxy, "CF-Connecting-IP": f"2001:db8:1:2::{i + 1:x}"}
            assert (await c.get(f"{API}/org", headers=h)).status_code == 401
        h = {**proxy, "CF-Connecting-IP": "2001:db8:1:2:ffff::1"}
        assert (await c.get(f"{API}/org", headers=h)).status_code == 429
        # Another /64 is a different sender.
        h = {**proxy, "CF-Connecting-IP": "2001:db8:1:3::1"}
        assert (await c.get(f"{API}/org", headers=h)).status_code == 401
        rows = await owner_conn.fetch("SELECT key FROM auth_attempts WHERE kind = 'api_key'")
        keys = {r["key"] for r in rows}
        assert keys == {"ip:2001:db8:1:2::/64", "ip:2001:db8:1:3::/64"}
    await application.state.db.dispose()


def test_address_buckets():
    from app.integrations.keys_system import address_bucket as b

    assert b("203.0.113.9") == "ip:203.0.113.9"
    assert b("2001:db8::1") == b("2001:db8::ffff") == "ip:2001:db8::/64"
    assert b("2001:db8:0:1::1") != b("2001:db8::1")
    assert b("::ffff:203.0.113.9") == "ip:203.0.113.9"  # mapped IPv4 is the IPv4 sender
    assert b(None) == "ip:unknown"
    assert b("not an ip") == "ip:not an ip"  # never raises; limited as a literal string
    assert len(b("x" * 1000)) == 300  # the count and the record use the same truncated key


async def test_the_limit_follows_the_proxy_address_and_never_blocks_a_valid_key(
    org, cluster, monkeypatch, owner_conn
):
    application, c = await _proxied_client(cluster, monkeypatch)
    async with c:
        proxy = {"X-Origin-Auth": "s3cret-value"}
        r = await c.post(
            f"{API}/integrations/api-keys",
            json={"name": "HRMS", "permissions": ["people.manage"]},
            headers={**org.owner_headers, **proxy},
        )
        assert r.status_code == 201, r.text
        good = {"Authorization": f"Bearer {r.json()['token']}", **proxy}
        bad = {"Authorization": f"Bearer {BAD}", **proxy}
        for _ in range(20):
            await c.get(f"{API}/org", headers={**bad, "CF-Connecting-IP": "203.0.113.9"})
        r = await c.get(f"{API}/org", headers={**bad, "CF-Connecting-IP": "203.0.113.9"})
        assert r.status_code == 429
        r = await c.get(f"{API}/people", headers={**good, "CF-Connecting-IP": "198.51.100.7"})
        assert r.status_code == 200
        r = await c.get(f"{API}/people", headers={**good, "CF-Connecting-IP": "203.0.113.9"})
        assert r.status_code == 200
        keys = await owner_conn.fetch("SELECT key FROM auth_attempts WHERE kind = 'api_key'")
        assert {k["key"] for k in keys} == {"ip:203.0.113.9"}
    await application.state.db.dispose()


async def test_client_ip_trusts_the_proxy_header_only_after_origin_auth(
    org, cluster, monkeypatch, owner_conn
):
    application, c = await _proxied_client(cluster, monkeypatch)
    async with c:
        proxy = {"X-Origin-Auth": "s3cret-value", "CF-Connecting-IP": "203.0.113.9"}
        r = await c.post(
            f"{API}/auth/login",
            json={"email": "nobody@example.com", "password": "wrong-password-1"},
            headers=proxy,
        )
        assert r.status_code == 401
        # A garbage header from the proxy falls back to the socket address.
        await c.post(
            f"{API}/auth/login",
            json={"email": "nobody@example.com", "password": "wrong-password-1"},
            headers={**proxy, "CF-Connecting-IP": "not-an-ip"},
        )
        keys = {r["key"] for r in await owner_conn.fetch("SELECT key FROM auth_attempts")}
        assert "ip:203.0.113.9" in keys and "ip:127.0.0.1" in keys
    await application.state.db.dispose()

    # No ORIGIN_SECRET configured (or a request that skipped origin auth): the header is ignored.
    application, c = await _proxied_client(cluster, monkeypatch, secret="")
    async with c:
        await _guess(c, 1, ip="203.0.113.77")
        keys = {
            r["key"]
            for r in await owner_conn.fetch("SELECT key FROM auth_attempts WHERE kind = 'api_key'")
        }
        assert keys == {"ip:127.0.0.1"}
    await application.state.db.dispose()


async def test_retention_purges_old_ledger_rows(cluster, owner_conn):
    from app.main import create_app

    from .conftest import make_settings

    application = create_app(
        make_settings(cluster, internal_job_secret=JOB["X-Internal-Job-Secret"])
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://t")
    await owner_conn.execute(
        "INSERT INTO auth_attempts (kind, key, at) VALUES "
        "('api_key', 'ip:1.1.1.1', now() - interval '2 days'), ('api_key', 'ip:1.1.1.1', now())"
    )
    r = await client.post(f"{API}/internal/jobs/retention", headers=JOB)
    assert r.status_code == 200
    assert await owner_conn.fetchval("SELECT count(*) FROM auth_attempts") == 1
    await client.aclose()
    await application.state.db.dispose()
