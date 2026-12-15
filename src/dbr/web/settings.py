"""Web UI settings, read from the environment. Real values never live in the repo.

``DBR_WEB_AUTH``: ``entra`` (the default) or ``local``.

- ``entra``: the app sits behind Azure Container Apps built-in authentication (Entra
  ID), and refuses to start unless ``CONTAINER_APP_NAME`` is set (Container Apps sets
  it). The platform signs the owner in and adds ``X-MS-CLIENT-PRINCIPAL-ID`` to each
  request (it strips any such header a client sends). Only object IDs listed in
  ``DBR_WEB_ALLOWED_PRINCIPAL_IDS`` get in; an empty list lets no one in.
  ``DBR_WEB_SECRET`` (at least 32 characters) signs the CSRF cookie and is required.
- ``local``: no sign-in, only when bound to a loopback address. The secret is random
  per process unless ``DBR_WEB_SECRET`` is set.
"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
from dataclasses import dataclass, field
from enum import StrEnum

MIN_SECRET_LENGTH = 32


class AuthMode(StrEnum):
    ENTRA = "entra"
    LOCAL = "local"


class WebSettingsError(ValueError):
    """A setting is missing or wrong. Messages name the variable, never its value."""


def is_loopback(host: str) -> bool:
    text = host.strip().strip("[]").lower()
    if text == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


# An Entra object ID: a GUID in its usual 8-4-4-4-12 hex form.
_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _principals(value: str | None) -> frozenset[str]:
    """The allow-list's object IDs. An entry that is not a GUID (a placeholder such as
    ``none``) is dropped, so it matches no one; a list of only such entries is empty."""
    entries = (p.strip().lower() for p in (value or "").split(","))
    return frozenset(p for p in entries if _GUID.fullmatch(p))


@dataclass(frozen=True)
class WebSettings:
    auth: AuthMode
    allowed_principal_ids: frozenset[str] = field(default_factory=frozenset, repr=False)
    secret: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, *, local: bool = False) -> WebSettings:
        e = os.environ if env is None else env
        mode_text = "local" if local else (e.get("DBR_WEB_AUTH") or "entra").strip().lower()
        try:
            mode = AuthMode(mode_text)
        except ValueError as exc:
            raise WebSettingsError("DBR_WEB_AUTH must be entra or local") from exc
        secret = e.get("DBR_WEB_SECRET") or ""
        if mode is AuthMode.ENTRA and not (e.get("CONTAINER_APP_NAME") or "").strip():
            # Entra mode trusts headers that only Container Apps built-in sign-in sets,
            # so it never starts anywhere else (Container Apps sets CONTAINER_APP_NAME).
            raise WebSettingsError(
                "entra mode runs only in Azure Container Apps behind its sign-in "
                "(CONTAINER_APP_NAME is not set); on your own computer use dbr web --local"
            )
        if mode is AuthMode.ENTRA:
            if len(secret) < MIN_SECRET_LENGTH:
                raise WebSettingsError(
                    f"DBR_WEB_SECRET must be set (at least {MIN_SECRET_LENGTH} characters) "
                    "for DBR_WEB_AUTH=entra"
                )
        elif len(secret) < MIN_SECRET_LENGTH:
            secret = secrets.token_urlsafe(48)  # local: a fresh secret per process
        return cls(
            auth=mode,
            allowed_principal_ids=_principals(e.get("DBR_WEB_ALLOWED_PRINCIPAL_IDS")),
            secret=secret,
        )

    def check_host(self, host: str) -> None:
        """Local mode is only for this computer: refuse any non-loopback bind."""
        if self.auth is AuthMode.LOCAL and not is_loopback(host):
            raise WebSettingsError(
                "local mode only binds to 127.0.0.1, ::1 or localhost (no sign-in)"
            )
