"""Reading the household's alias mailbox. Strictly read-only.

``ImapReader`` opens one folder (``INBOX`` unless configured: an Outlook rule may move
broker replies into a folder of their own) with ``select(readonly=True)`` and fetches with
``BODY.PEEK[]``, so no message is ever marked seen, flagged, moved or deleted. It works
by UID: each run asks only for messages after the last UID the Inbox agent saved, oldest
first, at most ``MAX_PER_RUN`` of them, and stops at the first one whose FETCH fails so
the next run retries it. Rechecks (``fetch_uids``) read every UID asked for: existence
is checked with ``UID SEARCH UID <set>`` in batches of ``SEARCH_BATCH``, and only UIDs
the server says do not exist are reported ``missing``. Every answer carries the
mailbox's UIDVALIDITY from the SELECT response. ``DirectoryMailbox`` reads ``*.eml``
files for tests and dry runs.

The login is a password, or SASL XOAUTH2 with an access token for an Outlook.com
mailbox (``dbr.mail.oauth``; the user is the signed-in account).
"""

from __future__ import annotations

import asyncio
import contextlib
import imaplib
import re
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from dbr.config import DEFAULT_FOLDER, mail_folder
from dbr.mail import MailError
from dbr.mail.oauth import TokenProvider, xoauth2

if TYPE_CHECKING:
    from dbr.config import Settings

MAX_PER_RUN = 200
SEARCH_BATCH = 100  # UIDs per "UID SEARCH UID <set>" when checking rechecks exist


@dataclass(frozen=True)
class InboundMail:
    """One mail. ``received_at``: the server's INTERNALDATE (aware), for a reader that
    fetches it; None otherwise (the Inbox agent then reads the Date header)."""

    uid: int
    raw: bytes = field(repr=False)
    received_at: datetime | None = None


@dataclass(frozen=True)
class FetchBatch:
    """What one read returned. ``missing``: UIDs the server says do not exist.
    ``failed``: the first UID that exists but whose FETCH failed (NO or empty).
    ``uidvalidity``: the mailbox's UIDVALIDITY, or None when the server gave none."""

    mails: list[InboundMail]
    missing: set[int] = field(default_factory=set)
    failed: int | None = None
    uidvalidity: int | None = None


class MailboxReader(Protocol):
    async def fetch_new(self, since_uid: int) -> FetchBatch:
        """Messages with a UID above ``since_uid``, oldest first, capped per run; stops
        at the first failed FETCH."""
        ...

    async def fetch_uids(self, uids: list[int]) -> FetchBatch:
        """Every one of these messages again, for a recheck; ``missing`` names the ones
        the mailbox no longer has."""
        ...


_ATOM = re.compile(r"[A-Za-z0-9_./&-]+")


def mailbox_argument(name: str) -> str:
    """``name`` as the mailbox argument of SELECT or EXAMINE: checked with
    ``dbr.config.mail_folder`` (printable ASCII, no line break, length cap), ``&``
    written as ``&-`` (modified UTF-7, RFC 3501 5.1.3), and quoted, with backslashes
    and double quotes escaped, unless it is a plain atom such as ``INBOX``. Raises
    ValueError, naming no value."""
    checked = mail_folder(name, "folder").replace("&", "&-")
    if _ATOM.fullmatch(checked):
        return checked
    escaped = checked.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _login(conn: Any, username: str, password: str | None, tokens: TokenProvider | None) -> None:
    """Log in with the password, or with XOAUTH2 (the user is the signed-in account)."""
    if tokens is None:
        if password is None:
            raise ValueError("the login needs a password")
        conn.login(username, password)
        return
    token = tokens.access_token()
    calls = 0

    def respond(_challenge: bytes) -> bytes:
        # The first continuation asks for the credentials; a second one carries the
        # server's error, answered with an empty line, after which it refuses (NO).
        nonlocal calls
        calls += 1
        return xoauth2(username, token).encode() if calls == 1 else b""

    conn.authenticate("XOAUTH2", respond)


@contextmanager
def opened_read_only(
    host: str,
    port: int,
    username: str,
    password: str | None,
    mailbox: str,
    timeout_s: float,
    *,
    tokens: TokenProvider | None = None,
) -> Iterator[Any]:
    """An IMAP session over implicit TLS with a certificate-verifying context, logged in
    (a password, or XOAUTH2 with ``tokens``), with ``mailbox`` selected read-only; LOGOUT
    when the block ends.

    Shared by the reader and the web UI's connection check (``dbr.mail.check``), so
    both follow the same TLS and read-only rules."""
    argument = mailbox_argument(mailbox)  # checked before anything is opened
    context = ssl.create_default_context()
    conn = imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=timeout_s)
    try:
        _login(conn, username, password, tokens)
        typ, _ = conn.select(argument, readonly=True)
        if typ != "OK":
            raise MailError("could not open the mailbox read-only")
        yield conn
    finally:
        # Best effort: the read itself has already ended.
        with contextlib.suppress(Exception):
            conn.logout()


class DirectoryMailbox:
    """``*.eml`` files in a directory; a file's UID is its sorted position plus one."""

    UIDVALIDITY = 1

    def __init__(self, directory: Path, limit: int = MAX_PER_RUN) -> None:
        self.directory = directory
        self.limit = limit

    def _all(self) -> list[tuple[int, Path]]:
        return list(enumerate(sorted(self.directory.glob("*.eml")), start=1))

    async def fetch_new(self, since_uid: int) -> FetchBatch:
        picked = [(u, p) for u, p in self._all() if u > since_uid][: self.limit]
        mails = [InboundMail(uid=u, raw=p.read_bytes()) for u, p in picked]
        return FetchBatch(mails, uidvalidity=self.UIDVALIDITY)

    async def fetch_uids(self, uids: list[int]) -> FetchBatch:
        wanted = set(uids)
        found = [(u, p) for u, p in self._all() if u in wanted]
        mails = [InboundMail(uid=u, raw=p.read_bytes()) for u, p in found]
        missing = wanted - {u for u, _ in found}
        return FetchBatch(mails, missing=missing, uidvalidity=self.UIDVALIDITY)


class ImapReader:
    """IMAP over implicit TLS with a certificate-verifying context. Read-only. With
    ``tokens`` the login is XOAUTH2 as ``username`` and ``password`` is not used."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str | None,
        *,
        mailbox: str = DEFAULT_FOLDER,
        limit: int = MAX_PER_RUN,
        timeout_s: float = 30.0,
        tokens: TokenProvider | None = None,
    ) -> None:
        if tokens is None and not password:
            raise ValueError("a password or a token provider is needed")
        mailbox_argument(mailbox)  # refuse a folder name that is not valid now
        self.host = host
        self.port = port
        self.username = username
        self._password = password
        self.mailbox = mailbox
        self.limit = limit
        self.timeout_s = timeout_s
        self._tokens = tokens

    def __repr__(self) -> str:
        return f"ImapReader(host={self.host!r}, port={self.port})"

    @classmethod
    def from_settings(cls, settings: Settings) -> ImapReader | None:
        """The alias mailbox's reader, or None until host and login are all set. It
        reads ``settings.imap_folder``; with a Microsoft sign-in
        (``settings.imap_oauth``) it logs in with XOAUTH2."""
        if settings.imap_oauth is not None:
            if not (settings.imap_host and settings.imap_username):
                return None
            return cls(
                settings.imap_host,
                settings.imap_port,
                settings.imap_username,
                None,
                mailbox=settings.imap_folder,
                tokens=TokenProvider(settings.imap_oauth),
            )
        if not (settings.imap_host and settings.imap_username and settings.imap_password):
            return None
        return cls(
            settings.imap_host,
            settings.imap_port,
            settings.imap_username,
            settings.imap_password,
            mailbox=settings.imap_folder,
        )

    async def fetch_new(self, since_uid: int) -> FetchBatch:
        return await asyncio.to_thread(self._run, self._read_new, max(0, since_uid))

    async def fetch_uids(self, uids: list[int]) -> FetchBatch:
        wanted = sorted({u for u in uids if u > 0})
        return await asyncio.to_thread(self._run, self._read_uids, wanted)

    @staticmethod
    def _search(conn: Any, uid_set: str) -> set[int]:
        typ, data = conn.uid("SEARCH", None, f"UID {uid_set}")
        if typ != "OK":
            raise MailError("imap search failed")
        return {int(x) for x in (data[0] or b"").split() if x.isdigit()}

    def _read_new(self, conn: Any, since_uid: int) -> FetchBatch:
        # "N:*" always matches the newest message, even when its UID is below N.
        uids = sorted(u for u in self._search(conn, f"{since_uid + 1}:*") if u > since_uid)
        mails: list[InboundMail] = []
        for uid in uids[: self.limit]:
            raw = self._fetch_one(conn, uid)
            if raw is None:
                # Stop here: the caller keeps its last UID below this one and retries.
                return FetchBatch(mails, failed=uid)
            mails.append(InboundMail(uid=uid, raw=raw))
        return FetchBatch(mails)

    def _read_uids(self, conn: Any, wanted: list[int]) -> FetchBatch:
        existing: set[int] = set()
        for i in range(0, len(wanted), SEARCH_BATCH):
            chunk = wanted[i : i + SEARCH_BATCH]
            existing |= self._search(conn, ",".join(str(u) for u in chunk)) & set(chunk)
        mails: list[InboundMail] = []
        failed: int | None = None
        for uid in sorted(existing):
            raw = self._fetch_one(conn, uid)
            if raw is None:
                failed = failed or uid  # exists but did not come back: kept for later
                continue
            mails.append(InboundMail(uid=uid, raw=raw))
        return FetchBatch(mails, missing=set(wanted) - existing, failed=failed)

    def _run(self, read: Any, arg: Any) -> FetchBatch:
        failure: str | None = None
        result = FetchBatch([])
        try:
            result = self._read(read, arg)
        except MailError:
            raise
        except Exception as exc:  # noqa: BLE001 - server text can echo credentials
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the handler so the server's text is not kept as context.
            raise MailError(f"imap read failed ({failure})")
        return result

    def _read(self, read: Any, arg: Any) -> FetchBatch:
        with opened_read_only(
            self.host,
            self.port,
            self.username,
            self._password,
            self.mailbox,
            self.timeout_s,
            tokens=self._tokens,
        ) as conn:
            validity = self._uidvalidity(conn)
            batch: FetchBatch = read(conn, arg)
            return FetchBatch(batch.mails, batch.missing, batch.failed, validity)

    @staticmethod
    def _uidvalidity(conn: Any) -> int | None:
        """UIDVALIDITY from the SELECT response, or None when the server sent none."""
        try:
            _, data = conn.response("UIDVALIDITY")
            value = (data or [None])[-1]
            return int(value) if value is not None else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _fetch_one(conn: Any, uid: int) -> bytes | None:
        # BODY.PEEK[] leaves the \Seen flag alone; nothing is ever stored or expunged.
        typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if typ != "OK":
            return None
        for item in data or []:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                return item[1]
        return None
