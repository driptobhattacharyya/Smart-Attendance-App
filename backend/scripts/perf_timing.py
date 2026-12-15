"""Times two operations against the Lambda 30 second limit, on a seeded test database.

    TEST_DATABASE_URL=postgresql://postgres:PW@127.0.0.1:PORT/attendify_test \\
        uv run python -m scripts.perf_timing [--runs 3]

The database must be a throwaway Postgres 16 superuser URL: the script DROPS the public schema,
runs Alembic, then seeds 200 people with 60 days of attendance (events through ``append_event``,
day rows through ``recompute_days``, as scripts/seed.py does). It then times, through the real
application, over an in-process HTTP client: ``PUT /people/bulk`` (200 new people; the same again;
and the 200 new people again with invitations sent by the real SMTP sender to a local fake server
that adds a fixed delay per round trip), and ``PUT /orgs/current/attendance-lock`` over 1, 7, 31 and
60 days. Prints one JSON line per run. Statements are counted on the SQLAlchemy engines.

shortcut: statements counted are the ones SQLAlchemy sends; BEGIN/COMMIT add two round trips per
transaction that it does not show. Fine for an estimate, count at the wire if you need exact.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import asyncpg
import httpx
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.engine import Engine

from alembic import command
from app.attendance.store import append_event, recompute_days
from app.auth.deps import Ctx, Principal
from app.core.config import Settings
from app.core.email import SmtpEmailSender
from app.core.security import utcnow
from app.main import create_app
from app.people import service as people
from app.people.schemas import UserCreate
from app.places import service as places
from app.places.schemas import OfficeCreate
from app.rbac.permissions import BUILTIN_ROLES
from app.tenancy.models import Organization

BACKEND = Path(__file__).resolve().parent.parent
APP_PW, SYS_PW = "app-test-pw", "system-test-pw"
PEOPLE, DAYS = 200, 60
API = "/api/v1"
QUERIES = {"n": 0}


@event.listens_for(Engine, "before_cursor_execute")
def _count(*_args) -> None:
    QUERIES["n"] += 1


def creds(url: str, user: str, pw: str) -> str:
    return re.sub(r"//[^@]*@", f"//{user}:{pw}@", url)


class FakeSmtp:
    """Accepts mail on loopback; sleeps ``delay`` seconds before every reply (one round trip)."""

    def __init__(self) -> None:
        self.delay = 0.0
        self.received = 0

    async def _handle(self, reader, writer) -> None:
        async def say(line: str) -> None:
            await asyncio.sleep(self.delay)
            writer.write(line.encode() + b"\r\n")
            await writer.drain()

        await say("220 fake ESMTP")
        while line := await reader.readline():
            cmd = line.decode().strip().upper()
            if cmd.startswith(("EHLO", "HELO")):
                await say("250 fake")
            elif cmd == "DATA":
                await say("354 go")
                while (body := await reader.readline()) != b".\r\n":
                    if not body:
                        return
                self.received += 1
                await say("250 queued")
            elif cmd == "QUIT":
                await say("221 bye")
                break
            else:
                await say("250 ok")
        writer.close()


def settings_for(owner_url: str, **kw) -> Settings:
    base = dict(
        environment="test",
        database_url=creds(owner_url, "attendify_app", APP_PW).replace("+asyncpg", ""),
        database_system_url=creds(owner_url, "attendify_system", SYS_PW).replace("+asyncpg", ""),
        db_null_pool=True,
        email_backend="capture",  # as tests/conftest.py: mail goes to a list in memory
        argon2_time_cost=1,
        argon2_memory_cost=64,
        jwt_secret="test-secret-test-secret-test-secret",
    )
    return Settings(_env_file=None, **{**base, **kw})


def bulk_rows(prefix: str) -> list[dict]:
    rows = []
    for i in range(PEOPLE):
        row = {
            "external_id": f"{prefix}-{i}",
            "name": f"Import {prefix} {i}",
            "email": f"{prefix.lower()}-{i}@import.example.com",
            "phone": f"+9198{i:08d}",
            "department": f"Dept {i % 5}",
            "office": "HQ",
            "employee_code": f"{prefix}-{i}",
        }
        if i:
            row["manager_external_id"] = f"{prefix}-{i // 10 if i >= 10 else 0}"
        rows.append(row)
    return rows


async def seed_org(app, client, owner_url: str) -> dict:
    t0 = time.perf_counter()
    r = await client.post(
        f"{API}/orgs/signup",
        json={
            "org_name": "Perf Co",
            "name": "Olivia Owner",
            "email": "owner@perf.example.com",
            "password": "correct-horse-battery",
        },
    )
    assert r.status_code == 201, r.text
    signup = r.json()
    org_id = uuid.UUID(signup["org"]["id"])
    conn = await asyncpg.connect(owner_url.replace("+asyncpg", ""))
    await conn.execute(
        "UPDATE organizations SET settings = jsonb_set(settings, '{plan,max_employees}', '5000')"
    )
    db = app.state.db
    async with db.tenant_session(org_id) as session:
        from sqlalchemy import select

        org = (await session.execute(select(Organization))).scalar_one()
        role = next(r for r in BUILTIN_ROLES if r.key == "owner")
        ctx = Ctx(
            db=session,
            principal=Principal(
                user_id=uuid.UUID(signup["user"]["id"]),
                org_id=org_id,
                role_key="owner",
                permissions=frozenset(role.permissions),
                session_id=uuid.uuid4(),
                name="Olivia Owner",
                email=signup["user"]["email"],
            ),
            org=org,
            settings=app.state.settings,
            hasher=app.state.hasher,
            user_agent="perf",
        )
        office = await places.create_office(
            ctx,
            OfficeCreate(name="HQ", latitude=12.97, longitude=77.59, timezone="UTC"),
        )
        users = []
        for i in range(PEOPLE):
            users.append(
                await people.create_user(
                    ctx,
                    UserCreate(
                        name=f"Seed {i}",
                        email=f"seed{i}@perf.example.com",
                        role_key="employee",
                        office_id=office.id,
                    ),
                    password="correct-horse-battery",
                )
            )
    # People have day rows only from their creation day: backdate before the attendance exists.
    await conn.execute(
        "UPDATE users SET created_at = now() - interval '70 days' WHERE status='active'"
    )
    today = datetime.now(UTC).date()
    days = [today - timedelta(days=n) for n in range(DAYS + 1, 1, -1)]  # today-61 .. today-2
    workdays = [d for d in days if d.weekday() < 5]
    events = 0
    async with db.tenant_session(org_id) as session:
        ctx.db = session
        now = utcnow()
        for u in users:
            for d in workdays:
                sid = uuid.uuid4()
                start = datetime(d.year, d.month, d.day, 9, i_min(u, d), tzinfo=UTC)
                for typ, at in (("check_in", start), ("check_out", start + timedelta(hours=8))):
                    await append_event(
                        session,
                        org_id=org_id,
                        user_id=u.id,
                        type=typ,
                        occurred_at=at,
                        source="app",
                        day=d,
                        session_id=sid,
                        event_id=sid if typ == "check_in" else None,
                        payload={"mode": "office", "integrity": "unverified"}
                        if typ == "check_in"
                        else {},
                    )
                    events += 1
            await recompute_days(session, u, days, now=now, office=office)
    await conn.close()
    return {
        "headers": {"Authorization": f"Bearer {signup['access_token']}"},
        "events": events,
        "seed_seconds": round(time.perf_counter() - t0, 1),
        "today": today,
    }


def i_min(u, d) -> int:
    return (u.id.int + d.toordinal()) % 40  # check-in between 09:00 and 09:39


async def timed(coro_fn, *args, **kw) -> tuple[float, int, httpx.Response]:
    QUERIES["n"] = 0
    t0 = time.perf_counter()
    resp = await coro_fn(*args, **kw)
    return time.perf_counter() - t0, QUERIES["n"], resp


def load() -> str:
    return " ".join(f"{x:.2f}" for x in os.getloadavg())


async def main(owner_url: str, runs: int) -> int:
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.attributes["url"] = owner_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    conn = await asyncpg.connect(owner_url)
    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    await conn.close()
    os.environ["ATTENDIFY_APP_PASSWORD"], os.environ["ATTENDIFY_SYSTEM_PASSWORD"] = APP_PW, SYS_PW
    await asyncio.to_thread(command.upgrade, cfg, "head")

    smtp = FakeSmtp()
    server = await asyncio.start_server(smtp._handle, "127.0.0.1", 0)
    smtp_port = server.sockets[0].getsockname()[1]
    app = create_app(settings_for(owner_url))
    transport = httpx.ASGITransport(app=app)
    out: list[dict] = []
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", timeout=300
    ) as client:
        seed = await seed_org(app, client, owner_url)
        h, today = seed["headers"], seed["today"]
        print(json.dumps({"seed": {k: v for k, v in seed.items() if k != "headers"}}, default=str))
        mailbox = app.state.email
        admin = await asyncpg.connect(owner_url)

        def record(op: str, run: int, secs: float, queries: int, **extra) -> None:
            row = {
                "op": op,
                "run": run,
                "seconds": round(secs, 3),
                "queries": queries,
                "load": load(),
                **extra,
            }
            out.append(row)
            print(json.dumps(row), flush=True)

        async def put_bulk(rows, invites):
            return await client.put(
                f"{API}/people/bulk", json={"people": rows, "send_invites": invites}, headers=h
            )

        for run in range(1, runs + 1):
            rows = bulk_rows(f"R{run}")
            before = len(mailbox.outbox)
            secs, q, r = await timed(put_bulk, rows, True)
            assert r.status_code == 200, r.text
            statuses = {x["status"] for x in r.json()["results"]}
            assert statuses == {"created"}, statuses
            record("bulk_create_200", run, secs, q, mails=len(mailbox.outbox) - before)
            secs, q, r = await timed(put_bulk, rows, True)
            assert {x["status"] for x in r.json()["results"]} == {"unchanged"}
            record("bulk_resync_200", run, secs, q)

        # Real SMTP sender, fake server on loopback with a fixed delay per reply.
        app.state.email = SmtpEmailSender(
            settings_for(
                owner_url,
                email_backend="smtp",
                smtp_host="127.0.0.1",
                smtp_port=smtp_port,
                smtp_starttls=False,
            )
        )
        for delay_ms in (0, 5, 20):
            smtp.delay = delay_ms / 1000
            for run in range(1, runs + 1):
                rows = bulk_rows(f"S{delay_ms}x{run}")
                smtp.received = 0
                secs, q, r = await timed(put_bulk, rows, True)
                assert r.status_code == 200, r.text
                record(
                    f"bulk_create_200_smtp_{delay_ms}ms_per_reply",
                    run,
                    secs,
                    q,
                    mails=smtp.received,
                )

        # Lock moves. Reset: lock at base day, no stored day rows after it (worst case: nothing
        # materialised yet), then move forward n days.
        base = today - timedelta(days=DAYS + 2)
        for stored in (True, False):  # stored first: the delete below is not undone
            for n in (1, 7, 31, 60):
                for run in range(1, runs + 1):
                    await admin.execute(
                        "UPDATE organizations SET attendance_locked_through = $1", base
                    )
                    if not stored:
                        await admin.execute("DELETE FROM attendance_days WHERE day > $1", base)
                    rows_before = await admin.fetchval("SELECT count(*) FROM attendance_days")
                    target = (base + timedelta(days=n)).isoformat()
                    secs, q, r = await timed(
                        client.put,
                        f"{API}/orgs/current/attendance-lock",
                        json={"locked_through": target},
                        headers=h,
                    )
                    assert r.status_code == 200, r.text
                    rows_after = await admin.fetchval("SELECT count(*) FROM attendance_days")
                    record(
                        f"lock_move_{n}d_{'rows_stored' if stored else 'rows_absent'}",
                        run,
                        secs,
                        q,
                        rows_written=rows_after - rows_before,
                    )
        await admin.close()
    await app.state.db.dispose()
    server.close()
    print("\nMEDIANS")
    for op in dict.fromkeys(r["op"] for r in out):
        xs = [r["seconds"] for r in out if r["op"] == op]
        qs = [r["queries"] for r in out if r["op"] == op]
        print(
            f"{op}: median {statistics.median(xs):.3f}s  max {max(xs):.3f}s  "
            f"queries {statistics.median(qs)}"
        )
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        sys.exit("Set TEST_DATABASE_URL to a throwaway postgres:16 superuser URL")
    sys.exit(asyncio.run(main(url, ap.parse_args().runs)))
