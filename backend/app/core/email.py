"""Outgoing email behind a small interface (console in dev, capture in tests, SES/Resend later)."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage as MimeMessage
from typing import Protocol

from .config import Settings

logger = logging.getLogger("attendify.email")


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    body: str


class EmailSender(Protocol):
    async def send(self, message: EmailMessage) -> None: ...


class ConsoleEmailSender:
    async def send(self, message: EmailMessage) -> None:
        logger.info("EMAIL to=%s subject=%s\n%s", message.to, message.subject, message.body)


class CapturingEmailSender:
    """Keeps every message in memory so tests can read tokens out of them."""

    def __init__(self) -> None:
        self.outbox: list[EmailMessage] = []

    async def send(self, message: EmailMessage) -> None:
        self.outbox.append(message)

    def to(self, address: str) -> list[EmailMessage]:
        return [m for m in self.outbox if m.to.lower() == address.lower()]


LOOPBACK = ("localhost", "127.0.0.1", "::1")  # local mail catchers may skip TLS


def _domain(address: str) -> str:
    return address.rpartition("@")[2]


def _log_failure(message: EmailMessage, exc: BaseException) -> None:
    # Never the message or the full address: the body carries live tokens.
    logger.error("SMTP send failed to_domain=%s error=%s", _domain(message.to), type(exc).__name__)


class SmtpEmailSender:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _mime(self, message: EmailMessage) -> MimeMessage:
        mime = MimeMessage()
        mime["From"], mime["To"] = self.settings.email_from, message.to
        mime["Subject"] = message.subject
        mime.set_content(message.body)
        return mime

    def _connect(self) -> smtplib.SMTP:
        s = self.settings
        ctx = ssl.create_default_context()  # verifies the certificate and hostname
        implicit = s.smtp_port == 465
        if s.smtp_username and not (implicit or s.smtp_starttls) and s.smtp_host not in LOOPBACK:
            raise RuntimeError("Refusing SMTP login over an unencrypted connection")
        if implicit:
            client = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=15, context=ctx)
        else:
            client = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15)
        try:
            if not implicit and s.smtp_starttls:
                client.starttls(context=ctx)
            if s.smtp_username:
                client.login(s.smtp_username, s.smtp_password)
        except BaseException:
            client.close()
            raise
        return client

    def _send(self, message: EmailMessage) -> None:
        with self._connect() as client:
            client.send_message(self._mime(message))

    def _send_many(self, messages: list[EmailMessage]) -> None:
        """One connection for the lot. A message the server refuses is logged and skipped. A
        connection that cannot be opened, or drops, is opened again once and the message it failed
        on is tried again; if that fails too, it and the rest are logged as failed."""
        client: smtplib.SMTP | None = None
        reopen = True
        try:
            for i, message in enumerate(messages):
                while True:
                    try:
                        if client is None:
                            client = self._connect()
                        client.send_message(self._mime(message))
                        break
                    except Exception as exc:
                        # Every SMTPException is an OSError; only these mean the connection is gone.
                        broken = (
                            client is None
                            or isinstance(exc, smtplib.SMTPServerDisconnected)
                            or (
                                isinstance(exc, OSError)
                                and not isinstance(exc, smtplib.SMTPException)
                            )
                        )
                        if client is not None and broken:
                            client.close()
                            client = None
                        if broken and reopen:
                            reopen = False
                            continue
                        _log_failure(message, exc)
                        if not broken:
                            break
                        for rest in messages[i + 1 :]:
                            _log_failure(rest, exc)
                        return
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    client.close()

    async def send(self, message: EmailMessage) -> None:
        try:
            await asyncio.to_thread(self._send, message)
        except Exception as exc:
            _log_failure(message, exc)
            raise

    async def send_many(self, messages: list[EmailMessage]) -> None:
        """Never raises: each failure is logged (domain and exception class only)."""
        await asyncio.to_thread(self._send_many, messages)


def build_email_sender(settings: Settings) -> EmailSender:
    if settings.email_backend == "smtp":
        return SmtpEmailSender(settings)
    if settings.email_backend == "capture":
        return CapturingEmailSender()
    return ConsoleEmailSender()


@dataclass
class Outbox:
    """Messages queued during a transaction and sent only after it commits, so an email never
    carries a token that was rolled back."""

    messages: list[EmailMessage] = field(default_factory=list)

    def add(self, to: str, subject: str, body: str) -> None:
        self.messages.append(EmailMessage(to, subject, body))

    async def flush(self, sender: EmailSender) -> None:
        pending, self.messages = self.messages, []
        send_many = getattr(sender, "send_many", None)
        if send_many is not None and len(pending) > 1:
            # One connection for many: a bulk sync's invites must go out inside the request.
            try:
                await send_many(pending)
            except Exception as exc:
                logger.error("Could not send %d emails: %s", len(pending), type(exc).__name__)
            return
        for message in pending:
            try:
                await sender.send(message)
            except Exception as exc:  # a mail outage must not fail a request that already committed
                logger.error(
                    "Could not send email to_domain=%s error=%s",
                    _domain(message.to),
                    type(exc).__name__,
                )
