"""Check a mailbox's settings before they are saved: log in, then leave.

Used by the web UI's Mailbox page. Nothing is sent and nothing is read:

- SMTP: connect, STARTTLS (or implicit TLS on 465) with a certificate-verifying
  context, log in, QUIT. No MAIL FROM, no RCPT, no DATA.
- IMAP: connect over implicit TLS, log in, SELECT the configured folder (INBOX unless
  set) read-only, LOGOUT. No SEARCH, no FETCH, no flag is changed.

For an Outlook.com mailbox (``OutlookMailbox``) the check first exchanges the refresh
token for an access token (``TokenProvider.refresh``: this proves the stored sign-in
works), then logs in to both servers with XOAUTH2 as the signed-in account. A token
failure is reported as ``token``; the servers are then not contacted.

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
from dbr.mail.oauth import OAuthError, TokenProvider
from dbr.mail.smtp import logged_in
from dbr.mail.vault import MailboxSettings, OutlookMailbox

TIMEOUT_S = 20.0  # per side, for the whole connect-login-leave round trip
SOCKET_TIMEOUT_S = 15.0  # each socket operation; never more than the overall timeout
BUSY = "a check is already running; try again shortly"

# The check's own threads: one per side, so one check at a time.
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dbr-mail-check")
_lock = threading.Lock()
_running: set[Future] = set()
# Holds the check's place in ``_running`` while it starts its threads.
_CLAIM: Future = Future()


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
    """``smtp`` and ``imap``: None when that side passed, else the error's class name.
    ``token``: for an Outlook.com mailbox, None when the token refresh worked, else a
    fixed OAuth error code or the error's class name (the sides are then not checked)."""

    smtp: str | None
    imap: str | None
    token: str | None = None

    @property
    def ok(self) -> bool:
        return self.smtp is None and self.imap is None and self.token is None


Mailbox = MailboxSettings | OutlookMailbox


def _login(mailbox: Mailbox, tokens: TokenProvider | None) -> tuple[str, str | None]:
    """The login user and password: the signed-in account with no password for
    Outlook.com, else the address and its password."""
    if isinstance(mailbox, OutlookMailbox):
        if tokens is None:
            raise ValueError("an Outlook.com check needs a token provider")
        return mailbox.sign_in, None
    return mailbox.address, mailbox.password


def check_smtp(
    mailbox: Mailbox, timeout_s: float = SOCKET_TIMEOUT_S, tokens: TokenProvider | None = None
) -> str | None:
    """Log in to the SMTP server and QUIT. None when that worked, else the error's
    class name. Never sends a message."""
    failure: str | None = None
    try:
        user, password = _login(mailbox, tokens)
        with logged_in(
            mailbox.smtp_host, mailbox.smtp_port, user, password, timeout_s, tokens=tokens
        ):
            pass  # leaving the block sends QUIT
    except Exception as exc:  # noqa: BLE001 - server text can echo credentials
        failure = type(exc).__qualname__  # e.g. IMAP4.error, never its text
    return failure


def check_imap(
    mailbox: Mailbox, timeout_s: float = SOCKET_TIMEOUT_S, tokens: TokenProvider | None = None
) -> str | None:
    """Log in to the IMAP server, open the configured folder read-only and LOGOUT. None
    when that worked, else the error's class name. Reads no message."""
    failure: str | None = None
    try:
        user, password = _login(mailbox, tokens)
        if isinstance(mailbox, MailboxSettings):
            password = mailbox.imap_login_password
        with opened_read_only(
            mailbox.imap_host,
            mailbox.imap_port,
            user,
            password,
            mailbox.folder,
            timeout_s,
            tokens=tokens,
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


def check_token(tokens: TokenProvider) -> str | None:
    """Exchange the refresh token for an access token. None when that worked, else a
    fixed OAuth error code or the error's class name."""
    failure: str | None = None
    try:
        tokens.refresh()
    except OAuthError as exc:
        failure = exc.kind
    except Exception as exc:  # noqa: BLE001 - only the class is kept
        failure = type(exc).__qualname__
    return failure


def _submit(fn: object, *args: object) -> Future:
    future = _EXECUTOR.submit(fn, *args)  # type: ignore[arg-type]
    with _lock:
        _running.add(future)
    future.add_done_callback(_finished)  # outside the lock: may run at once
    return future


async def check_mailbox(
    mailbox: Mailbox, tokens: TokenProvider | None = None, timeout_s: float = TIMEOUT_S
) -> CheckResult:
    """Both sides at once, each in its own thread under ``timeout_s``. A password
    mailbox must carry its password (the stored one, when the form left it blank); an
    Outlook.com mailbox needs ``tokens``, which is refreshed first. Raises CheckBusy
    while an earlier check's thread is still running."""
    outlook = isinstance(mailbox, OutlookMailbox)
    if outlook and tokens is None:
        raise ValueError("an Outlook.com check needs a token provider")
    if not outlook and mailbox.password is None:  # type: ignore[union-attr]
        raise ValueError("the check needs the password")
    socket_timeout = min(SOCKET_TIMEOUT_S, timeout_s)
    with _lock:
        if _running:
            raise CheckBusy()
        # Claimed before any thread starts, so a second check is refused meanwhile.
        _running.add(_CLAIM)
    try:
        if outlook:
            assert tokens is not None
            token = await _side(_submit(check_token, tokens), timeout_s)
            if token is not None:
                return CheckResult(smtp=None, imap=None, token=token)
        extra = (tokens,) if outlook else ()
        futures = [
            _submit(check_smtp, mailbox, socket_timeout, *extra),
            _submit(check_imap, mailbox, socket_timeout, *extra),
        ]
    finally:
        with _lock:
            _running.discard(_CLAIM)
    smtp, imap = await asyncio.gather(*(_side(f, timeout_s) for f in futures))
    return CheckResult(smtp=smtp, imap=imap)
