"""Payroll period lock: every write path that can change a past day is refused or frozen."""

import json
from datetime import date, timedelta

import pytest

from tests.conftest import make_settings

from .helpers import API, check_in, check_out, heartbeat
from .test_requests_reports import CORR, decide, submit

pytestmark = pytest.mark.asyncio
TODAY = date.today()
LOCKED = TODAY - timedelta(days=5)  # frozen when the lock is TODAY - 3
OPEN = TODAY - timedelta(days=1)
JOB = {"X-Internal-Job-Secret": "job-secret-for-tests"}


@pytest.fixture
def settings(cluster):
    return make_settings(cluster, internal_job_secret="job-secret-for-tests")


def err(r):
    return r.json()["error"]["code"]


async def set_lock(client, world, value, who="admin"):
    return await client.put(
        f"{API}/orgs/current/attendance-lock",
        json={"locked_through": value.isoformat() if value else None},
        headers=world.headers[who],
    )


async def add_interval(client, world, day: date, key="emp2", who="admin"):
    return await client.post(
        f"{API}/attendance/corrections/intervals",
        json={
            "user_id": world.users[key]["id"],
            "start": f"{day}T09:00:00Z",
            "end": f"{day}T17:00:00Z",
            "kind": "work",
            "reason": "outage",
        },
        headers=world.headers[who],
    )


async def test_set_move_back_and_clear_the_lock_with_audit(world, client):
    first = await set_lock(client, world, TODAY - timedelta(days=3))
    assert first.status_code == 200
    assert first.json()["attendance_locked_through"] == str(TODAY - timedelta(days=3))
    got = (await client.get(f"{API}/org", headers=world.owner_headers)).json()
    assert got["attendance_locked_through"] == str(TODAY - timedelta(days=3))
    assert (await set_lock(client, world, TODAY - timedelta(days=10))).status_code == 200
    assert (await set_lock(client, world, None)).json()["attendance_locked_through"] is None
    # unchanged value writes no audit row; a manager without policies.manage is refused
    assert (await set_lock(client, world, None)).status_code == 200
    assert (await set_lock(client, world, TODAY, who="boss")).status_code == 403
    items = (
        await client.get(f"{API}/audit?action=attendance.lock_moved", headers=world.owner_headers)
    ).json()["items"]
    moves = {(i["before"]["locked_through"], i["after"]["locked_through"]) for i in items}
    d3, d10 = str(TODAY - timedelta(days=3)), str(TODAY - timedelta(days=10))
    assert len(items) == 3 and moves == {(None, d3), (d3, d10), (d10, None)}


async def test_lock_in_the_future_is_refused_today_is_allowed(world, client):
    r = await set_lock(client, world, TODAY + timedelta(days=2))
    assert r.status_code == 400 and err(r) == "lock_in_future"
    assert (await set_lock(client, world, TODAY)).status_code == 200


async def test_corrections_and_voids_on_a_locked_day_are_refused(world, client, owner_conn):
    kept = await add_interval(client, world, LOCKED)  # event exists before the lock
    assert kept.status_code == 201
    open_event = await add_interval(client, world, OPEN)
    await set_lock(client, world, TODAY - timedelta(days=3))
    r = await add_interval(client, world, LOCKED)
    assert r.status_code == 409 and err(r) == "period_locked"
    assert r.json()["error"]["details"]["locked_through"] == str(TODAY - timedelta(days=3))
    r = await client.post(
        f"{API}/attendance/corrections/void",
        json={"event_id": kept.json()["id"], "reason": "mistake"},
        headers=world.headers["admin"],
    )
    assert r.status_code == 409 and err(r) == "period_locked"
    # unlocked days still work, and the locked day's event count did not change
    assert (await add_interval(client, world, OPEN)).status_code == 201
    r = await client.post(
        f"{API}/attendance/corrections/void",
        json={"event_id": open_event.json()["id"], "reason": "mistake"},
        headers=world.headers["admin"],
    )
    assert r.status_code == 201
    count = await owner_conn.fetchval(
        "SELECT count(*) FROM attendance_events WHERE day = $1", LOCKED
    )
    assert count == 1


async def test_requests_for_a_locked_day(world, client, owner_conn):
    # a correction request filed before the lock, approved after it, is refused; rejecting is not
    pending = (await submit(client, world, "emp1", start_date=str(LOCKED), **CORR)).json()["id"]
    pending2 = (await submit(client, world, "emp2", start_date=str(OPEN), **CORR)).json()["id"]
    leave = (
        await submit(
            client,
            world,
            "emp1",
            kind="leave",
            start_date=str(LOCKED - timedelta(days=1)),
            end_date=str(OPEN),
            reason="trip",
        )
    ).json()["id"]
    await set_lock(client, world, TODAY - timedelta(days=3))
    # creating one for a locked day is refused the same way
    r = await submit(client, world, "emp2", start_date=str(LOCKED), **CORR)
    assert r.status_code == 409 and err(r) == "period_locked"
    r = await submit(
        client,
        world,
        "emp2",
        kind="leave",
        start_date=str(LOCKED),
        end_date=str(LOCKED),
        reason="family trip",
    )
    assert r.status_code == 409 and err(r) == "period_locked"
    for rid in (pending, leave):
        r = await decide(client, world, "lead", rid)
        assert r.status_code == 409 and err(r) == "period_locked", rid
    assert (await decide(client, world, "lead", pending, "reject")).status_code == 200
    # a request on an unlocked day is fine
    assert (await decide(client, world, "lead", pending2)).status_code == 200
    assert (
        await owner_conn.fetchval("SELECT count(*) FROM attendance_days WHERE day = $1", LOCKED)
        == 0
    )


async def test_wfh_approval_and_leave_cancel_for_a_locked_day(world, client):
    await client.patch(f"{API}/org", json={"modules": {"wfh": True}}, headers=world.owner_headers)
    wfh = (
        await submit(client, world, "emp1", kind="wfh", start_date=str(TODAY), reason="plumber")
    ).json()["id"]
    leave = (
        await submit(
            client,
            world,
            "emp2",
            kind="leave",
            start_date=str(TODAY),
            end_date=str(TODAY),
            reason="family trip",
        )
    ).json()["id"]
    assert (await decide(client, world, "lead", leave)).status_code == 200
    await set_lock(client, world, TODAY)
    r = await decide(client, world, "lead", wfh)
    assert r.status_code == 409 and err(r) == "period_locked"
    cancel = await client.post(f"{API}/requests/{leave}/cancel", headers=world.headers["emp2"])
    assert cancel.status_code == 409 and err(cancel) == "period_locked"
    # moving the lock back frees both
    await set_lock(client, world, TODAY - timedelta(days=1))
    assert (await decide(client, world, "lead", wfh)).status_code == 200
    cancel = await client.post(f"{API}/requests/{leave}/cancel", headers=world.headers["emp2"])
    assert cancel.status_code == 200


async def test_recompute_job_leaves_locked_days_alone(world, client, owner_conn):
    for day in (LOCKED, OPEN):
        assert (await add_interval(client, world, day)).status_code == 201
    await set_lock(client, world, TODAY - timedelta(days=3))
    uid = world.users["emp2"]["id"]
    await owner_conn.execute(
        "UPDATE attendance_days SET worked_minutes = 1 WHERE user_id = $1::uuid", uid
    )
    r = await client.post(
        f"{API}/internal/jobs/recompute",
        json={"start": str(LOCKED), "end": str(OPEN)},
        headers=JOB,
    )
    assert r.status_code == 200
    rows = {
        row["day"]: row["worked_minutes"]
        for row in await owner_conn.fetch(
            "SELECT day, worked_minutes FROM attendance_days WHERE user_id = $1::uuid", uid
        )
    }
    assert rows[LOCKED] == 1  # frozen
    assert rows[OPEN] == 480  # rebuilt from the events
    # once the lock is cleared the same job rebuilds it
    await set_lock(client, world, None)
    await client.post(
        f"{API}/internal/jobs/recompute",
        json={"start": str(LOCKED), "end": str(LOCKED)},
        headers=JOB,
    )
    assert (
        await owner_conn.fetchval(
            "SELECT worked_minutes FROM attendance_days WHERE user_id = $1::uuid AND day = $2",
            uid,
            LOCKED,
        )
        == 480
    )


async def test_automatic_and_manual_check_out_close_the_session_but_not_the_locked_row(
    world, client, clock, owner_conn
):
    await check_in(client, world, "emp1")
    await check_in(client, world, "emp2")
    await set_lock(client, world, TODAY)  # today is frozen (the lock may be today)
    sql = "SELECT computed_at, flags FROM attendance_days WHERE user_id = $1::uuid"
    before = {k: await owner_conn.fetchrow(sql, world.users[k]["id"]) for k in ("emp1", "emp2")}
    assert (await check_out(client, world, "emp2")).status_code == 200
    clock.advance(minutes=20)
    r = await client.post(f"{API}/internal/jobs/close-stale-sessions", headers=JOB)
    assert r.json()["closed"] == 1
    kinds = await owner_conn.fetch(
        "SELECT user_id, type FROM attendance_events WHERE type IN ('auto_check_out', 'check_out')"
    )
    assert {(str(k["user_id"]), k["type"]) for k in kinds} == {
        (world.users["emp1"]["id"], "auto_check_out"),
        (world.users["emp2"]["id"], "check_out"),
    }
    for key in ("emp1", "emp2"):
        after = await owner_conn.fetchrow(sql, world.users[key]["id"])
        assert after["computed_at"] == before[key]["computed_at"], key
        assert json.loads(after["flags"]) == json.loads(before[key]["flags"]), key
    # the session is closed: the user can check in again (a new session, a new event)
    assert (await heartbeat(client, world, "emp1")).status_code == 409
