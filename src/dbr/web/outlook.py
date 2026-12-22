"""Connecting an Outlook.com broker mailbox from the Mailbox page, with no JavaScript.

Outlook.com takes no passwords from outside mail apps, so the page signs in with
Microsoft's device code flow (``dbr.mail.oauth``):

1. **Connect Outlook** (the form below): the app registration's client ID, the
   signed-in account, the alias mail is sent from, the folder the inbox reads and,
   optionally, the authserv-id. The page asks Microsoft to start a sign-in and shows the
   code and Microsoft's sign-in address.
2. The owner opens that address on any device, enters the code and signs in.
3. **Finish sign-in** asks Microsoft once whether the sign-in is done (no waiting
   loop). While it is not, the page says so; once it is, the signed-in account must be
   the one entered, the connection check logs in to both servers and leaves, and only
   then is anything saved, to the mail Key Vault.

The started sign-in (``PendingSignin``, which holds Microsoft's device code) is kept on
the server only: one file per household, ``<data dir>/mail-signin/<id>.json``, written
atomically and only while holding its lock file (``dbr.locks``, as for the settings
file), and deleted when the sign-in finishes, fails, is cancelled or expires (an expired
one is deleted only under the lock: a page view that finds it expired deletes it only if
it gets the lock at once). On Azure the data directory is an Azure Files share, where
the 0600 mode set here does nothing; the device code is good for at most 15 minutes.
It is never put in a cookie or in the page. The page shows the short user code and the
sign-in address, and only an https address on Microsoft's own sign-in hosts.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dbr.config import DEFAULT_FOLDER, authserv_id, mail_folder
from dbr.filemode import restrict
from dbr.mail.oauth import client_id
from dbr.mail.vault import OutlookMailbox, StoredMailbox
from dbr.web.family import plain_address

PENDING_DIR = "mail-signin"
# A started sign-in is dropped after this long, whatever Microsoft allows.
MAX_WAIT_S = 15 * 60
MAX_FIELD = 253
_USER_CODE = re.compile(r"[A-Za-z0-9-]{4,32}")
_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")

# Plain advice for a failed Outlook.com check or sign-in. Our words only.
OUTLOOK_HINTS = {
    "SMTPAuthenticationError": "Outlook.com refused the SMTP login. The sign-in address "
    "must be the account's own address (not the alias), and the app registration needs "
    "the SMTP.Send permission.",
    "IMAP4.error": "Outlook.com refused the IMAP login or the folder. Check that IMAP is on "
    "in Outlook's settings, that the app has IMAP.AccessAsUser.All and that the folder "
    "exists.",
    "MailError": "The folder could not be opened read-only. Check its name.",
    "invalid_grant": "Microsoft refused the stored sign-in. Connect Outlook again.",
    "invalid_client": "Microsoft does not know this client ID, or the app does not allow "
    "public client flows.",
    "unauthorized_client": "The app registration does not allow this sign-in. Turn on "
    "Allow public client flows and personal Microsoft accounts.",
    "invalid_scope": "The app registration lacks a permission: IMAP.AccessAsUser.All, "
    "SMTP.Send and offline_access.",
    "TimeoutError": "No answer in time. Try again.",
}


def signin_key(household_id: str | None) -> str:
    """The pending file's name: the household's id, or ``household`` without one."""
    key = (household_id or "household").lower()
    return key if _KEY.fullmatch(key) else "household"


def verification_url(value: Any) -> str | None:
    """Microsoft's sign-in address from a device flow, when it is an https address on
    microsoft.com (or a subdomain), live.com (or a subdomain) or
    login.microsoftonline.com, with no user, port, query or fragment. Else None."""
    if not isinstance(value, str) or len(value) > 200:
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    allowed = (
        host in {"microsoft.com", "live.com", "login.microsoftonline.com"}
        or host.endswith(".microsoft.com")
        or host.endswith(".live.com")
    )
    if (
        parts.scheme != "https"
        or not allowed
        or parts.username is not None
        or parts.password is not None
        or port is not None
        or parts.query
        or parts.fragment
        or not all(c.isascii() and c.isprintable() and c != " " for c in value)
    ):
        return None
    return f"https://{host}{parts.path}"


@dataclass
class OutlookForm:
    """The Connect Outlook form's text, as typed, for showing the form again."""

    client_id: str = ""
    sign_in: str = ""
    from_address: str = ""
    folder: str = DEFAULT_FOLDER
    authserv_id: str = ""
    use_as_reply: bool = True
    errors: list[str] = field(default_factory=list)

    @classmethod
    def from_stored(cls, stored: StoredMailbox) -> OutlookForm:
        """The form as connected, when the vault holds an Outlook.com mailbox. Never
        the token."""
        if not stored.outlook:
            return cls()
        assert stored.oauth is not None and stored.smtp is not None and stored.imap is not None
        return cls(
            client_id=stored.oauth.client_id,
            sign_in=stored.oauth.sign_in,
            from_address=stored.smtp.from_address or "",
            folder=stored.imap.folder,
            authserv_id=stored.imap.authserv_id or "",
        )

    @classmethod
    def from_post(cls, form: Any) -> OutlookForm:
        def text(name: str) -> str:
            value = form.get(name)
            return value.strip() if isinstance(value, str) else ""

        return cls(
            client_id=text("client_id"),
            sign_in=text("sign_in"),
            from_address=text("from_address"),
            folder=text("folder") or DEFAULT_FOLDER,
            authserv_id=text("authserv_id"),
            use_as_reply=text("use_as_reply") == "1",
        )


def parse_outlook(form: OutlookForm) -> tuple[OutlookMailbox | None, list[str]]:
    """The mailbox to connect, checked; no refresh token yet. Errors name the field and
    the rule, never the value."""
    errors: list[str] = []
    app = ""
    try:
        app = client_id(form.client_id)
    except ValueError:
        errors.append("client_id: the Application (client) ID, a GUID")
    for name in ("sign_in", "from_address"):
        value = getattr(form, name)
        if not value:
            errors.append(f"{name}: required")
        elif not plain_address(value):
            errors.append(f"{name}: one plain email address, like removals@example.test")
    folder = DEFAULT_FOLDER
    try:
        folder = mail_folder(form.folder, "folder")
    except ValueError as exc:
        errors.append(str(exc).replace("folder ", "folder: ", 1))
    server_id: str | None = None
    if len(form.authserv_id) > MAX_FIELD:
        errors.append(f"authserv_id: at most {MAX_FIELD} characters")
    else:
        try:
            server_id = authserv_id(form.authserv_id, "authserv_id")
        except ValueError as exc:
            errors.append(str(exc).replace("authserv_id ", "authserv_id: ", 1))
    if errors:
        return None, errors
    return (
        OutlookMailbox(
            client_id=app,
            sign_in=form.sign_in,
            from_address=form.from_address,
            folder=folder,
            authserv_id=server_id,
        ),
        [],
    )


@dataclass(frozen=True)
class PendingSignin:
    """A started sign-in, kept on the server only. ``flow`` is msal's device flow (it
    holds the device code); ``mailbox`` has no refresh token yet."""

    mailbox: OutlookMailbox
    use_as_reply: bool
    household_version: str
    user_code: str
    verification_url: str
    expires_at: float
    flow: dict[str, Any] = field(repr=False)

    def to_json(self) -> str:
        box = asdict(self.mailbox)
        box.pop("refresh_token", None)
        return json.dumps(
            {
                "mailbox": box,
                "use_as_reply": self.use_as_reply,
                "household_version": self.household_version,
                "user_code": self.user_code,
                "verification_url": self.verification_url,
                "expires_at": self.expires_at,
                "flow": self.flow,
            }
        )

    @classmethod
    def from_json(cls, text: str) -> PendingSignin:
        doc = json.loads(text)
        box = dict(doc["mailbox"])
        box.pop("refresh_token", None)
        url = verification_url(doc["verification_url"])
        code = doc["user_code"]
        if url is None or not isinstance(code, str) or not _USER_CODE.fullmatch(code):
            raise ValueError("pending sign-in")
        flow = doc["flow"]
        if not isinstance(flow, dict) or not isinstance(flow.get("device_code"), str):
            raise ValueError("pending sign-in")
        return cls(
            mailbox=OutlookMailbox(**box),
            use_as_reply=bool(doc["use_as_reply"]),
            household_version=str(doc["household_version"]),
            user_code=code,
            verification_url=url,
            expires_at=float(doc["expires_at"]),
            flow=flow,
        )


def pending_from_flow(
    mailbox: OutlookMailbox,
    flow: Any,
    *,
    now: float,
    use_as_reply: bool,
    household_version: str,
) -> PendingSignin | None:
    """The sign-in to keep, from msal's ``initiate_device_flow`` answer, or None when
    the answer is not a device flow on Microsoft's own sign-in address."""
    if not isinstance(flow, dict):
        return None
    code, device = flow.get("user_code"), flow.get("device_code")
    url = verification_url(flow.get("verification_uri"))
    lifetime = flow.get("expires_in")
    if (
        not isinstance(code, str)
        or not _USER_CODE.fullmatch(code)
        or not isinstance(device, str)
        or not device
        or url is None
        or isinstance(lifetime, bool)
        or not isinstance(lifetime, int | float)
        or lifetime <= 0
    ):
        return None
    kept = {k: v for k, v in flow.items() if k != "message"}  # Microsoft's own wording
    return PendingSignin(
        mailbox=mailbox,
        use_as_reply=use_as_reply,
        household_version=household_version,
        user_code=code,
        verification_url=url,
        expires_at=now + min(float(lifetime), MAX_WAIT_S),
        flow=kept,
    )


def pending_path(data_dir: Path, key: str) -> Path:
    return data_dir / PENDING_DIR / f"{signin_key(key)}.json"


def lock_path(data_dir: Path, key: str) -> Path:
    """The lock file held around every read-change-write of the pending sign-in."""
    path = pending_path(data_dir, key)
    return path.with_name(path.name + ".lock")


def write_pending(data_dir: Path, key: str, pending: PendingSignin) -> None:
    """Write the pending sign-in atomically, mode 0600 (ignored on an Azure Files share).
    Hold ``lock_path`` around it."""
    path = pending_path(data_dir, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".signin-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(pending.to_json())
            fh.flush()
            os.fsync(fh.fileno())
        restrict(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def clear_pending(data_dir: Path, key: str) -> None:
    pending_path(data_dir, key).unlink(missing_ok=True)


def read_pending(
    data_dir: Path, key: str, now: float, *, delete: bool = True
) -> tuple[PendingSignin | None, bool]:
    """The pending sign-in and whether one expired. An expired or unreadable one is
    deleted (it is of no use) unless ``delete`` is False. Hold ``lock_path`` around it
    when it may delete: without the lock, pass ``delete=False``, or a sign-in started
    meanwhile could be deleted."""
    path = pending_path(data_dir, key)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, False
    try:
        pending = PendingSignin.from_json(text)
    except Exception:  # noqa: BLE001 - a broken file is dropped, its content unread
        if delete:
            path.unlink(missing_ok=True)
        return None, False
    if pending.expires_at <= now:
        if delete:
            path.unlink(missing_ok=True)
        return None, True
    return pending, False
