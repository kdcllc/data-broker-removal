"""Check a mailbox's settings before they are saved: log in, then leave.

Used by the web UI's Mailbox page. Nothing is sent and nothing is read:

- SMTP: connect, STARTTLS (or implicit TLS on 465) with a certificate-verifying
  context, log in, QUIT. No MAIL FROM, no RCPT, no DATA.
- IMAP: connect over implicit TLS, log in, SELECT INBOX read-only, LOGOUT. No SEARCH,
  no FETCH, no flag is changed.

Both reuse the transports' own session helpers (``dbr.mail.smtp.logged_in``,
``dbr.mail.imap.opened_read_only``), so the TLS rules are the ones mail is sent and
read with. Each side runs in a thread of a small pool of the check's own (two
workers) under an overall timeout, and the sockets' own timeout is never longer than
that. A thread that outlives the timeout ends when its socket times out; until it has,
a new check is refused (``CheckBusy``), so a slow server cannot pile up threads.

A failure is reported as the side and the exception's class name only
(``__qualname__``, so imaplib's ``IMAP4.error`` reads as such): a server's error text
can echo the login or the password, so it is never kept, shown or logged.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass

from dbr.mail.imap import opened_read_only
from dbr.mail.smtp import logged_in
from dbr.mail.vault import MailboxSettings

TIMEOUT_S = 20.0  # per side, for the whole connect-login-leave round trip
SOCKET_TIMEOUT_S = 15.0  # each socket operation; never more than the overall timeout
BUSY = "a check is already running; try again shortly"

# The check's own threads: one per side, so one check at a time.
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dbr-mail-check")
_lock = threading.Lock()
_running: set[Future] = set()


class CheckBusy(Exception):
    """A check (or a thread of one that timed out) is still running."""

    def __init__(self) -> None:
        super().__init__(BUSY)


def _finished(future: Future) -> None:
    with _lock:
        _running.discard(future)


def running() -> bool:
    """Whether a check's thread is still running."""
    with _lock:
        return bool(_running)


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
            mailbox.imap_login_password,
            "INBOX",
            timeout_s,
        ):
            pass  # leaving the block logs out
    except Exception as exc:  # noqa: BLE001 - server text can echo credentials
        failure = type(exc).__qualname__  # e.g. IMAP4.error, never its text
    return failure


async def _side(future: Future, timeout_s: float) -> str | None:
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout_s)
    except TimeoutError:
        # The thread ends on its own when its socket times out; until then the check
        # counts as running.
        return "TimeoutError"


async def check_mailbox(mailbox: MailboxSettings, timeout_s: float = TIMEOUT_S) -> CheckResult:
    """Both sides at once, each in its own thread under ``timeout_s``. The mailbox must
    carry its password (the stored one, when the form left it blank). Raises CheckBusy
    while an earlier check's thread is still running."""
    if mailbox.password is None:
        raise ValueError("the check needs the password")
    socket_timeout = min(SOCKET_TIMEOUT_S, timeout_s)
    with _lock:
        if _running:
            raise CheckBusy()
        futures = [
            _EXECUTOR.submit(check_smtp, mailbox, socket_timeout),
            _EXECUTOR.submit(check_imap, mailbox, socket_timeout),
        ]
        _running.update(futures)
    for future in futures:
        future.add_done_callback(_finished)  # outside the lock: may run at once
    smtp, imap = await asyncio.gather(*(_side(f, timeout_s) for f in futures))
    return CheckResult(smtp=smtp, imap=imap)
