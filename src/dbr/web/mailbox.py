"""The Mailbox page's password form: the broker mailbox's servers, address, app password
and folder. (An Outlook.com mailbox signs in with Microsoft instead: ``dbr.web.outlook``.)

The password is read from the post and handed on, never kept on the form object, so a
form shown again (after an error) cannot carry it. Error messages name the field and
the rule, never the value typed in; hosts, ports and the authserv-id are checked with
the same helpers ``dbr.config`` uses for the environment variables.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from dbr.config import DEFAULT_FOLDER, authserv_id, host_name, mail_folder, port_number
from dbr.mail.vault import MailboxSettings, StoredMailbox
from dbr.web.family import plain_address

PROVIDERS = ("gmail", "other")
# Gmail: STARTTLS on 587, implicit TLS on 993, and Google's receiving servers write
# "mx.google.com" first in their Authentication-Results header.
GMAIL = {
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "imap_host": "imap.gmail.com",
    "imap_port": 993,
    "authserv_id": "mx.google.com",
}
MAX_PASSWORD = 256
MAX_FIELD = 253

# Plain advice for an error class from the connection check. Our words only: the
# server's own text is never shown.
HINTS = {
    "SMTPAuthenticationError": "The server refused the login. For Gmail, use an app "
    "password (2-Step Verification must be on), not the account's own password.",
    "IMAP4.error": "The server refused the login or the folder. For Gmail, use an app "
    "password and check that IMAP is on.",
    "StartTlsMissing": "The server offers no STARTTLS on this port. Use 587 (STARTTLS) "
    "or 465 (TLS).",
    "TimeoutError": "No answer in time. Check the host name and the port.",
    "gaierror": "The host name was not found.",
    "ConnectionRefusedError": "Nothing answered on that port.",
    "SSLCertVerificationError": "The server's certificate could not be verified.",
}


@dataclass
class MailboxForm:
    """The form's text, as typed, for showing the form again. No password here."""

    provider: str = "gmail"
    address: str = ""
    smtp_host: str = ""
    smtp_port: str = ""
    imap_host: str = ""
    imap_port: str = ""
    authserv_id: str = ""
    folder: str = DEFAULT_FOLDER
    use_as_reply: bool = True
    errors: list[str] = field(default_factory=list)

    @classmethod
    def from_stored(cls, stored: StoredMailbox) -> MailboxForm:
        """The form as saved: provider, address, servers, ports and authserv-id. Never
        the password. Empty (Gmail, blank) when nothing valid is stored."""
        smtp, imap = stored.smtp, stored.imap
        if smtp is None and imap is None:
            return cls()
        form = cls(provider="other", address=(imap or smtp).username)  # type: ignore[union-attr]
        if smtp is not None:
            form.smtp_host, form.smtp_port = smtp.host, str(smtp.port)
        if imap is not None:
            form.imap_host, form.imap_port = imap.host, str(imap.port)
            form.authserv_id = imap.authserv_id or ""
            form.folder = imap.folder
        shown = {
            "smtp_host": form.smtp_host,
            "smtp_port": form.smtp_port,
            "imap_host": form.imap_host,
            "imap_port": form.imap_port,
            "authserv_id": form.authserv_id,
        }
        if shown == {k: str(v) for k, v in GMAIL.items()}:
            form.provider = "gmail"
        return form

    @classmethod
    def from_post(cls, form: Any) -> tuple[MailboxForm, str]:
        """The form and, apart from it, the password as posted."""

        def text(name: str) -> str:
            value = form.get(name)
            return value if isinstance(value, str) else ""

        return (
            cls(
                provider=text("provider").strip().lower(),
                address=text("address").strip(),
                smtp_host=text("smtp_host").strip(),
                smtp_port=text("smtp_port").strip(),
                imap_host=text("imap_host").strip(),
                imap_port=text("imap_port").strip(),
                authserv_id=text("authserv_id").strip(),
                folder=text("folder").strip() or DEFAULT_FOLDER,
                use_as_reply=text("use_as_reply") == "1",
            ),
            text("password"),
        )


def _password(form: MailboxForm, value: str, errors: list[str]) -> str | None:
    """The password to store, or None to keep the stored one (a blank field)."""
    if form.provider == "gmail":
        # Google shows an app password as four groups of letters; it has no spaces.
        value = value.replace(" ", "")
    if not value.strip():
        return None
    if "\r" in value or "\n" in value or "\x00" in value:
        errors.append("password: no line breaks")
    elif len(value) > MAX_PASSWORD:
        errors.append(f"password: at most {MAX_PASSWORD} characters")
    return value


def parse_mailbox(form: MailboxForm, password: str) -> tuple[MailboxSettings | None, list[str]]:
    """The mailbox settings, checked. The address is the login on both sides.
    ``MailboxSettings.password`` is None when the field was left blank."""
    errors: list[str] = []
    if form.provider not in PROVIDERS:
        errors.append("provider: choose Gmail or Other")
        return None, errors
    if not form.address:
        errors.append("address: required")
    elif not plain_address(form.address):
        errors.append("address: one plain email address, like removals@example.test")
    secret = _password(form, password, errors)
    folder = DEFAULT_FOLDER
    try:
        folder = mail_folder(form.folder, "folder")
    except ValueError as exc:
        errors.append(str(exc).replace("folder ", "folder: ", 1))
    if form.provider == "gmail":
        servers: dict[str, Any] = dict(GMAIL)
    else:
        servers = {}
        for name in ("smtp_host", "imap_host", "authserv_id"):
            value = getattr(form, name)
            if len(value) > MAX_FIELD:
                errors.append(f"{name}: at most {MAX_FIELD} characters")
                continue
            try:
                checked = (
                    authserv_id(value, name) if name == "authserv_id" else host_name(value, name)
                )
            except ValueError as exc:
                errors.append(str(exc).replace(f"{name} ", f"{name}: ", 1))
                continue
            if checked is None:
                errors.append(f"{name}: required")
            servers[name] = checked
        for name, default in (("smtp_port", 587), ("imap_port", 993)):
            try:
                servers[name] = port_number(getattr(form, name), default, name)
            except ValueError:
                errors.append(f"{name}: a port number, like {default}")
    if errors:
        return None, errors
    return (
        MailboxSettings(
            smtp_host=servers["smtp_host"],
            smtp_port=servers["smtp_port"],
            imap_host=servers["imap_host"],
            imap_port=servers["imap_port"],
            address=form.address,
            password=secret,
            authserv_id=servers["authserv_id"],
            folder=folder,
        ),
        [],
    )
