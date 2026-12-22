"""SMTP transport for the household's alias mailbox.

Used by the Outbox only when the send gate is on; the gate still decides. Every
connection is encrypted with a certificate-verifying context: port 465 uses implicit
TLS, any other port must offer STARTTLS, and a server that does not is refused before
login, so nothing is ever sent in plaintext. Blocking smtplib runs in a worker thread.

An Outlook.com mailbox logs in with SASL XOAUTH2 (``dbr.mail.oauth``): the signed-in
account's address and an access token, never a password. The From header and the
envelope sender are then the alias (``from_address``), which Outlook.com accepts for an
alias of the signed-in account.

The Message-ID header carries the alias domain (receivers expect the sender's domain
there), but ``send`` returns only an opaque id, ``sha256(Message-ID)[:16]``, so the
alias address or domain never reaches the Outbox's status or the evidence log.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import smtplib
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import TYPE_CHECKING

from dbr.mail import MailboxUnavailable, MailError, NotSent, has_line_break
from dbr.mail.oauth import OAuthError, TokenProvider, xoauth2

if TYPE_CHECKING:
    from dbr.config import Settings
    from dbr.models import Household

IMPLICIT_TLS_PORT = 465


class StartTlsMissing(MailboxUnavailable):
    """The server offers no STARTTLS on a non-465 port: nothing is sent or logged in."""


def opaque_id(message_id: str) -> str:
    return hashlib.sha256(message_id.encode()).hexdigest()[:16]


class SmtpTransport:
    """``dbr.outbox.EmailTransport`` over SMTP, sending as the household's alias. With
    ``tokens`` the login is XOAUTH2 as ``username`` (the signed-in account) and
    ``password`` is not used."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str | None,
        from_address: str,
        *,
        timeout_s: float = 30.0,
        tokens: TokenProvider | None = None,
    ) -> None:
        if has_line_break(from_address) or "@" not in from_address:
            raise ValueError("from_address must be one plain email address")
        if tokens is None and not password:
            raise ValueError("a password or a token provider is needed")
        self.host = host
        self.port = port
        self.username = username
        self._password = password
        self.from_address = from_address
        self.timeout_s = timeout_s
        self._tokens = tokens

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
        cls, text = self._attempt(msg)
        if cls is not None:
            # Raised outside any handler, so the server's error (and its text) is not
            # even kept as this error's context.
            raise cls(text)

    def _attempt(self, msg: EmailMessage) -> tuple[type[MailError] | None, str]:
        """One try, no retry. Returns how it ended, never an exception object:
        MailboxUnavailable (nothing reached the server, a failed token refresh
        included), NotSent (the server refused sender, recipient or data), MailError
        (anything once DATA began: uncertain), or None (the server accepted the
        message; a failing QUIT after that is success)."""
        session = logged_in(
            self.host,
            self.port,
            self.username,
            self._password,
            self.timeout_s,
            tokens=self._tokens,
        )
        try:
            smtp = session.__enter__()
        except StartTlsMissing as exc:
            return StartTlsMissing, str(exc)
        except OAuthError as exc:
            # The token refresh failed before any server was asked: nothing sent. Its
            # text names only a fixed OAuth error code or a class, never a token.
            return MailboxUnavailable, str(exc)
        except Exception as exc:  # noqa: BLE001 - server text can echo credentials
            return MailboxUnavailable, f"smtp mailbox unavailable ({type(exc).__name__})"
        result: tuple[type[MailError] | None, str] = (None, "")
        failed: BaseException | None = None
        try:
            # No Sender header, so smtplib takes the envelope sender (MAIL FROM) from the
            # From header: the alias.
            smtp.send_message(msg)
        except (
            smtplib.SMTPRecipientsRefused,
            smtplib.SMTPSenderRefused,
            smtplib.SMTPDataError,
        ) as exc:
            failed = exc
            if isinstance(exc, smtplib.SMTPDataError) and not 400 <= exc.smtp_code <= 599:
                # Not a refusal (another 2xx, an unreadable answer): it may have gone.
                result = (MailError, f"smtp send failed ({type(exc).__name__})")
            else:
                result = (NotSent, f"smtp server refused the message ({type(exc).__name__})")
        except Exception as exc:  # noqa: BLE001 - timeout or drop: it may have gone
            failed = exc
            result = (MailError, f"smtp send failed ({type(exc).__name__})")
        # QUIT after the server's answer changes nothing.
        with contextlib.suppress(Exception):
            if failed is None:
                session.__exit__(None, None, None)
            else:
                session.__exit__(type(failed), failed, failed.__traceback__)
        return result


def _login(
    smtp: smtplib.SMTP, username: str, password: str | None, tokens: TokenProvider | None
) -> None:
    """Log in with the password, or with XOAUTH2 (the user is the signed-in account)."""
    if tokens is None:
        if password is None:
            raise ValueError("the login needs a password")
        smtp.login(username, password)
        return
    token = tokens.access_token()

    def respond(challenge: bytes | None = None) -> str:
        # The first call is the initial response; a later call answers the server's
        # error challenge with an empty line, after which it refuses the login (535).
        return xoauth2(username, token) if challenge is None else ""

    smtp.auth("XOAUTH2", respond, initial_response_ok=True)


@contextmanager
def logged_in(
    host: str,
    port: int,
    username: str,
    password: str | None,
    timeout_s: float,
    *,
    tokens: TokenProvider | None = None,
) -> Iterator[smtplib.SMTP]:
    """An SMTP session, encrypted and logged in; QUIT when the block ends.

    The one place the TLS rules live, for sending and for the web UI's connection check
    (``dbr.mail.check``): port 465 is implicit TLS, any other port must offer STARTTLS,
    both with a certificate-verifying context, and the login (a password, or XOAUTH2
    with ``tokens``) happens only after that."""
    context = ssl.create_default_context()
    if port == IMPLICIT_TLS_PORT:
        with smtplib.SMTP_SSL(host, port, timeout=timeout_s, context=context) as smtp:
            _login(smtp, username, password, tokens)
            yield smtp
        return
    with smtplib.SMTP(host, port, timeout=timeout_s) as smtp:
        smtp.ehlo()
        if not smtp.has_extn("starttls"):
            raise StartTlsMissing("smtp server does not offer STARTTLS; not sending")
        smtp.starttls(context=context)
        smtp.ehlo()
        _login(smtp, username, password, tokens)
        yield smtp


def from_settings(settings: Settings, household: Household) -> SmtpTransport | None:
    """The alias mailbox's transport, or None until host, login and alias are all set.

    With a Microsoft sign-in (``settings.smtp_oauth``, from the mail vault) the login is
    XOAUTH2 as the signed-in account and mail goes out from ``settings.smtp_from`` (the
    alias), else from the household's reply address."""
    if settings.smtp_oauth is not None:
        sender = settings.smtp_from or household.contact_email
        if not (settings.smtp_host and settings.smtp_username and sender):
            return None
        return SmtpTransport(
            host=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=None,
            from_address=sender,
            tokens=TokenProvider(settings.smtp_oauth),
        )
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
