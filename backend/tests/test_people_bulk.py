"""Bulk people sync (docs/integration-v1.md section 3)."""

from __future__ import annotations

from .attendance.helpers import make_office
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
    # A failed row leaves nothing behind.
    for n in (3, 4, 5):
        assert (await client.get(f"{API}/people?external_id=HR-{n}", headers=h)).json()[
            "items"
        ] == []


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
    # a new person sent inactive is created disabled
    res = await sync(client, h, [row(1, active=False)])
    assert res[0]["status"] == "created"
    assert (await user_by_ext(client, h, "HR-1"))["status"] == "disabled"


async def test_limits_and_validation(org, client):
    h = org.owner_headers
    r = await client.put(URL, json={"people": [row(i) for i in range(501)]}, headers=h)
    assert r.status_code == 422
    r = await client.put(URL, json={"people": [row(1), row(1, name="Dup")]}, headers=h)
    assert r.status_code == 422
    r = await client.put(URL, json={"people": [{"name": "x"}]}, headers=h)
    assert r.status_code == 422
    # 500 is accepted; the plan's employee limit then applies per row.
    res = await sync(client, h, [row(i) for i in range(500)])
    assert len(res) == 500 and res[0]["status"] == "created"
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


async def test_last_owner_cannot_be_disabled(org, client):
    owner = org.users["owner"]
    res = await sync(
        client,
        org.owner_headers,
        [{"external_id": "OWN", "name": owner["name"], "email": owner["email"], "active": False}],
    )
    assert res[0]["status"] == "error"
    assert res[0]["error"]["code"] in {"last_owner", "cannot_disable_self"}
    me = await client.get(f"{API}/people/me", headers=org.owner_headers)
    assert me.status_code == 200


async def test_send_invites_flag(org, client, mailbox):
    h = org.owner_headers
    await sync(client, h, [row(1), row(2)])
    assert mailbox.to("p1@example.com") == [] and mailbox.to("p2@example.com") == []
    await sync(client, h, [row(3), row(4), row(1)], send_invites=True)
    assert len(mailbox.to("p3@example.com")) == 1 and len(mailbox.to("p4@example.com")) == 1
    assert mailbox.to("p1@example.com") == []  # existing person: no invite
