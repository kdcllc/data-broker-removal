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


def _authserv_id(value: str | None) -> str | None:
    text = (value or "").strip().lower().rstrip(".")
    if not text:
        return None
    if not _HOSTLIKE.match(text):
        # The value is not echoed: the message names the variable only.
        raise ValueError("DBR_IMAP_AUTHSERV_ID must be a host name like mx.example.com")
    return text


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    household_file: Path | None
    sending_enabled: bool
    azure_openai_endpoint: str | None
    azure_openai_deployment: str | None
    # The household's dedicated alias mailbox. In Azure these are Container Apps secrets
    # backed by Key Vault. Logins and passwords are kept out of repr() and str().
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
        )
