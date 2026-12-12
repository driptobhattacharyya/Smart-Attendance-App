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


class SmtpEmailSender:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _send(self, message: EmailMessage) -> None:
        s = self.settings
        mime = MimeMessage()
        mime["From"], mime["To"], mime["Subject"] = s.email_from, message.to, message.subject
        mime.set_content(message.body)
        ctx = ssl.create_default_context()  # verifies the certificate and hostname
        implicit = s.smtp_port == 465
        if s.smtp_username and not (implicit or s.smtp_starttls) and s.smtp_host not in LOOPBACK:
            raise RuntimeError("Refusing SMTP login over an unencrypted connection")
        if implicit:
            client = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=15, context=ctx)
        else:
            client = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15)
        with client:
            if not implicit and s.smtp_starttls:
                client.starttls(context=ctx)
            if s.smtp_username:
                client.login(s.smtp_username, s.smtp_password)
            client.send_message(mime)

    async def send(self, message: EmailMessage) -> None:
        try:
            await asyncio.to_thread(self._send, message)
        except Exception as exc:  # never log the message: it carries live tokens
            logger.error(
                "SMTP send failed to_domain=%s error=%s",
                message.to.rpartition("@")[2],
                type(exc).__name__,
            )
            raise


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
        for message in pending:
            try:
                await sender.send(message)
            except Exception:  # a mail outage must not fail the request that already committed
                logger.exception("Could not send email to %s", message.to)
