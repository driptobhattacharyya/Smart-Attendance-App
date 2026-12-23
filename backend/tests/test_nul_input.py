"""NUL bytes are refused as a 422 validation error at one place, for every text input
(body, query, path, form), and per row in bulk sync. Postgres text and JSONB cannot hold NUL."""

from __future__ import annotations

import tracemalloc

import pytest
from fastapi.routing import APIRoute, iter_route_contexts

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


def api_routes():
    """Every route, through included routers (``app.routes`` holds those as opaque objects)."""
    from app.main import app

    return list(iter_route_contexts(app.routes))


def test_every_route_has_the_check():
    from app.core.nul import refuse_nul

    routes = [r for r in api_routes() if isinstance(r.original_route, APIRoute)]
    assert len(routes) > 50, len(routes)
    for route in routes:
        calls = [d.call for d in route.dependant.dependencies]
        assert refuse_nul in calls, f"{route.methods} {route.path} lacks refuse_nul"


def test_nul_paths_names_keys_values_and_indexes():
    from app.core.nul import nul_paths

    value = {"a": {"k\x00": 1}, "b": ["ok", ["x\x00"]], "c": "y\x00", "d": [{}, [], 1, None]}
    assert list(nul_paths(value)) == [("a", "k\x00"), ("b", "1", "0"), ("c",)]
    assert list(nul_paths("\x00", ("q",))) == [("q",)]
    assert list(nul_paths({"k\x00": "v\x00"}, ("body",))) == [("body", "k\x00")] * 2


def test_nul_paths_memory_does_not_grow_with_depth_times_width():
    from app.core.nul import nul_paths

    value: list = [0] * 40_000 + ["\x00"]
    for _ in range(4000):
        value = [value]
    tracemalloc.start()
    try:
        found = list(nul_paths(value))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert found == [("0",) * 4000 + ("40000",)]
    assert peak < 20_000_000, peak


async def test_many_deep_nuls_report_only_the_first_few(org, client):
    body = "[" * 500 + ",".join(['"\\u0000"'] * 5000) + "]" * 500
    r = await client.patch(
        f"{API}/org",
        content=body,
        headers={**org.owner_headers, "content-type": "application/json"},
    )
    assert r.status_code == 422, r.text
    assert len(r.json()["error"]["details"]["errors"]) == 20


async def test_nul_key_with_a_lone_surrogate_is_a_422(org, client):
    r = await client.patch(
        f"{API}/org",
        content=b'{"settings": {"\\ud800\\u0000": 1}}',
        headers={**org.owner_headers, "content-type": "application/json"},
    )
    assert_refused(r, "body", "settings", "\\ud800\x00")


@pytest.mark.parametrize("ctype", ["Application/JSON", "application/merge-patch+json"])
async def test_json_like_content_types_are_checked(org, client, ctype):
    r = await client.post(
        f"{API}/places/desk-devices",
        content=b'{"kind": "tag", "name": "a\\u0000b"}',
        headers={**org.owner_headers, "content-type": ctype},
    )
    assert_refused(r, "body", "name")


async def test_mixed_case_multipart_is_checked(org, client):
    body = (
        b'--b\r\nContent-Disposition: form-data; name="challenge_token"\r\n\r\na\x00b\r\n--b--\r\n'
    )
    r = await client.post(
        f"{API}/face/verify",
        content=body,
        headers={**org.owner_headers, "content-type": "Multipart/Form-Data; boundary=b"},
    )
    assert_refused(r, "form", "challenge_token")


async def test_deep_nesting_is_a_4xx_not_a_500(org, client):
    h = {**org.owner_headers, "content-type": "application/json"}
    ok = "[" * 50 + "]" * 50
    r = await client.patch(f"{API}/org", content=ok, headers=h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    # Past the parser's limit. FastAPI parses a JSON body first and answers 400 itself; any other
    # content type is only parsed by the NUL check, which answers 422.
    deep = "[" * 20_000 + "]" * 20_000
    r = await client.patch(f"{API}/org", content=deep, headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", r.text
    r = await client.patch(f"{API}/org", content=deep, headers={**h, "content-type": "text/plain"})
    assert r.status_code == 422, r.text
    assert [e["type"] for e in r.json()["error"]["details"]["errors"]] == ["too_deep"]
    deep_ok = (
        '{"settings": {"a": ' + "[" * 300 + "]" * 300 + "}}"
    )  # walks fine, 400 invalid_setting
    r = await client.patch(f"{API}/org", content=deep_ok, headers=h)
    assert r.status_code == 400, r.text


async def test_lone_surrogate_in_a_str_field_is_already_a_422(org, client):
    r = await client.post(
        f"{API}/places/desk-devices",
        content=b'{"kind": "tag", "name": "a\\ud800"}',
        headers={**org.owner_headers, "content-type": "application/json"},
    )
    assert r.status_code == 422, r.text  # pydantic refuses it; no free-form path reaches the DB


async def test_bulk_email_with_nul_is_a_row_error(org, client):
    from .test_people_bulk import URL, row

    rows = [{**row(1), "email": "a\x00@example.com"}, row(2)]
    r = await client.put(URL, json={"people": rows}, headers=org.owner_headers)
    assert r.status_code == 200, r.text
    res = r.json()["results"]
    assert [x["status"] for x in res] == ["error", "created"]
    assert res[0]["error"]["code"] == "invalid_row"
    r = await client.put(
        URL, json={"people": [{**row(3), "email": "nope"}]}, headers=org.owner_headers
    )
    assert r.status_code == 422, r.text  # a malformed e-mail stays a request error


def test_no_route_the_check_cannot_cover():
    from starlette.routing import Mount, WebSocketRoute

    routes = api_routes()
    assert len(routes) > 50, len(routes)
    assert not [r for r in routes if isinstance(r.original_route, Mount | WebSocketRoute)]
