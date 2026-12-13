"""Outgoing webhooks (docs/integration-v1.md section 5): management, the outbox written with each
change, signed delivery to a real local receiver, retries, deactivation, SSRF and DNS rebinding
guards, tenant isolation and retention."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import ssl
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.core.config import Settings
from app.core.crypto import DecryptionError
from app.core.email import Outbox
from app.integrations import webhooks
from app.integrations.webhooks import EVENT_TYPES, address_allowed, decrypt_secret
from app.jobs import webhooks as job
from tests.conftest import make_settings

from .attendance.helpers import Clock, check_in, check_out, make_office, ready
from .test_api_keys import make_key

API = "/api/v1"
JOB = {"X-Internal-Job-Secret": "job-secret-for-tests"}
HOOKS = f"{API}/integrations/webhooks"
FORBIDDEN_KEYS = ("location", "lat", "lon", "device", "face", "ip", "payload", "best_rssi")


@pytest.fixture
def settings(cluster):
    return make_settings(cluster, internal_job_secret="job-secret-for-tests")


@pytest.fixture
def strict(monkeypatch):
    """The production switch on (https only, public addresses only), without touching anything
    else ``ENVIRONMENT=production`` changes."""
    monkeypatch.setattr(Settings, "webhook_urls_strict", property(lambda self: True))


@pytest.fixture
def dns(monkeypatch):
    """Replace name resolution: ``dns["name"] = [addresses...]`` or a callable per lookup."""
    table: dict = {}

    async def fake(host, port):
        answer = table[host]
        return list(answer() if callable(answer) else answer)

    monkeypatch.setattr(webhooks, "resolve", fake)
    return table


# ------------------------------------------------------------------------------- receiver


class Receiver:
    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self.requests: list[dict] = []
        self.reply = lambda: (200, {}, b"ok")
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.requests.append(
                    {"path": self.path, "headers": dict(self.headers.items()), "body": body}
                )
                status, headers, content = outer.reply()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver():
    r = Receiver()
    yield r
    r.close()


def self_signed(tmp_path, name: str):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / f"{name}.crt", tmp_path / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


# -------------------------------------------------------------------------------- helpers


def err(r) -> str:
    return r.json()["error"]["code"]


async def make_hook(org, client, url, events=EVENT_TYPES) -> dict:
    r = await client.post(
        HOOKS, json={"url": url, "events": list(events)}, headers=org.owner_headers
    )
    assert r.status_code == 201, r.text
    return r.json()


async def run_job(client) -> dict:
    r = await client.post(f"{API}/internal/jobs/deliver-webhooks", headers=JOB)
    assert r.status_code == 200, r.text
    return r.json()


async def rows(owner_conn, event_type=None, endpoint_id=None):
    out = await owner_conn.fetch(
        "SELECT * FROM webhook_deliveries WHERE ($1::text IS NULL OR event_type = $1) "
        "AND ($2::uuid IS NULL OR endpoint_id = $2) ORDER BY created_at, id",
        event_type,
        endpoint_id,
    )
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in out]


async def ping(org, client, hook) -> None:
    r = await client.post(f"{HOOKS}/{hook['id']}/test", headers=org.owner_headers)
    assert r.status_code == 202, r.text


async def make_due(owner_conn):
    await owner_conn.execute(
        "UPDATE webhook_deliveries SET next_attempt_at = now() WHERE status = 'pending'"
    )


def assert_envelope(payload, event_type, org):
    assert set(payload) == {"id", "type", "created_at", "org_id", "data"}
    assert payload["type"] == event_type and payload["org_id"] == org.id
    uuid.UUID(payload["id"])
    datetime.fromisoformat(payload["created_at"])
    text = json.dumps(payload["data"])
    for key in FORBIDDEN_KEYS:
        assert f'"{key}"' not in text, key


async def staffed(org, client):
    office = await make_office(client, org)
    await org.add_user("emp")
    await ready(client, org, "emp", office)
    return office


# ----------------------------------------------------------------------------- management


async def test_create_shows_secret_once_stores_it_encrypted_and_audits(
    org, client, owner_conn, app
):
    hook = await make_hook(org, client, "http://127.0.0.1:9/a", ["person.created"])
    secret = hook["secret"]
    assert secret.startswith("whsec_") and len(secret) > 40
    assert hook["active"] and hook["events"] == ["person.created"]
    assert hook["created_by"] == org.users["owner"]["id"]

    listed = await client.get(HOOKS, headers=org.owner_headers)
    assert [h["id"] for h in listed.json()["items"]] == [hook["id"]]
    assert secret not in listed.text and "secret" not in listed.json()["items"][0]

    row = await owner_conn.fetchrow(
        "SELECT * FROM webhook_endpoints WHERE id = $1::uuid", hook["id"]
    )
    assert secret.encode() not in bytes(row["secret_enc"])
    assert secret not in str(dict(row))
    assert decrypt_secret(app.state.settings, row["id"], bytes(row["secret_enc"])) == secret
    with pytest.raises(DecryptionError):  # bound to its own row
        decrypt_secret(app.state.settings, uuid.uuid4(), bytes(row["secret_enc"]))

    r = await client.patch(
        f"{HOOKS}/{hook['id']}",
        json={"events": ["person.updated", "person.created"], "active": False},
        headers=org.owner_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["events"] == ["person.created", "person.updated"]
    assert not r.json()["active"] and r.json()["disabled_reason"] == "paused"
    r = await client.patch(
        f"{HOOKS}/{hook['id']}", json={"active": True}, headers=org.owner_headers
    )
    assert r.json()["active"] and r.json()["disabled_reason"] is None

    bad = await client.post(
        HOOKS, json={"url": "http://x.test/", "events": ["ping"]}, headers=org.owner_headers
    )
    assert bad.status_code == 422
    bad = await client.post(
        HOOKS,
        json={"url": "ftp://x.test/", "events": ["person.created"]},
        headers=org.owner_headers,
    )
    assert bad.status_code == 400 and err(bad) == "invalid_webhook_url"

    r = await client.delete(f"{HOOKS}/{hook['id']}", headers=org.owner_headers)
    assert r.status_code == 204
    assert (
        await client.delete(f"{HOOKS}/{hook['id']}", headers=org.owner_headers)
    ).status_code == 404
    actions = await owner_conn.fetch(
        "SELECT action FROM audit_log WHERE target_type = 'webhook' ORDER BY at"
    )
    assert [a["action"] for a in actions] == [
        "webhook.create",
        "webhook.update",
        "webhook.update",
        "webhook.delete",
    ]
    assert secret not in str([dict(a) for a in await owner_conn.fetch("SELECT * FROM audit_log")])


async def test_at_most_ten_endpoints(org, client):
    for i in range(10):
        await make_hook(org, client, f"http://127.0.0.1:9/{i}")
    r = await client.post(
        HOOKS,
        json={"url": "http://127.0.0.1:9/x", "events": ["person.created"]},
        headers=org.owner_headers,
    )
    assert r.status_code == 409 and err(r) == "webhook_limit_reached"


async def test_keys_and_non_owners_cannot_manage_webhooks(org, client):
    hook = await make_hook(org, client, "http://127.0.0.1:9/a")
    key = {"Authorization": f"Bearer {(await make_key(org, client))['token']}"}
    await org.add_user("admin", role="admin")
    routes = [
        ("GET", HOOKS),
        ("POST", HOOKS),
        ("PATCH", f"{HOOKS}/{hook['id']}"),
        ("DELETE", f"{HOOKS}/{hook['id']}"),
        ("POST", f"{HOOKS}/{hook['id']}/test"),
        ("GET", f"{HOOKS}/{hook['id']}/deliveries"),
    ]
    body = {"url": "http://127.0.0.1:9/b", "events": ["person.created"]}
    for method, url in routes:
        r = await client.request(method, url, json=body, headers=key)
        assert r.status_code == 403 and err(r) == "user_required", (method, url)
        r = await client.request(method, url, json=body, headers=org.headers["admin"])
        assert r.status_code == 403 and err(r) == "forbidden", (method, url)


# ------------------------------------------------------------------------ signed delivery


async def test_ping_is_delivered_signed_to_a_real_receiver(org, client, owner_conn, receiver):
    hook = await make_hook(org, client, receiver.url, ["person.created"])
    await ping(org, client, hook)
    assert await run_job(client) == {"delivered": 1, "retrying": 0, "failed": 0}

    [got] = receiver.requests
    [row] = await rows(owner_conn, "ping")
    h = got["headers"]
    assert got["path"] == "/hook"
    assert h["Content-Type"] == "application/json"
    assert h["X-Attendify-Event"] == "ping"
    assert h["X-Attendify-Delivery"] == str(row["id"])
    # The documented scheme: t=<unix seconds>,v1=<hex HMAC-SHA256 of "t.body">.
    parts = dict(p.split("=", 1) for p in h["X-Attendify-Signature"].split(","))
    assert abs(int(parts["t"]) - time.time()) < 60
    expected = hmac.new(
        hook["secret"].encode(), parts["t"].encode() + b"." + got["body"], hashlib.sha256
    ).hexdigest()
    assert hmac.compare_digest(parts["v1"], expected)
    payload = json.loads(got["body"])
    assert_envelope(payload, "ping", org)
    assert payload["data"] == {"webhook_id": hook["id"]}
    assert payload == row["payload"]

    assert row["status"] == "delivered" and row["attempts"] == 1 and row["last_status"] == 200
    assert row["delivered_at"] is not None and row["last_error"] is None
    listed = await client.get(f"{HOOKS}/{hook['id']}/deliveries", headers=org.owner_headers)
    [item] = listed.json()["items"]
    assert item["id"] == str(row["id"]) and item["status"] == "delivered"
    assert "payload" not in item
    assert await run_job(client) == {"delivered": 0, "retrying": 0, "failed": 0}


async def test_connects_to_the_vetted_address_with_the_original_host(
    org, client, owner_conn, receiver, dns
):
    # ``hooks.example.test`` exists only in the patched resolver: the request can reach the
    # receiver only through the address vetted by ``send``, never through a second lookup.
    dns["hooks.example.test"] = ["127.0.0.1"]
    hook = await make_hook(org, client, f"http://hooks.example.test:{receiver.port}/x")
    await ping(org, client, hook)
    assert (await run_job(client))["delivered"] == 1
    assert receiver.requests[0]["headers"]["Host"] == f"hooks.example.test:{receiver.port}"


async def test_tls_checks_the_certificate_against_the_hostname(
    org, client, owner_conn, dns, tmp_path, monkeypatch
):
    cert, key = self_signed(tmp_path, "hooks.example.test")
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    tls_receiver = Receiver(server_tls)
    monkeypatch.setattr(
        webhooks, "tls_context", lambda: ssl.create_default_context(cafile=str(cert))
    )
    try:
        dns["hooks.example.test"] = ["127.0.0.1"]
        dns["other.example.test"] = ["127.0.0.1"]
        good = await make_hook(org, client, f"https://hooks.example.test:{tls_receiver.port}/")
        wrong = await make_hook(org, client, f"https://other.example.test:{tls_receiver.port}/")
        await ping(org, client, good)
        await ping(org, client, wrong)
        assert await run_job(client) == {"delivered": 1, "retrying": 1, "failed": 0}
        assert len(tls_receiver.requests) == 1
        assert tls_receiver.requests[0]["headers"]["Host"].startswith("hooks.example.test:")
        [failed] = await rows(owner_conn, endpoint_id=uuid.UUID(wrong["id"]))
        assert failed["last_error"].startswith("connection failed")
    finally:
        tls_receiver.close()


async def test_redirects_are_not_followed(org, client, owner_conn, receiver):
    receiver.reply = lambda: (302, {"Location": receiver.url + "/elsewhere"}, b"")
    hook = await make_hook(org, client, receiver.url)
    await ping(org, client, hook)
    assert (await run_job(client))["retrying"] == 1
    assert [r["path"] for r in receiver.requests] == ["/hook"]
    [row] = await rows(owner_conn)
    assert row["last_status"] == 302 and row["status"] == "pending"


async def test_retry_backoff_then_failed(org, client, owner_conn, receiver):
    receiver.reply = lambda: (500, {}, b"boom " * 2000)
    hook = await make_hook(org, client, receiver.url)
    await ping(org, client, hook)
    expected = [60, 300, 1800, 7200, 21600, 43200, 86400]
    for attempt, delay in enumerate(expected, start=1):
        assert (await run_job(client))["retrying"] == 1
        [row] = await rows(owner_conn)
        assert row["attempts"] == attempt and row["status"] == "pending"
        assert row["last_status"] == 500
        assert row["last_error"].startswith("HTTP 500: boom") and len(row["last_error"]) <= 200
        left = await owner_conn.fetchval(
            "SELECT extract(epoch FROM next_attempt_at - now()) FROM webhook_deliveries"
        )
        assert delay - 10 < left <= delay, (attempt, left)
        assert (await run_job(client))["retrying"] == 0  # not due yet
        await make_due(owner_conn)
    assert await run_job(client) == {"delivered": 0, "retrying": 0, "failed": 1}
    [row] = await rows(owner_conn)
    assert row["status"] == "failed" and row["attempts"] == 8
    await make_due(owner_conn)
    assert (await run_job(client))["failed"] == 0  # a failed row is never retried
    assert len(receiver.requests) == 8
    failures = await owner_conn.fetchval("SELECT consecutive_failures FROM webhook_endpoints")
    assert failures == 8


async def endpoint_row(owner_conn):
    return await owner_conn.fetchrow("SELECT * FROM webhook_endpoints")


def switched_off_mails(mailbox) -> list:
    return [m for m in mailbox.outbox if "switched off" in m.subject]


async def test_a_burst_of_failures_inside_a_day_does_not_deactivate(
    org, client, owner_conn, receiver, mailbox
):
    receiver.reply = lambda: (503, {}, b"")
    hook = await make_hook(org, client, receiver.url, ["person.created"])
    await due_rows(owner_conn, org, hook, 60, "new")  # a short outage during a burst
    for _ in range(40):  # PER_ENDPOINT at a time, so a few runs
        if not (await run_job(client))["retrying"]:
            break
    endpoint = await endpoint_row(owner_conn)
    assert endpoint["consecutive_failures"] == 60 and endpoint["active"]
    first = endpoint["failing_since"]
    assert first is not None and datetime.now(UTC) - first < timedelta(hours=1)
    assert switched_off_mails(mailbox) == []
    # Still queued for: the endpoint keeps receiving events.
    await org.add_user("newbie")
    assert len(await rows(owner_conn, "person.created")) == 1


async def test_a_day_old_streak_deactivates_and_mails_the_owner_once(
    org, client, owner_conn, receiver, mailbox
):
    receiver.reply = lambda: (503, {}, b"")
    hook = await make_hook(org, client, receiver.url, ["person.created"])
    await owner_conn.execute(
        "UPDATE webhook_endpoints SET consecutive_failures = 48, "
        "failing_since = now() - interval '25 hours'"
    )
    await ping(org, client, hook)
    assert (await run_job(client))["retrying"] == 1
    endpoint = await endpoint_row(owner_conn)
    assert endpoint["active"] and endpoint["consecutive_failures"] == 49
    assert switched_off_mails(mailbox) == []
    await make_due(owner_conn)
    await due_rows(owner_conn, org, hook, 1, "new")  # two failures in the same run
    await run_job(client)
    endpoint = await endpoint_row(owner_conn)
    assert not endpoint["active"] and endpoint["consecutive_failures"] >= 50
    assert "24 hours" in endpoint["disabled_reason"]
    audit = await owner_conn.fetchrow(
        "SELECT * FROM audit_log WHERE action = 'webhook.deactivated'"
    )
    assert audit["actor_kind"] == "system" and str(audit["target_id"]) == hook["id"]

    [mail] = switched_off_mails(mailbox)
    assert mail.to == org.owner_email
    assert receiver.url in mail.body and "/integrations" in mail.body
    assert "failed" in mail.body and hook["secret"] not in mail.body and "{" not in mail.body

    # Inactive: no new rows, pending ones are held, and a test is refused.
    await org.add_user("newbie")
    assert await rows(owner_conn, "person.created") == []
    await make_due(owner_conn)
    assert (await run_job(client))["retrying"] == 0
    assert len(switched_off_mails(mailbox)) == 1
    r = await client.post(f"{HOOKS}/{hook['id']}/test", headers=org.owner_headers)
    assert r.status_code == 409 and err(r) == "webhook_inactive"

    r = await client.patch(
        f"{HOOKS}/{hook['id']}", json={"active": True}, headers=org.owner_headers
    )
    assert r.json()["consecutive_failures"] == 0 and r.json()["disabled_reason"] is None
    assert (await endpoint_row(owner_conn))["failing_since"] is None


async def test_fifty_failures_alone_or_a_day_alone_do_not_deactivate(
    org, client, owner_conn, receiver
):
    receiver.reply = lambda: (503, {}, b"")
    hook = await make_hook(org, client, receiver.url, ["person.created"])
    await owner_conn.execute(
        "UPDATE webhook_endpoints SET consecutive_failures = 3, "
        "failing_since = now() - interval '3 days'"
    )
    await ping(org, client, hook)
    await run_job(client)
    endpoint = await endpoint_row(owner_conn)
    assert endpoint["active"] and endpoint["consecutive_failures"] == 4
    # The streak's start is kept, not moved by later failures.
    assert datetime.now(UTC) - endpoint["failing_since"] > timedelta(days=2)


async def test_a_success_resets_the_count_and_the_streak(org, client, owner_conn, receiver):
    hook = await make_hook(org, client, receiver.url, ["person.created"])
    await owner_conn.execute(
        "UPDATE webhook_endpoints SET consecutive_failures = 70, "
        "failing_since = now() - interval '20 hours'"
    )
    await ping(org, client, hook)
    assert (await run_job(client))["delivered"] == 1
    endpoint = await endpoint_row(owner_conn)
    assert endpoint["consecutive_failures"] == 0 and endpoint["failing_since"] is None
    assert endpoint["active"]


async def test_control_characters_in_a_response_are_stripped_and_counted(
    org, client, owner_conn, receiver
):
    receiver.reply = lambda: (500, {}, b"bad\x00body\x01\x1b[0m\x7f \xff ok")
    hook = await make_hook(org, client, receiver.url)
    await ping(org, client, hook)
    assert (await run_job(client))["retrying"] == 1
    [row] = await rows(owner_conn)
    assert row["attempts"] == 1 and row["last_status"] == 500
    assert row["last_error"] == "HTTP 500: badbody[0m \ufffd ok"
    assert (await endpoint_row(owner_conn))["consecutive_failures"] == 1


async def test_an_unstorable_error_is_still_a_counted_attempt(
    org, client, owner_conn, receiver, monkeypatch
):
    receiver.reply = lambda: (500, {}, b"nul\x00here")
    monkeypatch.setattr(webhooks, "printable", lambda text: text)  # let the NUL reach the column
    hook = await make_hook(org, client, receiver.url)
    await ping(org, client, hook)
    assert (await run_job(client))["retrying"] == 1
    [row] = await rows(owner_conn)
    assert row["attempts"] == 1 and row["status"] == "pending"
    assert (
        row["last_error"].startswith("unrecordable response (") and "nul" not in row["last_error"]
    )
    assert (await endpoint_row(owner_conn))["consecutive_failures"] == 1
    assert (await run_job(client))["retrying"] == 0  # backed off, not re-sent at once


async def test_a_crashed_claim_becomes_due_again(org, client, owner_conn, app):
    hook = await make_hook(org, client, "http://127.0.0.1:9/a")
    await ping(org, client, hook)
    [claimed] = await job.claim(app.state.db, 10)  # the run "dies" before recording anything
    assert await job.claim(app.state.db, 10) == []  # leased: a concurrent run skips it
    await owner_conn.execute(
        "UPDATE webhook_deliveries SET next_attempt_at = next_attempt_at - $1::interval",
        job.LEASE,
    )
    [again] = await job.claim(app.state.db, 10)
    assert again.id == claimed.id and again.attempts == 0


# ------------------------------------------------------------------------------- the outbox


async def test_person_events(org, client, owner_conn):
    await make_hook(
        org, client, "http://127.0.0.1:9/a", ["person.created", "person.updated", "person.disabled"]
    )
    await client.post(f"{API}/departments", json={"name": "Ops"}, headers=org.owner_headers)
    office = await make_office(client, org)
    boss = await org.add_user("boss", role="manager")
    await client.patch(
        f"{API}/people/{boss['id']}", json={"external_id": "HR-1"}, headers=org.owner_headers
    )
    depts = (await client.get(f"{API}/departments", headers=org.owner_headers)).json()
    r = await client.post(
        f"{API}/people",
        json={
            "name": "Asha",
            "email": f"asha.{org.slug}@example.com",
            "external_id": "HR-2",
            "manager_id": boss["id"],
            "department_id": depts[0]["id"],
            "office_id": office["id"],
        },
        headers=org.owner_headers,
    )
    asha = r.json()
    [created] = [
        d
        for d in await rows(owner_conn, "person.created")
        if d["payload"]["data"]["user_id"] == asha["id"]
    ]
    assert_envelope(created["payload"], "person.created", org)
    assert created["payload"]["data"] == {
        "user_id": asha["id"],
        "employee_code": asha["employee_code"],
        "external_id": "HR-2",
        "name": "Asha",
        "email": f"asha.{org.slug}@example.com",
        "status": "invited",
        "role_key": "employee",
        "department": "Ops",
        "office": "HQ",
        "manager_external_id": "HR-1",
    }
    before = len(await rows(owner_conn, "person.updated"))
    r = await client.patch(
        f"{API}/people/{asha['id']}", json={"name": "Asha R"}, headers=org.owner_headers
    )
    assert r.status_code == 200
    updated = await rows(owner_conn, "person.updated")
    assert len(updated) == before + 1 and updated[-1]["payload"]["data"]["name"] == "Asha R"
    # A PATCH that changes nothing emits nothing.
    await client.patch(
        f"{API}/people/{asha['id']}", json={"name": "Asha R"}, headers=org.owner_headers
    )
    assert len(await rows(owner_conn, "person.updated")) == before + 1
    r = await client.post(f"{API}/people/{asha['id']}/disable", headers=org.owner_headers)
    assert r.status_code == 200
    [disabled] = await rows(owner_conn, "person.disabled")
    assert disabled["payload"]["data"]["status"] == "disabled"
    assert disabled["payload"]["data"]["user_id"] == asha["id"]


async def test_bulk_sync_emits_and_a_rolled_back_row_leaves_no_event(org, client, owner_conn):
    await make_hook(org, client, "http://127.0.0.1:9/a", ["person.created", "person.updated"])
    owner = org.users["owner"]
    await client.patch(
        f"{API}/people/{owner['id']}", json={"external_id": "HR-0"}, headers=org.owner_headers
    )
    assert len(await rows(owner_conn, "person.updated")) == 1
    r = await client.put(
        f"{API}/people/bulk",
        json={
            "send_invites": False,
            "people": [
                {"external_id": "HR-9", "name": "Nina", "email": f"nina.{org.slug}@example.com"},
                # Renamed (an update is emitted inside the row's savepoint), then disabling
                # yourself fails, so the savepoint rolls back -- and the event with it.
                {
                    "external_id": "HR-0",
                    "name": "Renamed",
                    "email": org.owner_email,
                    "active": False,
                },
            ],
        },
        headers=org.owner_headers,
    )
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert [x["status"] for x in results] == ["created", "error"]
    assert results[1]["error"]["code"] == "cannot_disable_self"
    [created] = await rows(owner_conn, "person.created")
    assert created["payload"]["data"]["external_id"] == "HR-9"
    updated = await rows(owner_conn, "person.updated")
    assert len(updated) == 1 and updated[0]["payload"]["data"]["name"] != "Renamed"


async def test_check_in_check_out_and_automatic_check_out(org, client, owner_conn, monkeypatch):
    await staffed(org, client)
    await make_hook(
        org, client, "http://127.0.0.1:9/a", ["attendance.checked_in", "attendance.checked_out"]
    )
    emp = org.users["emp"]
    assert (await check_in(client, org, "emp")).status_code == 201
    assert (await check_out(client, org, "emp")).status_code == 200
    [cin] = await rows(owner_conn, "attendance.checked_in")
    [cout] = await rows(owner_conn, "attendance.checked_out")
    assert_envelope(cin["payload"], "attendance.checked_in", org)
    assert_envelope(cout["payload"], "attendance.checked_out", org)
    data = cin["payload"]["data"]
    assert set(data) == {
        "user_id",
        "employee_code",
        "external_id",
        "office",
        "day",
        "at",
        "session_id",
        "remote",
    }
    assert data["user_id"] == emp["id"] and data["office"] == "HQ" and data["remote"] is False
    assert date.fromisoformat(data["day"]) and datetime.fromisoformat(data["at"])
    assert cout["payload"]["data"]["automatic"] is False
    assert cout["payload"]["data"]["session_id"] == data["session_id"]

    clock = Clock(monkeypatch)
    assert (await check_in(client, org, "emp")).status_code == 201
    clock.advance(minutes=20)
    r = await client.post(f"{API}/internal/jobs/close-stale-sessions", headers=JOB)
    assert r.json()["closed"] == 1
    auto = (await rows(owner_conn, "attendance.checked_out"))[-1]["payload"]["data"]
    assert auto["automatic"] is True and auto["reason"] == "stale"


async def test_corrections_voids_and_decided_requests(org, client, owner_conn):
    await staffed(org, client)
    await make_hook(
        org, client, "http://127.0.0.1:9/a", ["attendance.day_corrected", "request.decided"]
    )
    emp = org.users["emp"]
    today = datetime.now(UTC).date()
    r = await client.post(
        f"{API}/attendance/corrections/intervals",
        json={
            "user_id": emp["id"],
            "start": f"{today}T00:05:00Z",
            "end": f"{today}T00:35:00Z",
            "reason": "forgot the phone",
        },
        headers=org.owner_headers,
    )
    assert r.status_code == 201, r.text
    [corrected] = await rows(owner_conn, "attendance.day_corrected")
    assert_envelope(corrected["payload"], "attendance.day_corrected", org)
    data = corrected["payload"]["data"]
    assert data["cause"] == "correction" and data["day"] == str(today)
    assert data["worked_minutes"] == 30 and data["user_id"] == emp["id"]
    stored = await owner_conn.fetchrow(
        "SELECT status, worked_minutes FROM attendance_days WHERE user_id = $1::uuid", emp["id"]
    )
    assert (data["status"], data["worked_minutes"]) == (stored["status"], stored["worked_minutes"])
    r = await client.post(
        f"{API}/attendance/corrections/void",
        json={"event_id": r.json()["id"], "reason": "wrong person"},
        headers=org.owner_headers,
    )
    assert r.status_code == 201, r.text
    voided = (await rows(owner_conn, "attendance.day_corrected"))[-1]["payload"]["data"]
    assert voided["cause"] == "void" and voided["worked_minutes"] == 0

    leave = {
        "kind": "leave",
        "start_date": "2099-01-05",
        "end_date": "2099-01-06",
        "reason": "trip",
    }
    ids = []
    for _ in range(2):
        r = await client.post(f"{API}/requests", json=leave, headers=org.headers["emp"])
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
        leave = {**leave, "start_date": "2099-02-05", "end_date": "2099-02-05"}
    for request_id, action in zip(ids, ("approve", "reject"), strict=True):
        r = await client.post(
            f"{API}/requests/{request_id}/decision",
            json={"action": action},
            headers=org.owner_headers,
        )
        assert r.status_code == 200, r.text
    decided = [d["payload"]["data"] for d in await rows(owner_conn, "request.decided")]
    assert [(d["request_id"], d["status"]) for d in decided] == [
        (ids[0], "approved"),
        (ids[1], "rejected"),
    ]
    assert decided[0]["kind"] == "leave" and decided[0]["user_id"] == emp["id"]
    leave_days = [
        d["payload"]["data"]
        for d in await rows(owner_conn, "attendance.day_corrected")
        if d["payload"]["data"]["cause"] == "request"
    ]
    assert sorted((d["day"], d["status"]) for d in leave_days) == [
        ("2099-01-05", "on_leave"),
        ("2099-01-06", "on_leave"),
    ]


async def test_period_locked(org, client, owner_conn):
    await make_hook(org, client, "http://127.0.0.1:9/a", ["attendance.period_locked"])
    day = (datetime.now(UTC) - timedelta(days=3)).date()
    r = await client.put(
        f"{API}/orgs/current/attendance-lock",
        json={"locked_through": str(day)},
        headers=org.owner_headers,
    )
    assert r.status_code == 200, r.text
    r = await client.put(
        f"{API}/orgs/current/attendance-lock",
        json={"locked_through": None},
        headers=org.owner_headers,
    )
    assert r.status_code == 200, r.text
    events = [d["payload"] for d in await rows(owner_conn, "attendance.period_locked")]
    assert_envelope(events[0], "attendance.period_locked", org)
    assert [e["data"] for e in events] == [
        {"locked_through": str(day), "previous_locked_through": None},
        {"locked_through": None, "previous_locked_through": str(day)},
    ]


async def test_one_event_id_for_every_endpoint_and_only_subscribers_get_rows(
    org, client, owner_conn
):
    a = await make_hook(org, client, "http://127.0.0.1:9/a", ["person.created"])
    b = await make_hook(org, client, "http://127.0.0.1:9/b", ["person.created", "person.updated"])
    await make_hook(org, client, "http://127.0.0.1:9/c", ["person.disabled"])
    paused = await make_hook(org, client, "http://127.0.0.1:9/d", ["person.created"])
    await client.patch(f"{HOOKS}/{paused['id']}", json={"active": False}, headers=org.owner_headers)
    await org.add_user("emp")
    created = await rows(owner_conn, "person.created")
    assert {str(r["endpoint_id"]) for r in created} == {a["id"], b["id"]}
    assert len({r["event_id"] for r in created}) == 1
    assert created[0]["payload"] == created[1]["payload"]


async def test_events_never_cross_organizations(make_org, client, owner_conn, receiver):
    a, b = await make_org("Alpha"), await make_org("Beta")
    hook_a = await make_hook(a, client, receiver.url, ["person.created"])
    hook_b = await make_hook(b, client, receiver.url + "/b", ["person.created"])
    await a.add_user("emp")
    created = await rows(owner_conn, "person.created")
    assert [str(r["endpoint_id"]) for r in created] == [hook_a["id"]]
    assert [str(r["org_id"]) for r in created] == [a.id]
    await run_job(client)
    assert [r["path"] for r in receiver.requests] == ["/hook"]
    # B cannot see, change, test or read A's webhook.
    for method, url in (
        ("PATCH", f"{HOOKS}/{hook_a['id']}"),
        ("DELETE", f"{HOOKS}/{hook_a['id']}"),
        ("POST", f"{HOOKS}/{hook_a['id']}/test"),
        ("GET", f"{HOOKS}/{hook_a['id']}/deliveries"),
    ):
        r = await client.request(method, url, json={"active": False}, headers=b.owner_headers)
        assert r.status_code == 404, (method, url)
    listed = (await client.get(HOOKS, headers=b.owner_headers)).json()["items"]
    assert [h["id"] for h in listed] == [hook_b["id"]]


async def test_retention_removes_rows_older_than_30_days(org, client, owner_conn):
    hook = await make_hook(org, client, "http://127.0.0.1:9/a")
    for _ in range(5):
        await ping(org, client, hook)
    ids = [r["id"] for r in await rows(owner_conn)]
    changes = [
        "status = 'delivered', delivered_at = now() - interval '31 days'",  # removed
        "status = 'delivered', delivered_at = now() - interval '29 days'",  # kept
        "status = 'failed', created_at = now() - interval '31 days'",  # removed
        "created_at = now() - interval '31 days'",  # pending, held (paused endpoint): removed
        "created_at = now() - interval '29 days'",  # pending: kept
    ]
    for row_id, change in zip(ids, changes, strict=True):
        await owner_conn.execute(f"UPDATE webhook_deliveries SET {change} WHERE id = $1", row_id)
    r = await client.post(f"{API}/internal/jobs/retention", headers=JOB)
    assert r.status_code == 200 and r.json()["webhook_deliveries_deleted"] == 3
    assert {r["id"] for r in await rows(owner_conn)} == {ids[1], ids[4]}


# ------------------------------------------------------------------------------------- SSRF


def test_the_switch_is_off_only_in_development_and_tests(cluster):
    for name in ("production", "staging", "prod", "Production", "developmnet", ""):
        assert make_settings(cluster, environment=name).webhook_urls_strict, name
    assert not make_settings(cluster).webhook_urls_strict  # "test"
    assert not make_settings(cluster, environment="development").webhook_urls_strict


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",
        "169.254.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "239.1.1.1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1",
        "fd00:ec2::254",
        "fc00::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "2002:a00:1::1",  # 6to4 of 10.0.0.1
        "64:ff9b::808:808",  # NAT64 range: never a direct destination
        "::7f00:1",  # IPv4-compatible (deprecated) form
        "fe80::1%eth0",
    ],
)
def test_blocked_addresses(address):
    assert not address_allowed(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "8.8.8.8", "2606:4700::1111"])
def test_public_addresses(address):
    assert address_allowed(address)
    assert ipaddress.ip_address(address)


async def test_ssrf_refused_at_save_when_strict(org, client, strict, dns):
    dns["private.example.test"] = ["10.1.2.3"]
    dns["mixed.example.test"] = ["93.184.215.14", "192.168.0.10"]
    dns["mapped.example.test"] = ["::ffff:127.0.0.1"]
    dns["public.example.test"] = ["93.184.215.14", "2606:4700::1111"]
    for url in (
        "http://public.example.test/",  # https only
        "https://127.0.0.1/",
        "https://localhost.invalid@127.0.0.1/",
        "https://10.0.0.1:8443/",
        "https://169.254.169.254/latest/meta-data/",
        "https://[fd00:ec2::254]/",
        "https://[::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://100.64.1.1/",
        "https://private.example.test/",
        "https://mixed.example.test/",
        "https://mapped.example.test/",
        "https://user:pw@public.example.test/",
    ):
        r = await client.post(
            HOOKS, json={"url": url, "events": ["person.created"]}, headers=org.owner_headers
        )
        assert r.status_code == 400 and err(r) == "invalid_webhook_url", url
    hook = await make_hook(org, client, "https://public.example.test:8443/in")
    r = await client.patch(
        f"{HOOKS}/{hook['id']}",
        json={"url": "https://private.example.test/"},
        headers=org.owner_headers,
    )
    assert r.status_code == 400 and err(r) == "invalid_webhook_url"


async def test_ssrf_refused_at_delivery_when_strict(org, client, owner_conn, receiver, monkeypatch):
    hook = await make_hook(org, client, receiver.url)  # saved while local testing is allowed
    await ping(org, client, hook)
    monkeypatch.setattr(Settings, "webhook_urls_strict", property(lambda self: True))
    assert (await run_job(client))["retrying"] == 1
    assert receiver.requests == []
    [row] = await rows(owner_conn)
    assert row["last_error"] == "address not allowed" and row["last_status"] is None


async def test_dns_rebinding_is_refused(org, client, owner_conn, receiver, strict, dns):
    answers = iter([["93.184.215.14"], ["127.0.0.1"]])
    dns["rebind.example.test"] = lambda: next(answers)
    hook = await make_hook(org, client, f"https://rebind.example.test:{receiver.port}/hook")
    await ping(org, client, hook)
    assert (await run_job(client))["retrying"] == 1
    assert receiver.requests == []
    [row] = await rows(owner_conn)
    assert row["last_error"] == "address not allowed"


# ------------------------------------------------------------------- fairness and limits


async def due_rows(owner_conn, org, hook, count: int, age: str) -> None:
    await owner_conn.execute(
        "INSERT INTO webhook_deliveries (org_id, endpoint_id, event_id, event_type, payload, "
        "next_attempt_at) SELECT $1::uuid, $2::uuid, gen_random_uuid(), 'ping', '{}'::jsonb, "
        "now() - $4::interval FROM generate_series(1, $3)",
        org.id,
        hook["id"],
        count,
        timedelta(hours=1) if age == "old" else timedelta(minutes=1),
    )


async def test_one_endpoint_cannot_take_the_whole_batch(make_org, client, owner_conn, app):
    a, b = await make_org("Alpha"), await make_org("Beta")
    slow = await make_hook(a, client, "http://127.0.0.1:9/slow")
    other = await make_hook(b, client, "http://127.0.0.1:9/other")
    await due_rows(owner_conn, a, slow, 30, "old")  # the oldest rows all belong to one endpoint
    await due_rows(owner_conn, b, other, 3, "new")
    claimed = await job.claim(app.state.db, 10)
    per_endpoint = Counter(str(r.endpoint_id) for r in claimed)
    assert per_endpoint == {slow["id"]: 2, other["id"]: 2}
    # What this run already has in flight counts against an endpoint's share.
    claimed = await job.claim(app.state.db, 10, {uuid.UUID(slow["id"]): 1})
    assert Counter(str(r.endpoint_id) for r in claimed) == {slow["id"]: 1, other["id"]: 1}
    claimed = await job.claim(app.state.db, 10, {uuid.UUID(slow["id"]): 2})
    assert claimed == []


async def test_held_rows_are_never_candidates(make_org, client, owner_conn, app):
    a, b = await make_org("Alpha"), await make_org("Beta")
    live = await make_hook(a, client, "http://127.0.0.1:9/live")
    paused = await make_hook(a, client, "http://127.0.0.1:9/paused")
    suspended = await make_hook(b, client, "http://127.0.0.1:9/suspended")
    r = await client.patch(
        f"{HOOKS}/{paused['id']}", json={"active": False}, headers=a.owner_headers
    )
    assert r.status_code == 200
    await owner_conn.execute("UPDATE organizations SET status = 'suspended' WHERE id = $1", b.id)
    # The held rows are the oldest: if they were ranked they would crowd out the live one.
    await due_rows(owner_conn, a, paused, 5, "old")
    await due_rows(owner_conn, b, suspended, 5, "old")
    await due_rows(owner_conn, a, live, 1, "new")
    claimed = await job.claim(app.state.db, 1)
    assert [str(r.endpoint_id) for r in claimed] == [live["id"]]
    assert await job.claim(app.state.db, 10) == []


async def test_a_slow_endpoint_does_not_hold_up_the_others(
    make_org, client, owner_conn, receiver, monkeypatch
):
    a, b = await make_org("Alpha"), await make_org("Beta")
    slow = await make_hook(a, client, "http://127.0.0.1:9/slow")
    fast = await make_hook(b, client, receiver.url)
    await due_rows(owner_conn, a, slow, 20, "old")
    await due_rows(owner_conn, b, fast, 20, "new")
    real_send = webhooks.send

    async def send(url, *args, **kw):
        if url.endswith("/slow"):
            await asyncio.sleep(1)
            return 200, None
        return await real_send(url, *args, **kw)

    monkeypatch.setattr(webhooks, "send", send)
    monkeypatch.setattr(job, "CLAIM_BUDGET_SECONDS", 1.5)
    result = await run_job(client)
    # Two slow posts at a time for ~1.5 s; the other eight slots keep the fast endpoint moving.
    assert len(receiver.requests) == 20
    assert 20 + 2 <= result["delivered"] <= 20 + 4


async def test_test_pings_are_rate_limited_per_organization(make_org, client):
    a, b = await make_org("Alpha"), await make_org("Beta")
    hook_a = await make_hook(a, client, "http://127.0.0.1:9/a")
    hook_b = await make_hook(b, client, "http://127.0.0.1:9/b")
    for _ in range(5):
        await ping(a, client, hook_a)
    r = await client.post(f"{HOOKS}/{hook_a['id']}/test", headers=a.owner_headers)
    assert r.status_code == 429 and err(r) == "rate_limited" and "Retry-After" in r.headers
    await ping(b, client, hook_b)  # another organization is not affected


async def test_response_read_is_capped():
    consumed = 0

    async def chunks():
        nonlocal consumed
        for _ in range(1000):
            consumed += 1
            yield b"x" * 1024

    got = await webhooks.read_capped(chunks())
    assert len(got) == webhooks.MAX_RESPONSE_BYTES == 4096
    assert consumed == 4  # the rest of the body is never read


class SlowServer:
    """Answers after ``delay`` seconds, or sends a 500 whose body trickles in a byte at a time."""

    def __init__(self, *, delay: float = 0, trickle: int = 0) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                try:
                    time.sleep(delay)
                    self.send_response(500 if trickle else 200)
                    self.send_header("Content-Length", str(trickle))
                    self.end_headers()
                    for _ in range(trickle):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.2)
                except OSError:
                    pass  # the client gave up, as it should

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.parametrize("behaviour", [{"delay": 3}, {"trickle": 15}])
async def test_the_whole_exchange_has_one_time_limit(behaviour):
    server = SlowServer(**behaviour)
    try:
        started = time.monotonic()
        result = await webhooks.send(server.url, b"{}", {}, strict=False, timeout=0.5)
        assert result == (None, "timeout")
        assert time.monotonic() - started < 1.5
    finally:
        server.close()


async def test_save_time_lookup_has_a_time_limit(org, client, monkeypatch):
    async def slow(host, port):
        await asyncio.sleep(5)
        return ["93.184.215.14"]

    monkeypatch.setattr(webhooks, "resolve", slow)
    monkeypatch.setattr(webhooks, "RESOLVE_TIMEOUT_SECONDS", 0.2)
    r = await client.post(
        HOOKS,
        json={"url": "http://slow.example.test/", "events": ["person.created"]},
        headers=org.owner_headers,
    )
    assert r.status_code == 400 and err(r) == "invalid_webhook_url"


# ---------------------------------------------------------------------- odd job states


async def test_an_endpoint_deleted_mid_flight_is_dropped_quietly(org, client, owner_conn, app):
    hook = await make_hook(org, client, "http://127.0.0.1:9/a")
    await ping(org, client, hook)
    await ping(org, client, hook)
    claimed = await job.claim(app.state.db, 10)
    assert len(claimed) == 2
    r = await client.delete(f"{HOOKS}/{hook['id']}", headers=org.owner_headers)
    assert r.status_code == 204
    kw = {"settings": app.state.settings, "outbox": Outbox()}
    assert await job._record(app.state.db, claimed[0], None, "timeout", **kw) is None
    assert await job._record(app.state.db, claimed[1], 200, None, **kw) == "delivered"
    assert await rows(owner_conn) == []


async def test_an_error_before_sending_is_a_recorded_attempt(
    org, client, owner_conn, receiver, monkeypatch
):
    hook = await make_hook(org, client, receiver.url)
    await ping(org, client, hook)

    def broken(payload):
        raise ValueError(f"cannot encode {hook['secret']}")

    monkeypatch.setattr(webhooks, "encode_body", broken)
    assert (await run_job(client))["retrying"] == 1
    [row] = await rows(owner_conn)
    assert row["attempts"] == 1 and row["last_error"] == "delivery error (ValueError)"
    assert receiver.requests == []


async def test_accepting_an_invite_emits_person_updated(org, client, owner_conn):
    await make_hook(org, client, "http://127.0.0.1:9/a", ["person.updated"])
    emp = await org.add_user("emp")  # created invited, then the invite is accepted
    [updated] = await rows(owner_conn, "person.updated")
    assert updated["payload"]["data"]["user_id"] == emp["id"]
    assert updated["payload"]["data"]["status"] == "active"
