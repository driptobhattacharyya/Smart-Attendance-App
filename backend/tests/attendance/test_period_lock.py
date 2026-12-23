"""Payroll period lock: every write path that can change a past day is refused or frozen."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event

from tests.conftest import make_settings

from .helpers import API, assign_office, check_in, check_out, heartbeat, make_office
from .test_requests_reports import CORR, decide, submit

pytestmark = pytest.mark.asyncio
JOB = {"X-Internal-Job-Secret": "job-secret-for-tests"}


def today() -> date:
    """Today in UTC (the test office's timezone), read when a test runs. The latest lockable day
    is before today in UTC-12, i.e. ``today() - 2`` at any hour."""
    return datetime.now(UTC).date()


def days_ago(n: int) -> date:
    return today() - timedelta(days=n)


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
    TODAY = today()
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
    r = await set_lock(client, world, today() + timedelta(days=2))
    assert r.status_code == 400 and err(r) == "lock_in_future"
    r = await set_lock(client, world, today())  # today is still in progress
    assert r.status_code == 400 and err(r) == "lock_in_future"
    # The day must be over in UTC-12, the last timezone on Earth, whatever the offices are: an
    # office added later far behind UTC (Pago Pago, UTC-11) must not find its today locked.
    await make_office(client, world, name="Ahead", timezone="Pacific/Kiritimati")
    behind_all = datetime.now(ZoneInfo("Etc/GMT+12")).date()
    r = await set_lock(client, world, behind_all)
    assert r.status_code == 400 and err(r) == "lock_in_future"
    assert r.json()["error"]["details"]["latest_allowed"] == str(behind_all - timedelta(days=1))
    assert (await set_lock(client, world, behind_all - timedelta(days=1))).status_code == 200
    await make_office(client, world, name="Behind", timezone="Pacific/Pago_Pago")
    assert datetime.now(ZoneInfo("Pacific/Pago_Pago")).date() > behind_all - timedelta(days=1)


async def test_an_open_session_on_a_day_to_lock_blocks_the_lock(world, client, clock):
    clock.advance(days=-2)
    assert (await check_in(client, world, "emp1")).status_code == 201  # 2 days ago, still open
    clock.advance(days=2)
    r = await set_lock(client, world, days_ago(2))
    assert r.status_code == 409 and err(r) == "open_sessions"
    assert r.json()["error"]["details"]["count"] == 1
    # a lock that stops before the session's day is fine; once it is closed, so is the rest
    assert (await set_lock(client, world, days_ago(3))).status_code == 200
    assert (await check_out(client, world, "emp1")).status_code == 200
    assert (await set_lock(client, world, days_ago(2))).status_code == 200


async def test_corrections_and_voids_on_a_locked_day_are_refused(world, client, owner_conn):
    TODAY, LOCKED, OPEN = today(), days_ago(5), days_ago(1)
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
    TODAY, LOCKED, OPEN = today(), days_ago(5), days_ago(1)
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
    TODAY = today()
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
        "UPDATE requests SET start_date = start_date - 2, end_date = end_date - 2"
    )
    assert (await set_lock(client, world, TODAY - timedelta(days=2))).status_code == 200
    r = await decide(client, world, "lead", wfh)
    assert r.status_code == 409 and err(r) == "period_locked"
    cancel = await client.post(f"{API}/requests/{leave}/cancel", headers=world.headers["emp2"])
    assert cancel.status_code == 409  # a past approved leave was never cancellable
    # moving the lock back frees the approval
    await set_lock(client, world, TODAY - timedelta(days=3))
    assert (await decide(client, world, "lead", wfh)).status_code == 200


async def test_recompute_job_leaves_locked_days_alone(world, client, owner_conn):
    TODAY, LOCKED, OPEN = today(), days_ago(5), days_ago(1)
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
    await owner_conn.execute("UPDATE organizations SET attendance_locked_through = $1", today())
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


def csv_rows(export: str) -> list[dict[str, str]]:
    lines = export.strip().splitlines()
    header = lines[0].split(",")
    return [dict(zip(header, line.split(","), strict=True)) for line in lines[1:]]


def sheet_matches_csv(sheet: dict, export: str) -> set[str]:
    """The timesheet and the CSV hold the same (person, day) rows with the same numbers; returns
    the names that have any."""
    in_csv = {
        (r["name"], r["date"]): (r["status"], int(r["worked_minutes"]), int(r["late_minutes"]))
        for r in csv_rows(export)
    }
    in_sheet = {
        (r["name"], d): (c["status"], c["worked_minutes"], c["late_minutes"])
        for r in sheet["rows"]
        for d, c in r["cells"].items()
        if c["status"] is not None
    }
    assert in_sheet == in_csv
    return {name for name, _ in in_csv}


async def test_a_locked_absence_is_stored_and_frozen_in_every_read(world, client, owner_conn):
    TODAY = today()
    lock = TODAY - timedelta(days=2)
    day = lock
    while day.weekday() >= 5:  # a working day under the default weekly off
        day -= timedelta(days=1)
    emp1, emp2 = world.users["emp1"]["id"], world.users["emp2"]["id"]
    # emp1 has been employed for weeks; emp2 joined today (the day is before they existed)
    await owner_conn.execute(
        "UPDATE users SET created_at = now() - interval '20 days' WHERE id = $1::uuid", emp1
    )
    before = await export_rows(client, world, day)
    assert before["Emp1"]["status"] == "absent"
    assert "Emp2" not in before  # a day before someone existed has no row, locked or not

    assert (await set_lock(client, world, lock)).status_code == 200
    stored = await owner_conn.fetch(
        "SELECT user_id, status FROM attendance_days WHERE day = $1", day
    )
    assert {(str(r["user_id"]), r["status"]) for r in stored} == {(emp1, "absent")}

    # a policy taking effect on a locked day is refused (here as back-dated: a lock is always
    # before yesterday; the race test covers period_locked); a later one cannot reach back
    policy = {"rules": {"holidays": [str(day), str(lock)]}}
    r = await client.post(
        f"{API}/attendance/policies",
        json={"effective_from": str(lock), **policy},
        headers=world.headers["admin"],
    )
    assert r.status_code == 400 and err(r) == "policy_in_past"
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
    assert "Emp2" not in after  # still no row, though an event arrived for the locked day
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
    assert detail["calculated"] == {k: v for k, v in detail["stored"].items() if k != "computed_at"}
    assert len(detail["events"]) == 1  # the raw log still shows the late event


async def test_every_read_is_identical_immediately_before_and_after_locking(
    world, client, owner_conn
):
    lock = days_ago(2)
    first = lock - timedelta(days=9)
    mid = first + timedelta(days=4)
    noon = datetime.combine(mid, datetime.min.time(), UTC) + timedelta(hours=12)
    emp1, emp2, gone = (world.users[k]["id"] for k in ("emp1", "emp2", "outsider"))
    # emp1 employed throughout (with one worked day), emp2 created mid-range, outsider disabled
    # mid-range; everyone else was created today, after the range.
    for uid, created in (
        (emp1, noon - timedelta(days=30)),
        (emp2, noon),
        (gone, noon - timedelta(days=30)),
    ):
        await owner_conn.execute(
            "UPDATE users SET created_at = $2 WHERE id = $1::uuid", uid, created
        )
    await owner_conn.execute(
        "UPDATE users SET status = 'disabled', disabled_at = $2 WHERE id = $1::uuid", gone, noon
    )
    # direct joined and left today: nothing in the range, so no timesheet row either
    r = await client.post(
        f"{API}/people/{world.users['direct']['id']}/disable", headers=world.owner_headers
    )
    assert r.status_code == 200
    assert (
        await add_interval(client, world, first + timedelta(days=1), key="emp1")
    ).status_code == 201
    query = f"start={first}&end={lock}"

    async def reads():
        sheet = await client.get(f"{API}/reports/timesheet?{query}", headers=world.headers["admin"])
        export = await client.get(
            f"{API}/reports/export.csv?{query}", headers=world.headers["admin"]
        )
        me = await client.get(f"{API}/attendance/me?{query}", headers=world.headers["emp2"])
        details = [
            (
                await client.get(
                    f"{API}/reports/people/{uid}/days/{d}", headers=world.headers["admin"]
                )
            ).json()["calculated"]
            for uid in (emp2, gone)
            for d in (mid - timedelta(days=1), mid, mid + timedelta(days=1))
        ]
        for r in (sheet, export, me):
            assert r.status_code == 200, r.text
        return sheet.json(), export.text, me.json(), details

    before = await reads()
    assert sheet_matches_csv(*before[:2]) == {"Emp1", "Emp2", "Outsider"}
    names = {r["name"] for r in before[0]["rows"]}
    assert "Outsider" in names and "Direct" not in names
    assert (await set_lock(client, world, lock)).status_code == 200
    after = await reads()
    assert after[0] == before[0]
    assert after[1] == before[1]  # byte for byte
    assert after[2] == before[2]
    assert after[3] == before[3]

    # and the rule is the one intended: rows from creation through disabling, inclusive
    names = [line.split(",")[1] for line in after[1].strip().splitlines()[1:]]
    assert names.count("Emp1") == 10
    assert names.count("Emp2") == 10 - 4  # from mid
    assert names.count("Outsider") == 4 + 1  # through mid
    assert [d["day"] for d in after[2]["days"]][-1] == str(mid)
    assert [c is None for c in after[3]] == [True, False, False, False, False, True]
    stored = await owner_conn.fetch(
        "SELECT user_id, count(*) AS n FROM attendance_days WHERE day >= $1 GROUP BY user_id",
        first,
    )
    assert {str(r["user_id"]): r["n"] for r in stored} == {emp1: 10, emp2: 6, gone: 5}


async def test_my_days_shows_the_frozen_row_of_a_locked_open_day(world, client, owner_conn):
    day = days_ago(3)
    assert (await add_interval(client, world, day)).status_code == 201
    assert (await set_lock(client, world, days_ago(2))).status_code == 200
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
    day = days_ago(2)
    assert (await add_interval(client, world, day)).status_code == 201  # 09:00-17:00 UTC
    kolkata = await make_office(client, world, name="Pune", timezone="Asia/Kolkata")
    await assign_office(client, world, "emp2", kolkata)
    row = (await export_rows(client, world, day))["Emp2"]
    assert (row["first_in"], row["last_out"]) == ("09:00", "17:00")


async def test_read_the_lock(world, client):
    url = f"{API}/orgs/current/attendance-lock"
    r = await client.get(url, headers=world.headers["admin"])  # policies.manage
    assert r.status_code == 200 and r.json() == {"locked_through": None}
    await set_lock(client, world, days_ago(4))
    r = await client.get(url, headers=world.headers["boss"])  # reports.export only
    assert r.status_code == 200 and r.json() == {"locked_through": str(days_ago(4))}
    assert (await client.get(url, headers=world.headers["emp1"])).status_code == 403


async def wait_until_blocked(owner_conn, task) -> None:
    """Return once some backend waits on an advisory lock; fail if ``task`` finishes first."""
    sql = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
    for _ in range(400):
        assert not task.done(), f"did not wait for the period lock: {task.result().text}"
        if await owner_conn.fetchval(sql):
            return
        await asyncio.sleep(0.025)
    raise AssertionError("never waited for the period lock")


async def submit_request(client, world, day: date):
    return await submit(client, world, "emp1", start_date=str(day), **CORR)


async def create_policy(client, world, day: date):
    return await client.post(
        f"{API}/attendance/policies",
        json={"effective_from": str(day), "rules": {"holidays": []}},
        headers=world.headers["admin"],
    )


@pytest.mark.parametrize("write", [add_interval, submit_request, create_policy])
async def test_a_writer_waits_for_a_lock_move_then_sees_it(world, client, owner_conn, write):
    OPEN = days_ago(1)
    async with owner_conn.transaction():
        # what set_attendance_lock holds while it materialises and moves the date
        await owner_conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            f"attendance-lock:{world.id}",
        )
        writer = asyncio.create_task(write(client, world, OPEN))
        await wait_until_blocked(owner_conn, writer)  # blocked before it read the lock date
        await owner_conn.execute("UPDATE organizations SET attendance_locked_through = $1", OPEN)
    r = await asyncio.wait_for(writer, 10)
    assert r.status_code == 409 and err(r) == "period_locked"


async def test_the_recompute_job_stores_rows_only_inside_the_rule(world, client, owner_conn):
    emp1, emp2, gone = (world.users[k]["id"] for k in ("emp1", "emp2", "outsider"))
    now = datetime.now(UTC)
    for uid, created in ((emp1, now - timedelta(days=5)), (gone, now - timedelta(days=10))):
        await owner_conn.execute(
            "UPDATE users SET created_at = $2 WHERE id = $1::uuid", uid, created
        )
    await owner_conn.execute(
        "UPDATE users SET status = 'disabled', disabled_at = $2 WHERE id = $1::uuid",
        gone,
        now - timedelta(days=3),
    )
    # emp2 joined today, but an event of theirs dated before that still gets its day row
    assert (await add_interval(client, world, days_ago(6))).status_code == 201
    await owner_conn.execute("DELETE FROM attendance_days")
    r = await client.post(
        f"{API}/internal/jobs/recompute",
        json={"start": str(days_ago(8)), "end": str(days_ago(1))},
        headers=JOB,
    )
    assert r.status_code == 200
    rows = await owner_conn.fetch("SELECT user_id, day FROM attendance_days")
    got: dict[str, set[date]] = {}
    for row in rows:
        got.setdefault(str(row["user_id"]), set()).add(row["day"])
    assert got == {
        emp1: {days_ago(n) for n in range(1, 6)},  # created 5 days ago
        emp2: {days_ago(6)},
        gone: {days_ago(n) for n in range(3, 9)},  # through the disable day
    }


async def test_every_disabled_gap_has_no_rows_and_every_employed_stretch_has(
    world, client, owner_conn
):
    emp1 = world.users["emp1"]["id"]
    url = f"{API}/people/{emp1}"
    periods_sql = (
        "SELECT id, started_at, ended_at FROM employment_periods "
        "WHERE user_id = $1::uuid ORDER BY started_at"
    )

    async def toggle(action):
        r = await client.post(f"{url}/{action}", headers=world.owner_headers)
        assert r.status_code == 200, r.text

    # disable, re-enable, disable again: two closed periods, the person disabled
    for action in ("disable", "enable", "disable"):
        await toggle(action)
    periods = await owner_conn.fetch(periods_sql, emp1)
    assert [p["ended_at"] is not None for p in periods] == [True, True]
    # as if employed from 20 days ago to 14 days ago, and from 11 days ago to 8 days ago
    noon = datetime.combine(today(), datetime.min.time(), UTC) + timedelta(hours=12)
    at = {n: noon - timedelta(days=n) for n in (20, 14, 11, 8, 4)}
    await owner_conn.execute(
        "UPDATE users SET created_at = $2, disabled_at = $3 WHERE id = $1::uuid",
        emp1,
        at[20],
        at[8],
    )
    for p, (begin, finish) in zip(periods, ((20, 14), (11, 8)), strict=True):
        await owner_conn.execute(
            "UPDATE employment_periods SET started_at = $2, ended_at = $3 WHERE id = $1::uuid",
            p["id"],
            at[begin],
            at[finish],
        )
    first, lock = days_ago(16), days_ago(2)
    query = f"start={first}&end={lock}"

    async def reads():
        sheet = await client.get(f"{API}/reports/timesheet?{query}", headers=world.headers["admin"])
        export = await client.get(
            f"{API}/reports/export.csv?{query}", headers=world.headers["admin"]
        )
        sheet_matches_csv(sheet.json(), export.text)
        cells = next(r for r in sheet.json()["rows"] if r["user_id"] == emp1)["cells"]
        days = {d for d, c in cells.items() if c["status"] is not None}
        # no events: absent (or weekend), never blank
        assert {cells[d]["status"] for d in days} <= {"absent", "weekend"}
        assert {r["date"] for r in csv_rows(export.text) if r["name"] == "Emp1"} == days
        return days, sheet.json(), export.text

    def stretch(*ns):
        return {str(days_ago(n)) for n in ns}

    # disabled: through the last disable day, without the first gap (13, 12)
    days, _, _ = await reads()
    assert days == stretch(16, 15, 14, 11, 10, 9, 8)

    async def listed(start, end):
        sheet = await client.get(
            f"{API}/reports/timesheet?start={start}&end={end}", headers=world.headers["admin"]
        )
        return emp1 in {r["user_id"] for r in sheet.json()["rows"]}

    assert not await listed(days_ago(13), days_ago(12))  # inside the first gap
    assert await listed(days_ago(13), days_ago(11))
    assert not await listed(days_ago(7), days_ago(3))  # after the last disable

    # re-enabled 4 days ago: the second gap (7, 6, 5) has no rows either
    await toggle("enable")
    third = (await owner_conn.fetch(periods_sql, emp1))[-1]
    assert third["ended_at"] is None
    await owner_conn.execute(
        "UPDATE employment_periods SET started_at = $2 WHERE id = $1::uuid", third["id"], at[4]
    )
    expected = stretch(16, 15, 14, 11, 10, 9, 8, 4, 3, 2)
    before = await reads()
    assert before[0] == expected
    for n, has in ((12, False), (10, True), (6, False), (3, True)):
        detail = await client.get(
            f"{API}/reports/people/{emp1}/days/{days_ago(n)}", headers=world.headers["admin"]
        )
        assert (detail.json()["calculated"] is not None) == has, n

    stored_sql = "SELECT day FROM attendance_days WHERE user_id = $1::uuid AND day >= $2"

    async def stored():
        return {str(r["day"]) for r in await owner_conn.fetch(stored_sql, emp1, first)}

    r = await client.post(
        f"{API}/internal/jobs/recompute", json={"start": str(first), "end": str(lock)}, headers=JOB
    )
    assert r.status_code == 200
    assert await stored() == expected
    await owner_conn.execute("DELETE FROM attendance_days")
    assert (await set_lock(client, world, lock)).status_code == 200
    assert await reads() == before
    assert await stored() == expected

    # disabled and re-enabled once more: the locked days never change
    await toggle("disable")
    await toggle("enable")
    assert len(await owner_conn.fetch(periods_sql, emp1)) == 4
    assert await reads() == before
    assert await stored() == expected


async def test_the_migration_keeps_the_answers_of_disabled_at_and_reenabled_at(
    world, cluster, owner_conn
):
    from alembic.config import Config

    from alembic import command
    from tests.conftest import BACKEND

    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.attributes["url"] = cluster.owner_url
    await asyncio.to_thread(command.downgrade, cfg, "0007")
    t = {n: datetime(2026, 1, n, 12, tzinfo=UTC) for n in range(1, 6)}
    await owner_conn.execute("UPDATE users SET created_at = $1", t[1])
    # under 0007: disabled; re-enabled (both dates); re-enabled before 0007 (no gap kept)
    for key, status, disabled, reenabled in (
        ("emp1", "disabled", t[3], None),
        ("emp2", "active", t[2], t[4]),
        ("boss", "active", t[5], None),
    ):
        await owner_conn.execute(
            "UPDATE users SET status = $2, disabled_at = $3, reenabled_at = $4 WHERE id = $1::uuid",
            world.users[key]["id"],
            status,
            disabled,
            reenabled,
        )
    await asyncio.to_thread(command.upgrade, cfg, "head")
    rows = await owner_conn.fetch(
        "SELECT user_id, started_at, ended_at FROM employment_periods ORDER BY started_at"
    )
    periods: dict[str, list[tuple]] = {}
    for row in rows:
        periods.setdefault(str(row["user_id"]), []).append((row["started_at"], row["ended_at"]))
    assert periods[world.users["emp1"]["id"]] == [(t[1], t[3])]
    assert periods[world.users["emp2"]["id"]] == [(t[1], t[2]), (t[4], None)]
    assert periods[world.users["boss"]["id"]] == [(t[1], None)]
    assert periods[world.users["admin"]["id"]] == [(t[1], None)]
    assert len(periods) == await owner_conn.fetchval("SELECT count(*) FROM users")


async def test_a_lock_move_over_many_days_stores_what_the_per_day_path_stores(
    world, client, owner_conn, monkeypatch, app
):
    from app.attendance import store

    now = datetime.now(UTC)
    await owner_conn.execute("UPDATE users SET created_at = $1", now - timedelta(days=15))
    gone = world.users["outsider"]["id"]
    await owner_conn.execute(
        "UPDATE users SET status = 'disabled', disabled_at = $2 WHERE id = $1::uuid",
        gone,
        now - timedelta(days=7),
    )
    for key, n in (("emp1", 12), ("emp2", 4), ("emp2", 9)):
        assert (await add_interval(client, world, days_ago(n), key=key)).status_code == 201
    sql = (
        "SELECT user_id, day, first_in, last_out, worked_minutes, away_minutes, break_minutes, "
        "late_minutes, early_leave_minutes, overtime_minutes, status, flags, sessions, "
        "office_id, office_name, tz, policy_id FROM attendance_days ORDER BY user_id, day"
    )
    # the reference: the recompute job stores one row at a time under the same rule
    await owner_conn.execute("DELETE FROM attendance_days")
    r = await client.post(
        f"{API}/internal/jobs/recompute",
        json={"start": str(days_ago(16)), "end": str(days_ago(2))},
        headers=JOB,
    )
    assert r.status_code == 200
    expected = [dict(row) for row in await owner_conn.fetch(sql)]
    assert len(expected) > 7 * 10
    await owner_conn.execute("DELETE FROM attendance_days")
    monkeypatch.setattr(store, "MATERIALISE_CHUNK", 7)  # many chunks, one partial
    inserts = 0

    def count(conn, cursor, statement, *args):
        nonlocal inserts
        inserts += statement.startswith("INSERT INTO attendance_days")

    engine = app.state.db.app_engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert (await set_lock(client, world, days_ago(2))).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert [dict(row) for row in await owner_conn.fetch(sql)] == expected
    assert inserts == -(-len(expected) // 7)


async def test_a_locked_csv_keeps_its_office_after_the_office_changes(world, client):
    day = days_ago(2)
    pune = await make_office(client, world, name="Pune", timezone="Asia/Kolkata")
    await assign_office(client, world, "emp2", pune)
    assert (await add_interval(client, world, day)).status_code == 201  # 09:00-17:00 UTC
    assert (await set_lock(client, world, day)).status_code == 200
    before = await export_rows(client, world, day)
    assert (before["Emp2"]["office"], before["Emp2"]["first_in"]) == ("Pune", "14:30")
    r = await client.patch(
        f"{API}/places/offices/{pune['id']}",
        json={"name": "Mumbai", "timezone": "America/New_York"},
        headers=world.owner_headers,
    )
    assert r.status_code == 200, r.text
    assert await export_rows(client, world, day) == before
    await assign_office(client, world, "emp2", await make_office(client, world, name="Other"))
    r = await client.delete(f"{API}/places/offices/{pune['id']}", headers=world.owner_headers)
    assert r.status_code == 204, r.text
    assert await export_rows(client, world, day) == before


async def dashboard_daily(client, world, who="admin"):
    d = (await client.get(f"{API}/reports/dashboard", headers=world.headers[who])).json()
    return {x["date"]: x for x in d["daily"]}


async def employ_since(owner_conn, days: int = 30):
    await owner_conn.execute(
        "UPDATE users SET created_at = $1", datetime.now(UTC) - timedelta(days=days)
    )  # people have rows only from their creation day


async def disable_at(owner_conn, world, key, when: datetime):
    await owner_conn.execute(
        "UPDATE users SET status = 'disabled', disabled_at = $2 WHERE id = $1::uuid",
        world.users[key]["id"],
        when,
    )


def noon(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=12)


async def test_dashboard_trend_counts_people_disabled_since(world, client, owner_conn):
    await employ_since(owner_conn)
    assert (await add_interval(client, world, days_ago(3))).status_code == 201
    await disable_at(owner_conn, world, "emp2", noon(days_ago(1)))
    by_day = await dashboard_daily(client, world)
    assert (
        by_day[str(days_ago(3))]["people"] == 1 and by_day[str(days_ago(3))]["worked_minutes"] > 0
    )
    assert by_day[str(today())]["people"] == 0


async def test_dashboard_trend_computes_a_disabled_persons_day_with_no_stored_row(
    world, client, owner_conn
):
    await employ_since(owner_conn)
    assert (await add_interval(client, world, days_ago(3))).status_code == 201
    await disable_at(owner_conn, world, "emp2", noon(days_ago(1)))
    await owner_conn.execute(
        "DELETE FROM attendance_days WHERE user_id = $1::uuid", world.users["emp2"]["id"]
    )
    by_day = await dashboard_daily(client, world)
    assert (
        by_day[str(days_ago(3))]["people"] == 1 and by_day[str(days_ago(3))]["worked_minutes"] > 0
    )
    assert by_day[str(days_ago(0))]["people"] == 0
    # after the disabling day the person has no row at all
    assert (await add_interval(client, world, days_ago(1))).status_code == 201
    await owner_conn.execute(
        "DELETE FROM attendance_days WHERE user_id = $1::uuid", world.users["emp2"]["id"]
    )
    await owner_conn.execute(
        "UPDATE users SET disabled_at = $2 WHERE id = $1::uuid",
        world.users["emp2"]["id"],
        noon(days_ago(2)),
    )
    by_day = await dashboard_daily(client, world)
    assert by_day[str(days_ago(1))]["people"] == 0
    assert by_day[str(days_ago(3))]["people"] == 1


async def test_dashboard_trend_of_a_manager_is_their_reporting_tree(world, client, owner_conn):
    await employ_since(owner_conn)
    for key in ("emp2", "outsider"):  # emp2 reports up to boss; outsider does not
        assert (await add_interval(client, world, days_ago(3), key=key)).status_code == 201
        await disable_at(owner_conn, world, key, noon(days_ago(1)))
        await owner_conn.execute(
            "DELETE FROM attendance_days WHERE user_id = $1::uuid", world.users[key]["id"]
        )
    day = str(days_ago(3))
    assert (await dashboard_daily(client, world, "admin"))[day]["people"] == 2
    assert (await dashboard_daily(client, world, "boss"))[day]["people"] == 1


async def test_dashboard_trend_keeps_a_locked_day_to_its_stored_rows(world, client, owner_conn):
    await employ_since(owner_conn)
    for n in (5, 3):
        assert (await add_interval(client, world, days_ago(n))).status_code == 201
    assert (await set_lock(client, world, days_ago(4))).status_code == 200
    await disable_at(owner_conn, world, "emp2", noon(days_ago(1)))
    emp2 = world.users["emp2"]["id"]
    by_day = await dashboard_daily(client, world)
    assert by_day[str(days_ago(5))]["people"] == 1  # locked: its stored row
    await owner_conn.execute("DELETE FROM attendance_days WHERE user_id = $1::uuid", emp2)
    by_day = await dashboard_daily(client, world)
    assert by_day[str(days_ago(5))]["people"] == 0  # locked: no stored row, nothing computed
    assert by_day[str(days_ago(3))]["people"] == 1  # open: computed from the events


async def test_dashboard_trend_of_a_person_disabled_then_re_enabled(world, client, owner_conn):
    emp1 = world.users["emp1"]["id"]
    for n in (10, 6, 3):
        assert (await add_interval(client, world, days_ago(n), key="emp1")).status_code == 201
    await owner_conn.execute(
        "UPDATE users SET created_at = $2, disabled_at = $3, reenabled_at = $4 WHERE id = $1::uuid",
        emp1,
        noon(days_ago(20)),
        noon(days_ago(8)),
        noon(days_ago(4)),
    )
    by_day = await dashboard_daily(client, world)
    # active again: every stored row counts, in or out of the gap, as before
    assert [by_day[str(days_ago(n))]["people"] for n in (10, 6, 3)] == [1, 1, 1]


async def test_dashboard_trend_computes_nothing_live_for_active_people(
    world, client, owner_conn, monkeypatch
):
    from app.attendance import reports

    await employ_since(owner_conn)
    await disable_at(owner_conn, world, "outsider", noon(days_ago(5)))
    asked = []
    real = reports.compute_many

    async def spy(db, items, *args, **kw):
        asked.extend(str(u.id) for u, _, d in items if d < today())  # not the board's today
        return await real(db, items, *args, **kw)

    monkeypatch.setattr(reports, "compute_many", spy)
    await dashboard_daily(client, world)
    assert asked and set(asked) == {str(world.users["outsider"]["id"])}


async def test_dashboard_today_ignores_people_disabled_today(world, client, owner_conn):
    await employ_since(owner_conn)
    assert (await add_interval(client, world, days_ago(1))).status_code == 201
    emp2 = world.users["emp2"]["id"]
    await owner_conn.execute(  # a stored row for today, away 30 minutes, then the person leaves
        "UPDATE attendance_days SET day = $2, away_minutes = 30 WHERE user_id = $1::uuid",
        emp2,
        today(),
    )
    await disable_at(owner_conn, world, "emp2", datetime.now(UTC))
    today_cell = (await dashboard_daily(client, world))[str(today())]
    assert today_cell["away_minutes"] == 0 and today_cell["people"] == 0
