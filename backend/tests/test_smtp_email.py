import smtplib
import ssl

import pytest

from app.core.config import Settings
from app.core.email import EmailMessage, Outbox, SmtpEmailSender, build_email_sender


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.calls: list[tuple] = [("connect", host, port)]
        self.context = context
        self.sent = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.calls.append(("starttls",))
        self.starttls_context = context

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg):
        self.sent.append(msg)

    def quit(self):
        self.calls.append(("quit",))

    def close(self):
        pass


def smtp_settings(**kw) -> Settings:
    kw.setdefault("smtp_host", "mail.example.com")
    return Settings(
        email_backend="smtp",
        smtp_username="u",
        smtp_password="p",
        email_from="Attendify <hr@example.com>",
        **kw,
    )


async def test_smtp_sends_one_message_with_starttls_and_login(monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    sender = build_email_sender(smtp_settings())
    assert isinstance(sender, SmtpEmailSender)
    await sender.send(EmailMessage("a@b.test", "Hello", "link https://x/t"))
    (smtp,) = FakeSMTP.instances
    assert smtp.calls == [("connect", "mail.example.com", 587), ("starttls",), ("login", "u", "p")]
    (msg,) = smtp.sent
    assert (msg["To"], msg["From"], msg["Subject"]) == (
        "a@b.test",
        "Attendify <hr@example.com>",
        "Hello",
    )
    assert isinstance(smtp.starttls_context, ssl.SSLContext)
    assert smtp.starttls_context.verify_mode == ssl.CERT_REQUIRED
    assert msg.get_content().strip() == "link https://x/t"


async def test_smtp_port_465_uses_implicit_tls(monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    await SmtpEmailSender(smtp_settings(smtp_port=465)).send(EmailMessage("a@b.test", "s", "b"))
    assert ("starttls",) not in FakeSMTP.instances[0].calls
    assert isinstance(FakeSMTP.instances[0].context, ssl.SSLContext)


async def test_smtp_refuses_plaintext_login_except_on_loopback(monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    message = EmailMessage("a@b.test", "s", "b")
    with pytest.raises(RuntimeError, match="unencrypted"):
        await SmtpEmailSender(smtp_settings(smtp_starttls=False)).send(message)
    assert not FakeSMTP.instances
    local = smtp_settings(smtp_starttls=False, smtp_host="localhost")
    await SmtpEmailSender(local).send(message)
    assert FakeSMTP.instances[-1].sent


async def test_smtp_failure_logs_domain_and_class_only(monkeypatch, caplog):
    class Boom(FakeSMTP):
        def send_message(self, msg):
            raise smtplib.SMTPException("secret-token-123")

    monkeypatch.setattr(smtplib, "SMTP", Boom)
    with pytest.raises(smtplib.SMTPException):
        await SmtpEmailSender(smtp_settings()).send(
            EmailMessage("a@b.test", "s", "secret-token-123")
        )
    assert "b.test" in caplog.text and "SMTPException" in caplog.text
    assert "secret-token-123" not in caplog.text and "a@b.test" not in caplog.text


def test_production_refuses_console_backend(monkeypatch):
    monkeypatch.setenv("FACE_PASSIVE_LIVENESS", "off")  # also required in production
    prod = {
        "environment": "production",
        "jwt_secret": "x" * 32,
        "data_key": "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=",
    }
    with pytest.raises(RuntimeError, match="EMAIL_BACKEND"):
        Settings(**prod).assert_production_ready()
    with pytest.raises(RuntimeError, match="SMTP_HOST"):
        Settings(**prod, email_backend="smtp").assert_production_ready()
    Settings(**prod, email_backend="smtp", smtp_host="smtp.b.test").assert_production_ready()
    with pytest.raises(RuntimeError, match="SMTP_HOST"):
        Settings(**prod, email_backend="smtp", smtp_host="   ").assert_production_ready()


BAD, OTHER = "nobody" + "@bad.test", "c" + "@d.test"


def batch(n: int, bad: str | None = None) -> list[EmailMessage]:
    out = [EmailMessage(f"p{i}@ok{i}.test", f"s{i}", f"token-{i}") for i in range(n)]
    if bad is not None:
        out[1] = EmailMessage(bad, "s", "secret-token-bad")
    return out


async def test_outbox_sends_many_messages_over_one_connection(monkeypatch):
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    outbox = Outbox(list(batch(25)))
    await outbox.flush(SmtpEmailSender(smtp_settings()))
    (smtp,) = FakeSMTP.instances
    assert smtp.calls[-1] == ("quit",)
    assert [m["To"] for m in smtp.sent] == [f"p{i}@ok{i}.test" for i in range(25)]
    assert smtp.calls == [
        ("connect", "mail.example.com", 587),
        ("starttls",),
        ("login", "u", "p"),
        ("quit",),
    ]
    assert outbox.messages == []


async def test_one_refused_recipient_does_not_stop_the_batch(monkeypatch, caplog):
    class Refusing(FakeSMTP):
        def send_message(self, msg):
            if msg["To"] == BAD:
                raise smtplib.SMTPRecipientsRefused({msg["To"]: (550, b"no such user")})
            super().send_message(msg)

    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", Refusing)
    await Outbox(batch(5, bad=BAD)).flush(SmtpEmailSender(smtp_settings()))
    (smtp,) = FakeSMTP.instances
    assert smtp.calls[-1] == ("quit",)
    assert [m["To"] for m in smtp.sent] == [
        "p0@ok0.test",
        "p2@ok2.test",
        "p3@ok3.test",
        "p4@ok4.test",
    ]
    assert "bad.test" in caplog.text and "SMTPRecipientsRefused" in caplog.text
    assert "Could not send" not in caplog.text
    assert BAD not in caplog.text and "secret-token" not in caplog.text


async def test_a_dropped_connection_is_reopened_once(monkeypatch, caplog):
    class Dropping(FakeSMTP):
        def send_message(self, msg):
            if len(FakeSMTP.instances) == 1 and len(self.sent) == 2:
                raise smtplib.SMTPServerDisconnected("gone")
            super().send_message(msg)

    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", Dropping)
    await Outbox(batch(6)).flush(SmtpEmailSender(smtp_settings()))
    first, second = FakeSMTP.instances
    # The message that met the dropped connection is sent again on the new one: nothing is lost.
    assert len(first.sent) == 2 and len(second.sent) == 4
    assert "SMTPServerDisconnected" not in caplog.text


async def test_outbox_failure_logs_the_domain_only(caplog):
    class Failing:
        async def send(self, message):
            raise RuntimeError("secret-token-123")

    await Outbox([EmailMessage(OTHER, "s", "secret-token-123")]).flush(Failing())
    assert "d.test" in caplog.text and "RuntimeError" in caplog.text
    assert OTHER not in caplog.text and "secret-token-123" not in caplog.text
