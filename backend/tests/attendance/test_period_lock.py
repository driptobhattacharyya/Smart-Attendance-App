"""Payroll period lock: every write path that can change a past day is refused or frozen."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import make_settings

from .helpers import API, assign_office, check_in, check_out, heartbeat, make_office
from .test_requests_reports import CORR, decide, submit

pytestmark = pytest.mark.asyncio
TODAY = datetime.now(UTC).date()  # the test office is UTC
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


async def test_lock_must_be_before_today_in_every_timezone(world, client):
    r = await set_lock(client, world, TODAY + timedelta(days=2))
    assert r.status_code == 400 and err(r) == "lock_in_future"
    r = await set_lock(client, world, TODAY)  # today is still in progress
    assert r.status_code == 400 and err(r) == "lock_in_future"
    assert (await set_lock(client, world, TODAY - timedelta(days=1))).status_code == 200
    # Offices far ahead and far behind: the one furthest behind decides.
    await make_office(client, world, name="Ahead", timezone="Pacific/Kiritimati")
    await make_office(client, world, name="Behind", timezone="Pacific/Pago_Pago")
    behind = datetime.now(ZoneInfo("Pacific/Pago_Pago")).date()
    r = await set_lock(client, world, behind)
    assert r.status_code == 400 and err(r) == "lock_in_future"
    assert r.json()["error"]["details"]["latest_allowed"] == str(behind - timedelta(days=1))
    assert (await set_lock(client, world, behind - timedelta(days=1))).status_code == 200


async def test_an_open_session_on_a_day_to_lock_blocks_the_lock(world, client, clock):
    clock.advance(days=-1)
    assert (await check_in(client, world, "emp1")).status_code == 201  # yesterday, still open
    clock.advance(days=1)
    r = await set_lock(client, world, TODAY - timedelta(days=1))
    assert r.status_code == 409 and err(r) == "open_sessions"
    assert r.json()["error"]["details"]["count"] == 1
    # a lock that stops before the session's day is fine; once it is closed, so is the rest
    assert (await set_lock(client, world, TODAY - timedelta(days=2))).status_code == 200
    assert (await check_out(client, world, "emp1")).status_code == 200
    assert (await set_lock(client, world, TODAY - timedelta(days=1))).status_code == 200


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


async def test_wfh_approval_and_leave_cancel_for_a_locked_day(world, client, owner_conn):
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
    # Both were filed for a day that has since passed (only a past day can be locked).
    await owner_conn.execute(
        "UPDATE requests SET start_date = start_date - 1, end_date = end_date - 1"
    )
    await set_lock(client, world, TODAY - timedelta(days=1))
    r = await decide(client, world, "lead", wfh)
    assert r.status_code == 409 and err(r) == "period_locked"
    cancel = await client.post(f"{API}/requests/{leave}/cancel", headers=world.headers["emp2"])
    assert cancel.status_code == 409  # a past approved leave was never cancellable
    # moving the lock back frees the approval
    await set_lock(client, world, TODAY - timedelta(days=2))
    assert (await decide(client, world, "lead", wfh)).status_code == 200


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
    # The API refuses this lock (open sessions, today not over); set it directly to prove the
    # automatic paths still never store a locked day.
    await owner_conn.execute("UPDATE organizations SET attendance_locked_through = $1", TODAY)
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


async def export_rows(client, world, day: date) -> dict[str, list[str]]:
    r = await client.get(
        f"{API}/reports/export.csv?start={day}&end={day}", headers=world.headers["admin"]
    )
    assert r.status_code == 200, r.text
    lines = r.text.strip().splitlines()
    header = lines[0].split(",")
    rows = [dict(zip(header, line.split(","), strict=True)) for line in lines[1:]]
    return {row["name"]: row for row in rows}


async def test_a_locked_absence_is_stored_and_frozen_in_every_read(world, client, owner_conn):
    lock = TODAY - timedelta(days=1)
    day = lock
    while day.weekday() >= 5:  # a working day under the default weekly off
        day -= timedelta(days=1)
    emp1, emp2 = world.users["emp1"]["id"], world.users["emp2"]["id"]
    # emp1 has been employed for weeks; emp2 joined today (the day is before they existed)
    await owner_conn.execute(
        "UPDATE users SET created_at = now() - interval '20 days' WHERE id = $1::uuid", emp1
    )
    before = await export_rows(client, world, day)
    assert before["Emp1"]["status"] == "absent" and before["Emp2"]["status"] == "absent"

    assert (await set_lock(client, world, lock)).status_code == 200
    stored = await owner_conn.fetch(
        "SELECT user_id, status FROM attendance_days WHERE day = $1", day
    )
    assert {(str(r["user_id"]), r["status"]) for r in stored} == {(emp1, "absent")}

    # a policy taking effect on a locked day is refused; a later one cannot reach back
    policy = {"rules": {"holidays": [str(day), str(lock)]}}
    r = await client.post(
        f"{API}/attendance/policies",
        json={"effective_from": str(lock), **policy},
        headers=world.headers["admin"],
    )
    assert r.status_code == 409 and err(r) == "period_locked"
    r = await client.post(
        f"{API}/attendance/policies",
        json={"effective_from": str(TODAY), **policy},
        headers=world.headers["admin"],
    )
    assert r.status_code == 201
    # the person leaves, and a late event (an offline upload) arrives for the locked day
    r = await client.post(f"{API}/people/{emp1}/disable", headers=world.owner_headers)
    assert r.status_code == 200
    for uid in (emp1, emp2):
        start = datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=9)
        await owner_conn.execute(
            "INSERT INTO attendance_events (org_id, user_id, occurred_at, type, source, day, "
            "payload) VALUES ($1::uuid, $2::uuid, $3, 'interval_added', 'admin', $4, $5::jsonb)",
            world.id,
            uid,
            start,
            day,
            json.dumps(
                {
                    "kind": "work",
                    "start": start.isoformat(),
                    "end": (start + timedelta(hours=8)).isoformat(),
                    "reason": "late",
                }
            ),
        )
    await client.post(
        f"{API}/internal/jobs/recompute", json={"start": str(day), "end": str(day)}, headers=JOB
    )

    after = await export_rows(client, world, day)
    assert after["Emp1"]["status"] == "absent" and after["Emp1"]["worked_minutes"] == "0"
    assert "Emp2" not in after  # no stored row: nothing is computed live for a locked day
    sheet = (
        await client.get(
            f"{API}/reports/timesheet?start={day}&end={day}", headers=world.headers["admin"]
        )
    ).json()
    cell = next(r for r in sheet["rows"] if r["user_id"] == emp2)["cells"][str(day)]
    assert cell["status"] is None
    detail = (
        await client.get(f"{API}/reports/people/{emp1}/days/{day}", headers=world.headers["admin"])
    ).json()
    assert detail["stored"]["status"] == "absent"
    assert detail["calculated"] == detail["stored"]
    assert len(detail["events"]) == 1  # the raw log still shows the late event


async def test_my_days_shows_the_frozen_row_of_a_locked_open_day(world, client, owner_conn):
    day = TODAY - timedelta(days=2)
    assert (await add_interval(client, world, day)).status_code == 201
    assert (await set_lock(client, world, TODAY - timedelta(days=1))).status_code == 200
    await owner_conn.execute(
        "UPDATE attendance_days SET worked_minutes = 123, flags = '[\"missing_check_out\"]' "
        "WHERE day = $1",
        day,
    )
    me = (
        await client.get(
            f"{API}/attendance/me?start={day}&end={day}", headers=world.headers["emp2"]
        )
    ).json()
    assert [(d["day"], d["worked_minutes"]) for d in me["days"]] == [(str(day), 123)]


async def test_export_times_use_the_office_the_row_was_computed_for(world, client):
    day = TODAY - timedelta(days=2)
    assert (await add_interval(client, world, day)).status_code == 201  # 09:00-17:00 UTC
    kolkata = await make_office(client, world, name="Pune", timezone="Asia/Kolkata")
    await assign_office(client, world, "emp2", kolkata)
    row = (await export_rows(client, world, day))["Emp2"]
    assert (row["first_in"], row["last_out"]) == ("09:00", "17:00")


async def test_read_the_lock(world, client):
    url = f"{API}/orgs/current/attendance-lock"
    r = await client.get(url, headers=world.headers["admin"])  # policies.manage
    assert r.status_code == 200 and r.json() == {"locked_through": None}
    await set_lock(client, world, TODAY - timedelta(days=4))
    r = await client.get(url, headers=world.headers["boss"])  # reports.export only
    assert r.status_code == 200 and r.json() == {"locked_through": str(TODAY - timedelta(days=4))}
    assert (await client.get(url, headers=world.headers["emp1"])).status_code == 403


async def test_a_writer_waits_for_a_lock_move_then_sees_it(world, client, owner_conn):
    async with owner_conn.transaction():
        # what set_attendance_lock holds while it materialises and moves the date
        await owner_conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            f"attendance-lock:{world.id}",
        )
        writer = asyncio.create_task(add_interval(client, world, OPEN))
        await asyncio.sleep(1)
        assert not writer.done()  # blocked before it read the lock date
        await owner_conn.execute("UPDATE organizations SET attendance_locked_through = $1", OPEN)
    r = await asyncio.wait_for(writer, 10)
    assert r.status_code == 409 and err(r) == "period_locked"
