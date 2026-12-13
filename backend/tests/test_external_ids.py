from datetime import UTC, datetime, timedelta

API = "/api/v1"


async def test_external_id_create_update_clear_and_filter(org, client):
    h = org.owner_headers
    a = await org.add_user("a", external_id="  HR-1  ")
    assert a["external_id"] == "HR-1"  # trimmed
    b = await org.add_user("b")
    assert b["external_id"] is None
    found = (await client.get(f"{API}/people?external_id=HR-1", headers=h)).json()["items"]
    assert [u["id"] for u in found] == [a["id"]]
    assert (await client.get(f"{API}/people?external_id=nope", headers=h)).json()["items"] == []

    r = await client.patch(f"{API}/people/{b['id']}", json={"external_id": "HR-2"}, headers=h)
    assert r.status_code == 200 and r.json()["external_id"] == "HR-2"
    r = await client.patch(f"{API}/people/{b['id']}", json={"external_id": None}, headers=h)
    assert r.json()["external_id"] is None
    # an update that does not mention it leaves it alone
    r = await client.patch(f"{API}/people/{a['id']}", json={"name": "Renamed"}, headers=h)
    assert r.json()["external_id"] == "HR-1"
    # blank and over-long values are refused
    for bad in ("", "   ", "x" * 121):
        r = await client.patch(f"{API}/people/{b['id']}", json={"external_id": bad}, headers=h)
        assert r.status_code == 422, bad
    me = await client.get(f"{API}/people/me", headers=org.headers["a"])
    assert me.json()["external_id"] == "HR-1"


async def test_duplicate_external_id_is_409_and_per_organization(org, make_org, client):
    h = org.owner_headers
    await org.add_user("a", external_id="HR-1")
    b = await org.add_user("b")
    r = await client.patch(f"{API}/people/{b['id']}", json={"external_id": "HR-1"}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "external_id_taken"
    r = await client.post(
        f"{API}/people",
        json={"name": "C", "email": "c@example.com", "external_id": "HR-1"},
        headers=h,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "external_id_taken"
    # Mapped by constraint name, not message text (some driver versions quote the value in it).
    await org.add_user(
        "d", external_id="users_email_key", employee_code="users_org_external_id_key"
    )
    for field, value, code in (
        ("external_id", "users_email_key", "external_id_taken"),
        ("employee_code", "users_org_external_id_key", "employee_code_taken"),
        ("email", f"d.{org.slug}@example.com", "email_taken"),
    ):
        r = await client.patch(f"{API}/people/{b['id']}", json={field: value}, headers=h)
        assert r.status_code == 409 and r.json()["error"]["code"] == code, field
    other = await make_org("Other Co")
    again = await other.add_user("a", external_id="HR-1")
    assert again["external_id"] == "HR-1"


async def test_external_id_in_csv_and_timesheet(org, client, owner_conn):
    h = org.owner_headers
    await org.add_user("a", external_id="HR-77")
    await owner_conn.execute("UPDATE users SET created_at = now() - interval '30 days'")
    past = datetime.now(UTC).date() - timedelta(days=3)
    r = await client.get(f"{API}/reports/export.csv?start={past}&end={past}", headers=h)
    lines = r.text.strip().splitlines()
    header = lines[0].split(",")
    assert header[-1] == "external_id" and header[0] == "employee_code"
    assert header[-2] == "flags"
    assert any(line.split(",")[-1] == "HR-77" for line in lines[1:])
    sheet = (await client.get(f"{API}/reports/timesheet?start={past}&end={past}", headers=h)).json()
    assert "HR-77" in {row["external_id"] for row in sheet["rows"]}
