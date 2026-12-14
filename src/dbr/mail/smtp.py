"""SMTP transport for the household's alias mailbox.

Used by the Outbox only when the send gate is on; the gate still decides. Every
connection is encrypted with a certificate-verifying context: port 465 uses implicit
TLS, any other port must offer STARTTLS, and a server that does not is refused before
login, so nothing is ever sent in plaintext. Blocking smtplib runs in a worker thread.

The Message-ID header carries the alias domain (receivers expect the sender's domain
there), but ``send`` returns only an opaque id, ``sha256(Message-ID)[:16]``, so the
alias address or domain never reaches the Outbox's status or the evidence log.
"""

from __future__ import annotations

import asyncio
import hashlib
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import TYPE_CHECKING

from dbr.mail import MailError, has_line_break

if TYPE_CHECKING:
    from dbr.config import Settings
    from dbr.models import Household

IMPLICIT_TLS_PORT = 465


def opaque_id(message_id: str) -> str:
    return hashlib.sha256(message_id.encode()).hexdigest()[:16]


class SmtpTransport:
    """``dbr.outbox.EmailTransport`` over SMTP, sending as the household's alias."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        from_address: str,
        *,
        timeout_s: float = 30.0,
    ) -> None:
        if has_line_break(from_address) or "@" not in from_address:
            raise ValueError("from_address must be one plain email address")
        self.host = host
        self.port = port
        self.username = username
        self._password = password
        self.from_address = from_address
        self.timeout_s = timeout_s

    def __repr__(self) -> str:
        return f"SmtpTransport(host={self.host!r}, port={self.port})"

    def build_message(
        self, *, to: str, subject: str, body: str, reply_to: str | None
    ) -> EmailMessage:
        for name, value in (("to", to), ("subject", subject), ("reply_to", reply_to or "")):
            if has_line_break(value):
                raise ValueError(f"{name} must not contain a line break")
        msg = EmailMessage()
        msg["From"] = self.from_address
        msg["To"] = to
        msg["Subject"] = subject
        if reply_to:
            msg["Reply-To"] = reply_to
        msg["Date"] = formatdate(usegmt=True)
        msg["Message-ID"] = make_msgid(domain=self.from_address.rpartition("@")[2])
        msg.set_content(body)
        return msg

    async def send(self, *, to: str, subject: str, body: str, reply_to: str | None) -> str:
        """Send one message; return an opaque id (no address or domain in it)."""
        msg = self.build_message(to=to, subject=subject, body=body, reply_to=reply_to)
        await asyncio.to_thread(self._send_blocking, msg)
        return opaque_id(str(msg["Message-ID"]))

    def _send_blocking(self, msg: EmailMessage) -> None:
        failure: str | None = None
        try:
            self._deliver(msg)
        except MailError:
            raise
        except Exception as exc:  # noqa: BLE001 - server text can echo credentials
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the handler, so the server's error (and its text) is not
            # even kept as this error's context.
            raise MailError(f"smtp send failed ({failure})")

    def _deliver(self, msg: EmailMessage) -> None:
        context = ssl.create_default_context()
        if self.port == IMPLICIT_TLS_PORT:
            with smtplib.SMTP_SSL(
                self.host, self.port, timeout=self.timeout_s, context=context
            ) as smtp:
                smtp.login(self.username, self._password)
                smtp.send_message(msg)
            return
        with smtplib.SMTP(self.host, self.port, timeout=self.timeout_s) as smtp:
            smtp.ehlo()
            if not smtp.has_extn("starttls"):
                raise MailError("smtp server does not offer STARTTLS; not sending")
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(self.username, self._password)
            smtp.send_message(msg)


def from_settings(settings: Settings, household: Household) -> SmtpTransport | None:
    """The alias mailbox's transport, or None until host, login and alias are all set."""
    if not (
        settings.smtp_host
        and settings.smtp_username
        and settings.smtp_password
        and household.contact_email
    ):
        return None
    return SmtpTransport(
        host=settings.smtp_host,
        port=settings.smtp_port,
        username=settings.smtp_username,
        password=settings.smtp_password,
        from_address=household.contact_email,
    )
