"""Check a mailbox's settings before they are saved: log in, then leave.

Used by the web UI's Mailbox page. Nothing is sent and nothing is read:

- SMTP: connect, STARTTLS (or implicit TLS on 465) with a certificate-verifying
  context, log in, QUIT. No MAIL FROM, no RCPT, no DATA.
- IMAP: connect over implicit TLS, log in, SELECT INBOX read-only, LOGOUT. No SEARCH,
  no FETCH, no flag is changed.

Both reuse the transports' own session helpers (``dbr.mail.smtp.logged_in``,
``dbr.mail.imap.opened_read_only``), so the TLS rules are the ones mail is sent and
read with. Each side runs in a worker thread under a timeout. A failure is reported as
the side and the exception's class name only (``__qualname__``, so imaplib's
``IMAP4.error`` reads as such): a server's error text can echo the login
or the password, so it is never kept, shown or logged.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from dbr.mail.imap import opened_read_only
from dbr.mail.smtp import logged_in
from dbr.mail.vault import MailboxSettings

TIMEOUT_S = 20.0  # per side, for the whole connect-login-leave round trip
SOCKET_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class CheckResult:
    """``smtp`` and ``imap``: None when that side passed, else the error's class name."""

    smtp: str | None
    imap: str | None

    @property
    def ok(self) -> bool:
        return self.smtp is None and self.imap is None


def check_smtp(mailbox: MailboxSettings, timeout_s: float = SOCKET_TIMEOUT_S) -> str | None:
    """Log in to the SMTP server and QUIT. None when that worked, else the error's
    class name. Never sends a message."""
    failure: str | None = None
    try:
        with logged_in(
            mailbox.smtp_host, mailbox.smtp_port, mailbox.address, mailbox.password, timeout_s
        ):
            pass  # leaving the block sends QUIT
    except Exception as exc:  # noqa: BLE001 - server text can echo credentials
        failure = type(exc).__qualname__  # e.g. IMAP4.error, never its text
    return failure


def check_imap(mailbox: MailboxSettings, timeout_s: float = SOCKET_TIMEOUT_S) -> str | None:
    """Log in to the IMAP server, open INBOX read-only and LOGOUT. None when that
    worked, else the error's class name. Reads no message."""
    failure: str | None = None
    try:
        with opened_read_only(
            mailbox.imap_host,
            mailbox.imap_port,
            mailbox.address,
            mailbox.password,
            "INBOX",
            timeout_s,
        ):
            pass  # leaving the block logs out
    except Exception as exc:  # noqa: BLE001 - server text can echo credentials
        failure = type(exc).__qualname__  # e.g. IMAP4.error, never its text
    return failure


async def _side(check, mailbox: MailboxSettings, timeout_s: float) -> str | None:
    try:
        return await asyncio.wait_for(asyncio.to_thread(check, mailbox), timeout_s)
    except TimeoutError:
        # The thread ends on its own when its socket times out.
        return "TimeoutError"


async def check_mailbox(mailbox: MailboxSettings, timeout_s: float = TIMEOUT_S) -> CheckResult:
    """Both sides at once, each in its own thread under ``timeout_s``. The mailbox must
    carry its password (the stored one, when the form left it blank)."""
    if mailbox.password is None:
        raise ValueError("the check needs the password")
    smtp, imap = await asyncio.gather(
        _side(check_smtp, mailbox, timeout_s), _side(check_imap, mailbox, timeout_s)
    )
    return CheckResult(smtp=smtp, imap=imap)
