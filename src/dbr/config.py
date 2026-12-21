"""Settings, read from the environment. Real values never live in the repo."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_PORT = re.compile(r"[0-9]{1,5}")  # ASCII digits only: int() also takes "+465" and "４６５"
_HOSTLIKE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?)*$")


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def sending_flag(value: str | None) -> bool:
    """``DBR_SENDING_ENABLED``'s value read as the Azure switch (off unless set on
    purpose). ``dbr.gate.LiveGate`` reads it again during a run."""
    return _flag(value)


def _port(value: str | None, default: int, name: str) -> int:
    text = (value or "").strip()
    if not text:
        return default
    if not _PORT.fullmatch(text):
        raise ValueError(f"{name} must be a port number")
    port = int(text)
    if not 0 < port < 65536:
        raise ValueError(f"{name} must be a port number")
    return port


_COUNT = re.compile(r"[0-9]{1,6}")  # ASCII digits only, as for a port


def _count(value: str | None, default: int, name: str) -> int:
    """A whole number from 0 to 999999; ``default`` when empty."""
    text = (value or "").strip()
    if not text:
        return default
    if not _COUNT.fullmatch(text):
        raise ValueError(f"{name} must be a whole number from 0 to 999999")
    return int(text)


def _authserv_id(value: str | None, name: str = "DBR_IMAP_AUTHSERV_ID") -> str | None:
    text = (value or "").strip().lower().rstrip(".")
    if not text:
        return None
    if not _HOSTLIKE.match(text):
        # The value is not echoed: the message names the variable only.
        raise ValueError(f"{name} must be a host name like mx.example.com")
    return text


def host_name(value: str | None, name: str) -> str | None:
    """A mail server's host name, lower-cased; None when empty. Letters, digits, dots,
    dashes and underscores only, so nothing else (a port, a path, a space) slips in."""
    text = (value or "").strip().lower().rstrip(".")
    if not text:
        return None
    if len(text) > 253 or not _HOSTLIKE.match(text):
        raise ValueError(f"{name} must be a host name like mail.example.com")
    return text


def port_number(value: str | None, default: int, name: str) -> int:
    """A TCP port from text (ASCII digits, 1 to 65535); ``default`` when empty."""
    return _port(value, default, name)


def authserv_id(value: str | None, name: str) -> str | None:
    """An authserv-id (a host name like mx.example.com), lower-cased; None when empty."""
    return _authserv_id(value, name)


def _vault_uri(value: str | None) -> str | None:
    """The mail Key Vault's address: https and a host name only. Not a secret."""
    text = (value or "").strip()
    if not text:
        return None
    scheme, sep, rest = text.partition("://")
    host = rest.rstrip("/")
    if scheme.lower() != "https" or not sep or not _HOSTLIKE.match(host.lower()):
        raise ValueError("DBR_MAIL_VAULT_URI must be an https:// Key Vault address")
    return f"https://{host.lower()}/"


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    household_file: Path | None
    sending_enabled: bool
    azure_openai_endpoint: str | None
    azure_openai_deployment: str | None
    # The household's dedicated alias mailbox. Set here from DBR_SMTP_* and DBR_IMAP_*
    # (local use), or read at run time from the mail Key Vault (DBR_MAIL_VAULT_URI, see
    # dbr.mail.vault). Logins and passwords are kept out of repr() and str().
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = field(default=None, repr=False)
    smtp_password: str | None = field(default=None, repr=False)
    imap_host: str | None = None
    imap_port: int = 993
    imap_username: str | None = field(default=None, repr=False)
    imap_password: str | None = field(default=None, repr=False)
    # The authserv-id our receiving mail server writes at the start of its
    # Authentication-Results header. Only that server's verdicts are trusted; without it
    # every broker mail is unverified and no confirmation link is opened.
    imap_authserv_id: str | None = None
    # The mail Key Vault the web UI saves the mailbox settings to and the jobs read them
    # from with their managed identity. Not a secret; None outside Azure.
    mail_vault_uri: str | None = None
    # The broker catalog (DBR_CATALOG_FILE); None means the one bundled with the package.
    # The jobs and the web UI read the same setting, so the Sending page's previews and
    # the send gate's letter fingerprint come from the catalog a cycle uses.
    catalog_file: Path | None = None
    # At most this many emails per household per UTC day (DBR_DAILY_SEND_LIMIT); the rest
    # are held back for a later day (dbr.outbox). 0 sends none.
    daily_send_limit: int = 100

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        default_dir = Path.home() / ".local" / "share" / "dbr"
        household = e.get("DBR_HOUSEHOLD_FILE")
        smtp_username = e.get("DBR_SMTP_USERNAME") or None
        smtp_password = e.get("DBR_SMTP_PASSWORD") or None
        return cls(
            data_dir=Path(e.get("DBR_DATA_DIR") or default_dir),
            household_file=Path(household) if household else None,
            # Off unless set on purpose. Nothing leaves while this is off.
            sending_enabled=_flag(e.get("DBR_SENDING_ENABLED")),
            azure_openai_endpoint=e.get("AZURE_OPENAI_ENDPOINT") or None,
            azure_openai_deployment=e.get("AZURE_OPENAI_DEPLOYMENT") or None,
            smtp_host=e.get("DBR_SMTP_HOST") or None,
            smtp_port=_port(e.get("DBR_SMTP_PORT"), 587, "DBR_SMTP_PORT"),
            smtp_username=smtp_username,
            smtp_password=smtp_password,
            imap_host=e.get("DBR_IMAP_HOST") or None,
            imap_port=_port(e.get("DBR_IMAP_PORT"), 993, "DBR_IMAP_PORT"),
            # The alias mailbox usually has one login for both: IMAP falls back to SMTP's.
            imap_username=e.get("DBR_IMAP_USERNAME") or smtp_username,
            imap_password=e.get("DBR_IMAP_PASSWORD") or smtp_password,
            imap_authserv_id=_authserv_id(e.get("DBR_IMAP_AUTHSERV_ID")),
            mail_vault_uri=_vault_uri(e.get("DBR_MAIL_VAULT_URI")),
            catalog_file=Path(catalog) if (catalog := e.get("DBR_CATALOG_FILE")) else None,
            daily_send_limit=_count(e.get("DBR_DAILY_SEND_LIMIT"), 100, "DBR_DAILY_SEND_LIMIT"),
        )
