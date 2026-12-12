import smtplib
import ssl

import pytest

from app.core.config import Settings
from app.core.email import EmailMessage, SmtpEmailSender, build_email_sender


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


def test_production_refuses_console_backend():
    prod = {
        "environment": "production",
        "jwt_secret": "x" * 32,
        "data_key": "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=",
    }
    with pytest.raises(RuntimeError, match="EMAIL_BACKEND"):
        Settings(**prod).assert_production_ready()
    Settings(**prod, email_backend="smtp").assert_production_ready()
