"""NUL bytes are refused as a 422 validation error at one place, for every text input
(body, query, path, form), and per row in bulk sync. Postgres text and JSONB cannot hold NUL."""

from __future__ import annotations

from fastapi.routing import APIRoute

API = "/api/v1"


def assert_refused(r, *loc: str) -> None:
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "validation_error"
    assert [list(e["loc"]) for e in err["details"]["errors"]] == [list(loc)], err


async def test_json_body_fields_outside_people(org, client):
    h = org.owner_headers
    r = await client.post(f"{API}/places/desk-devices", json={"name": "Lo\x00bby"}, headers=h)
    assert_refused(r, "body", "name")
    r = await client.post(f"{API}/orgs/signup", json={"org_name": "A\x00", "name": "O"})
    assert r.status_code == 422, r.text
    r = await client.post(f"{API}/integrations/api-keys", json={"name": "k\x00"}, headers=h)
    assert_refused(r, "body", "name")


async def test_people_departments_offices_and_me(team_org, client):
    h = team_org.owner_headers
    uid = team_org.users["emp1"]["id"]
    r = await client.post(
        f"{API}/people", json={"name": "N", "email": "a@x.com", "phone": "1\x00"}, headers=h
    )
    assert_refused(r, "body", "phone")
    r = await client.patch(f"{API}/people/me", json={"name": "Bad\x00"}, headers=h)
    assert_refused(r, "body", "name")
    r = await client.patch(f"{API}/people/{uid}", json={"phone": "1\x00"}, headers=h)
    assert_refused(r, "body", "phone")
    r = await client.post(f"{API}/departments", json={"name": "Sa\x00les"}, headers=h)
    assert_refused(r, "body", "name")
    office = {"name": "Of\x00fice", "latitude": 1.0, "longitude": 1.0}
    r = await client.post(f"{API}/places/offices", json=office, headers=h)
    assert_refused(r, "body", "name")


async def test_free_form_json_and_nested_values(org, client):
    r = await client.patch(
        f"{API}/org", json={"settings": {"a": {"b": ["ok", "x\x00"]}}}, headers=org.owner_headers
    )
    assert_refused(r, "body", "settings", "a", "b", "1")
    r = await client.patch(f"{API}/org", json={"settings": {"k\x00": 1}}, headers=org.owner_headers)
    assert r.status_code == 422, r.text


async def test_query_and_path_parameters(org, client):
    h = org.owner_headers
    r = await client.get(f"{API}/people", params={"q": "a\x00b"}, headers=h)
    assert_refused(r, "query", "q")
    r = await client.get(f"{API}/audit", params={"action": "a\x00"}, headers=h)
    assert_refused(r, "query", "action")
    r = await client.get(f"{API}/people/a%00b", headers=h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error", r.text


async def test_form_fields(org, client):
    r = await client.post(
        f"{API}/face/verify",
        data={"challenge_token": "a\x00b"},
        files={"frames": ("f.jpg", b"x", "image/jpeg")},
        headers=org.owner_headers,
    )
    assert_refused(r, "form", "challenge_token")


async def test_bulk_nul_is_a_row_error_and_other_rows_go_on(org, client):
    from .test_people_bulk import URL, row

    bad = [
        row(1, name="Bad\x00"),
        row(2, department="Sa\x00les"),
        row(3, phone="12\x003"),
        {**row(4), "external_id": "HR\x004"},
    ]
    rows = [*bad, row(9)]
    r = await client.put(URL, json={"people": rows}, headers=org.owner_headers)
    assert r.status_code == 200, r.text
    res = r.json()["results"]
    assert [x["status"] for x in res] == ["error"] * 4 + ["created"]
    assert all(x["error"]["code"] == "invalid_row" for x in res[:4])
    assert res[4]["user_id"]


def test_every_route_has_the_check():
    from app.core.nul import refuse_nul
    from app.main import app

    for route in app.routes:
        if isinstance(route, APIRoute):
            calls = [d.call for d in route.dependant.dependencies]
            assert refuse_nul in calls, f"{route.methods} {route.path} lacks refuse_nul"
