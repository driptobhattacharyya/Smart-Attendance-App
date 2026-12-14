"""Bulk people sync (docs/integration-v1.md section 3)."""

from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import event

from .attendance.helpers import make_office
from .conftest import invite_token
from .test_api_keys import auth, make_key

API = "/api/v1"
URL = f"{API}/people/bulk"


def row(n: int, **extra) -> dict:
    return {"external_id": f"HR-{n}", "name": f"Person {n}", "email": f"p{n}@example.com", **extra}


async def sync(client, headers, rows, **extra):
    r = await client.put(URL, json={"people": rows, **extra}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["results"]


async def audit_count(owner_conn) -> int:
    return await owner_conn.fetchval("SELECT count(*) FROM audit_log")


async def user_by_ext(client, headers, ext: str) -> dict:
    items = (await client.get(f"{API}/people?external_id={ext}", headers=headers)).json()["items"]
    return items[0]


async def test_create_update_and_idempotent_second_call(org, client, mailbox, owner_conn):
    h = org.owner_headers
    rows = [row(1, phone="123"), row(2, employee_code="X-2")]
    res = await sync(client, h, rows)
    assert [r["status"] for r in res] == ["created", "created"]
    assert [r["external_id"] for r in res] == ["HR-1", "HR-2"]
    assert all(r["error"] is None and r["user_id"] for r in res)
    u = await user_by_ext(client, h, "HR-1")
    assert u["status"] == "invited" and u["phone"] == "123" and u["id"] == res[0]["user_id"]
    assert (await user_by_ext(client, h, "HR-2"))["employee_code"] == "X-2"

    # An omitted optional field is left alone; a changed one is updated.
    res = await sync(client, h, [{**row(1), "name": "Renamed"}, row(2, employee_code="X-2")])
    assert [r["status"] for r in res] == ["updated", "unchanged"]
    u = await user_by_ext(client, h, "HR-1")
    assert u["name"] == "Renamed" and u["phone"] == "123"

    again = [{**row(1), "name": "Renamed"}, row(2, employee_code="X-2")]
    before, mails = await audit_count(owner_conn), len(mailbox.outbox)
    res = await sync(client, h, again)
    assert [r["status"] for r in res] == ["unchanged", "unchanged"]
    assert await audit_count(owner_conn) == before and len(mailbox.outbox) == mails


async def test_email_match_stamps_external_id_and_refuses_other_link(org, client):
    h = org.owner_headers
    a = await org.add_user("a")
    b = await org.add_user("b", external_id="OTHER")
    res = await sync(
        client,
        h,
        [
            {"external_id": "HR-A", "name": "A", "email": a["email"].upper()},
            {"external_id": "HR-B", "name": "B", "email": b["email"]},
        ],
    )
    assert res[0]["status"] == "updated" and res[0]["user_id"] == a["id"]
    assert (await user_by_ext(client, h, "HR-A"))["id"] == a["id"]
    assert res[1]["status"] == "error" and res[1]["error"]["code"] == "external_id_conflict"
    assert (await user_by_ext(client, h, "OTHER"))["id"] == b["id"]


async def test_manager_resolved_in_any_order_and_row_errors(org, client, owner_conn):
    h = org.owner_headers
    await make_office(client, org, name="Bengaluru HQ")
    rows = [
        row(1, manager_external_id="HR-2", office="bengaluru hq"),
        row(2, department="Engineering"),
        row(3, office="Nowhere"),
        row(4, manager_external_id="HR-GHOST"),
        row(5, role_key="owner"),
        row(6, department="engineering"),
    ]
    res = await sync(client, h, rows)
    assert [r["status"] for r in res] == [
        "created",
        "created",
        "error",
        "error",
        "error",
        "created",
    ]
    assert [r["error"]["code"] for r in res if r["error"]] == [
        "unknown_office",
        "unknown_manager",
        "role_not_allowed",
    ]
    one, two = await user_by_ext(client, h, "HR-1"), await user_by_ext(client, h, "HR-2")
    assert one["manager_id"] == two["id"] and one["office_id"]
    # Department matched case-insensitively: one department, shared.
    assert two["department_id"] == (await user_by_ext(client, h, "HR-6"))["department_id"]
    assert await owner_conn.fetchval("SELECT count(*) FROM departments") == 1
    # A row failing before its write leaves nothing behind; an unknown manager only skips pass 2.
    for n in (3, 5):
        assert (await client.get(f"{API}/people?external_id=HR-{n}", headers=h)).json()[
            "items"
        ] == []
    assert (await user_by_ext(client, h, "HR-4"))["manager_id"] is None


async def test_active_flag_disables_and_reenables(org, client, owner_conn):
    h = org.owner_headers
    bob = await org.add_user("bob", external_id="HR-9")
    email = bob["email"]
    body = {"external_id": "HR-9", "name": "Bob", "email": email}
    res = await sync(client, h, [{**body, "active": False}])
    assert res[0]["status"] == "updated"
    assert (await user_by_ext(client, h, "HR-9"))["status"] == "disabled"
    r = await client.get(f"{API}/people/me", headers=org.headers["bob"])
    assert r.status_code == 401
    assert (await sync(client, h, [{**body, "active": False}]))[0]["status"] == "unchanged"
    res = await sync(client, h, [{**body, "active": True}])
    assert res[0]["status"] == "updated"
    assert (await user_by_ext(client, h, "HR-9"))["status"] == "active"
    # inactive people who never had an account are not imported
    res = await sync(client, h, [row(1, active=False)])
    assert res[0]["status"] == "unchanged" and res[0]["user_id"] is None
    assert (await client.get(f"{API}/people?external_id=HR-1", headers=h)).json()["items"] == []


async def test_limits_and_validation(org, client):
    h = org.owner_headers
    r = await client.put(URL, json={"people": [row(i) for i in range(201)]}, headers=h)
    assert r.status_code == 422
    r = await client.put(URL, json={"people": [row(1), row(1, name="Dup")]}, headers=h)
    assert r.status_code == 422
    r = await client.put(URL, json={"people": [{"name": "x"}]}, headers=h)
    assert r.status_code == 422
    # 200 is accepted; the plan's employee limit then applies per row.
    res = await sync(client, h, [row(i) for i in range(200)])
    assert len(res) == 200 and res[0]["status"] == "created"
    assert res[-1]["error"]["code"] == "plan_limit_reached"


async def test_key_can_sync_but_not_touch_administrators(team_org, client, mailbox):
    k = auth(await make_key(team_org, client))
    assert (await sync(client, k, [row(1)]))[0]["status"] == "created"
    admin = team_org.users["admin"]
    patch = await client.patch(
        f"{API}/people/{admin['id']}", json={"external_id": "ADM"}, headers=team_org.owner_headers
    )
    assert patch.status_code == 200
    attacker = "attacker@example.com"
    res = await sync(
        client,
        k,
        [
            row(2, role_key="admin"),
            {"external_id": "ADM", "name": "X", "email": attacker},
        ],
        send_invites=True,
    )
    assert [r["status"] for r in res] == ["error", "error"]
    assert {r["error"]["code"] for r in res} == {"role_not_manageable"}
    stored = (
        await client.get(f"{API}/people/{admin['id']}", headers=team_org.owner_headers)
    ).json()
    assert stored["email"] == admin["email"]
    assert mailbox.to(attacker) == [] and mailbox.to("p2@example.com") == []
    # An existing administrator is untouchable even by an identical, unchanged row.
    res = await sync(
        client, k, [{"external_id": "ADM", "name": admin["name"], "email": admin["email"]}]
    )
    assert res[0]["error"]["code"] == "role_not_manageable"


async def test_last_owner_cannot_be_demoted(org, client):
    owner = org.users["owner"]
    res = await sync(
        client,
        org.owner_headers,
        [
            {
                "external_id": "OWN",
                "name": owner["name"],
                "email": owner["email"],
                "role_key": "admin",
            }
        ],
    )
    assert res[0]["status"] == "error" and res[0]["error"]["code"] == "last_owner"
    stored = (await client.get(f"{API}/people/{owner['id']}", headers=org.owner_headers)).json()
    assert stored["role_key"] == "owner"


async def test_send_invites_flag(org, client, mailbox):
    h = org.owner_headers
    await sync(client, h, [row(1), row(2)])
    assert mailbox.to("p1@example.com") == [] and mailbox.to("p2@example.com") == []
    await sync(client, h, [row(3), row(4), row(1)], send_invites=True)
    assert len(mailbox.to("p3@example.com")) == 1 and len(mailbox.to("p4@example.com")) == 1
    assert mailbox.to("p1@example.com") == []  # existing person: no invite


async def test_failed_row_rolls_back_mail_and_department(org, client, mailbox):
    h = org.owner_headers
    owner = org.users["owner"]
    sent = len(mailbox.outbox)
    patch = await client.patch(
        f"{API}/people/{owner['id']}", json={"external_id": "OWN"}, headers=h
    )
    assert patch.status_code == 200
    # The e-mail change queues a notice and the department is created, then the disable fails.
    res = await sync(
        client,
        h,
        [
            {
                "external_id": "OWN",
                "name": owner["name"],
                "email": "new-owner@example.com",
                "department": "Ghost Dept",
                "active": False,
            }
        ],
    )
    assert res[0]["status"] == "error" and res[0]["error"]["code"] == "cannot_disable_self"
    assert len(mailbox.outbox) == sent
    assert (await client.get(f"{API}/departments", headers=h)).json() == []
    stored = (await client.get(f"{API}/people/{owner['id']}", headers=h)).json()
    assert stored["email"] == owner["email"]


async def test_admin_cannot_modify_an_owner(team_org, client, mailbox):
    owner = team_org.users["owner"]
    patch = await client.patch(
        f"{API}/people/{owner['id']}", json={"external_id": "OWN"}, headers=team_org.owner_headers
    )
    assert patch.status_code == 200
    ah = team_org.headers["admin"]
    base = {"external_id": "OWN", "email": owner["email"]}
    res = []
    for extra in (
        {"name": "Renamed"},
        {"name": owner["name"], "email": "evil@example.com"},
        {"name": owner["name"], "active": False},
    ):
        res += await sync(client, ah, [{**base, **extra}])
    assert [r["status"] for r in res] == ["error"] * 3
    stored = (
        await client.get(f"{API}/people/{owner['id']}", headers=team_org.owner_headers)
    ).json()
    assert stored["name"] == owner["name"] and stored["email"] == owner["email"]
    assert stored["status"] == "active" and mailbox.to("evil@example.com") == []


async def test_email_change_notifies_old_address_and_voids_tokens(org, client, mailbox):
    h = org.owner_headers
    r = await client.post(
        f"{API}/people",
        json={"name": "N", "email": "old@example.com", "external_id": "HR-1"},
        headers=h,
    )
    assert r.status_code == 201
    token = invite_token(mailbox, "old@example.com")
    before = len(mailbox.to("old@example.com"))
    res = await sync(client, h, [{"external_id": "HR-1", "name": "N", "email": "new@example.com"}])
    assert res[0]["status"] == "updated"
    assert len(mailbox.to("old@example.com")) == before + 1
    assert "http" not in mailbox.to("old@example.com")[-1].body
    r = await client.post(
        f"{API}/auth/invite/accept", json={"token": token, "password": "Str0ng!Passw0rd"}
    )
    assert r.status_code >= 400


async def test_reenable_sends_no_invite_unless_asked(org, client, mailbox):
    h = org.owner_headers
    r = await client.post(
        f"{API}/people",
        json={"name": "N", "email": "n@example.com", "external_id": "HR-1"},
        headers=h,
    )
    assert r.status_code == 201
    base = {"external_id": "HR-1", "name": "N"}
    await sync(client, h, [{**base, "email": "n@example.com", "active": False}])
    # a key-style attack: change the address while disabled, then re-enable
    res = await sync(client, h, [{**base, "email": "n2@example.com", "active": True}])
    assert res[0]["status"] == "updated"
    assert (await user_by_ext(client, h, "HR-1"))["status"] == "invited"
    assert mailbox.to("n2@example.com") == []
    await sync(client, h, [{**base, "email": "n2@example.com", "active": False}])
    await sync(client, h, [{**base, "email": "n2@example.com", "active": True}], send_invites=True)
    assert len(mailbox.to("n2@example.com")) == 1


async def test_blank_values_are_422(org, client):
    h = org.owner_headers
    for bad in ({"name": "   "}, {"employee_code": " "}, {"department": "  "}, {"office": " "}):
        r = await client.put(URL, json={"people": [{**row(1), **bad}]}, headers=h)
        assert r.status_code == 422, bad


async def test_manager_cycle_is_a_row_error_and_people_are_kept(org, client):
    h = org.owner_headers
    res = await sync(
        client,
        h,
        [row(1, manager_external_id="HR-2"), row(2, manager_external_id="HR-1")],
    )
    assert [r["status"] for r in res] == ["created", "error"]
    assert res[1]["error"]["code"] == "reporting_cycle" and res[1]["user_id"]
    one, two = await user_by_ext(client, h, "HR-1"), await user_by_ext(client, h, "HR-2")
    assert one["manager_id"] == two["id"] and two["manager_id"] is None
    # second identical call: HR-1 unchanged, HR-2 still refused
    res = await sync(
        client, h, [row(1, manager_external_id="HR-2"), row(2, manager_external_id="HR-1")]
    )
    assert [r["status"] for r in res] == ["unchanged", "error"]


async def test_other_organizations_are_invisible(org, make_org, client):
    other = await make_org("Other Co")
    mine = await sync(client, other.owner_headers, [row(1, name="Theirs")])
    assert mine[0]["status"] == "created"
    k = auth(await make_key(org, client))
    res = await sync(client, k, [row(1, name="Mine")])
    assert res[0]["user_id"] != mine[0]["user_id"] or res[0]["status"] == "error"
    theirs = await user_by_ext(client, other.owner_headers, "HR-1")
    assert theirs["name"] == "Theirs" and theirs["id"] == mine[0]["user_id"]


@contextmanager
def statements(app):
    """Every SQL statement the request sessions send while the block runs."""
    seen: list[str] = []

    def record(conn, cursor, statement, *args):
        seen.append(statement)

    engine = app.state.db.app_engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def test_subscribers_are_resolved_once_per_call(org, client, app, owner_conn):
    hook = await client.post(
        f"{API}/integrations/webhooks",
        json={"url": "http://127.0.0.1:9/a", "events": ["person.created", "person.updated"]},
        headers=org.owner_headers,
    )
    assert hook.status_code == 201
    with statements(app) as seen:
        res = await sync(client, org.owner_headers, [row(i) for i in range(20)])
    assert {r["status"] for r in res} == {"created"}
    lookups = [s for s in seen if "FROM webhook_endpoints" in s]
    assert len(lookups) == 1  # one per event type, not one per row
    assert (
        await owner_conn.fetchval(
            "SELECT count(*) FROM webhook_deliveries WHERE event_type = 'person.created'"
        )
        == 20
    )


async def test_bulk_takes_the_payroll_lock_before_the_organization_row(org, client, app):
    """The lock move takes the advisory lock exclusively and then the organization row; bulk
    must take them in the same order or the two can deadlock."""
    bob = await org.add_user("bob", external_id="HR-9")
    body = [row(1), {"external_id": "HR-9", "name": "Bob", "email": bob["email"], "active": False}]
    with statements(app) as seen:
        res = await sync(client, org.owner_headers, body)
    assert [r["status"] for r in res] == ["created", "updated"]
    advisory = next(i for i, s in enumerate(seen) if "pg_advisory_xact_lock_shared" in s)
    org_locks = [i for i, s in enumerate(seen) if "FROM organizations" in s and " FOR " in s]
    assert org_locks and advisory < min(org_locks)
    # A weak row lock: inserts that reference the organization (check-ins, logins) go on.
    assert all("FOR NO KEY UPDATE" in seen[i] for i in org_locks)


async def test_nul_byte_in_bulk_row_is_rejected(org, client):
    h = org.owner_headers
    r = await client.put(URL, json={"people": [row(1, name="Bad\x00")]}, headers=h)
    assert r.status_code == 422, r.text
    r = await client.put(URL, json={"people": [row(1, department="Sa\x00les")]}, headers=h)
    assert r.status_code == 422, r.text
    r = await client.put(URL, json={"people": [row(1, phone="12\x003")]}, headers=h)
    assert r.status_code == 422, r.text
