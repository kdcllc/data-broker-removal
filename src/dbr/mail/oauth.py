"""Microsoft sign-in (OAuth2) for an Outlook.com broker mailbox.

Outlook.com takes no passwords from outside mail apps (Basic authentication ended on
2024-09-16), so SMTP and IMAP log in with SASL XOAUTH2: the signed-in account's address
and a short-lived access token. The owner signs in once on the web UI's Mailbox page
(the device code flow, ``dbr.web.outlook``); the refresh token from that sign-in is
kept in the mail Key Vault (``dbr.mail.vault``, ``dbr-mail-oauth``) and exchanged for
an access token at run time by ``TokenProvider``.

Microsoft may hand back a new refresh token with each exchange. The provider keeps
using the new one and writes it back to the vault (best effort: a failed write is
reported by the error's class and the run goes on with the access token it has). The
write-back only replaces the token this provider started from, so a newer sign-in
saved meanwhile on the Mailbox page is never overwritten by an older one.

The XOAUTH2 user is always the signed-in account's own address; the From address may
be an alias of it (with the alias as the XOAUTH2 user, Outlook.com refuses the login).

Nothing here prints or keeps a token, a device code or the server's error text: an
error names a fixed OAuth error code from ``KNOWN_ERRORS`` or the exception's class.
``msal`` is imported only when an application is built, and tests pass a fake
``app_factory``, so no test reaches Microsoft.
"""

from __future__ import annotations

import dataclasses
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from dbr.mail import MailError

AUTHORITY = "consumers"  # personal Microsoft accounts only (Outlook.com)
AUTHORITY_URL = f"https://login.microsoftonline.com/{AUTHORITY}"
SCOPES = (
    "https://outlook.office.com/SMTP.Send",
    "https://outlook.office.com/IMAP.AccessAsUser.All",
)
SMTP_HOST = "smtp-mail.outlook.com"
SMTP_PORT = 587  # STARTTLS
IMAP_HOST = "outlook.office365.com"
IMAP_PORT = 993  # TLS
# An access token is refreshed this long before Microsoft says it expires.
EXPIRY_MARGIN_S = 300.0
# Fixed OAuth error codes (RFC 6749, RFC 8628) that may be named in a message. Any
# other code reads as "refused": the service's own text is never shown.
KNOWN_ERRORS = frozenset(
    {
        "authorization_pending",
        "slow_down",
        "authorization_declined",
        "access_denied",
        "expired_token",
        "bad_verification_code",
        "invalid_grant",
        "invalid_client",
        "invalid_request",
        "invalid_scope",
        "unauthorized_client",
        "interaction_required",
        "consent_required",
    }
)
_CLIENT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

AppFactory = Callable[[str], Any]


class OAuthError(MailError):
    """Microsoft sign-in failed. ``kind`` is a fixed OAuth error code or an exception's
    class name, never the service's text."""

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


def client_id(value: str | None, name: str = "client_id") -> str:
    """An app registration's Application (client) ID: a GUID, lower-cased. The message
    names the setting only."""
    text = (value or "").strip().lower()
    if not _CLIENT_ID.fullmatch(text):
        raise ValueError(f"{name} must be the app's Application (client) ID, a GUID")
    return text


def error_code(result: Any) -> str:
    """The OAuth error code of an msal result when it is a known one, else
    ``refused``."""
    code = result.get("error") if isinstance(result, dict) else None
    return code if isinstance(code, str) and code in KNOWN_ERRORS else "refused"


def xoauth2(user: str, token: str) -> str:
    """The SASL XOAUTH2 initial response (before base64): the user and the token."""
    if any(c in user for c in "\x00\x01\r\n") or any(c in token for c in "\x00\x01\r\n"):
        raise ValueError("xoauth2 values must be one line")
    return f"user={user}\x01auth=Bearer {token}\x01\x01"


def public_app(client_id: str) -> Any:
    """An msal public client for personal Microsoft accounts. Needs the ``azure``
    extra (msal). Building it reaches Microsoft (the authority's metadata)."""
    import msal

    return msal.PublicClientApplication(client_id, authority=AUTHORITY_URL)


def _default_factory() -> AppFactory:
    return public_app


@dataclass(frozen=True)
class OAuthGrant:
    """A stored Microsoft sign-in: the app, the signed-in account and its refresh
    token. ``secret_store`` is the secret store it was read from (for the write-back of a new
    refresh token), or None."""

    client_id: str
    sign_in: str
    refresh_token: str = field(repr=False)
    authority: str = AUTHORITY
    secret_store: Any = field(default=None, repr=False, compare=False)


class TokenProvider:
    """Access tokens for SMTP and IMAP from a stored refresh token. Thread-safe: the
    connection check runs both sides at once."""

    def __init__(
        self,
        grant: OAuthGrant,
        *,
        app_factory: AppFactory | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._grant = grant
        self._refresh_token = grant.refresh_token
        # The refresh token the vault holds as far as this provider knows: the
        # write-back replaces only this one.
        self._stored_token = grant.refresh_token
        self._app_factory = app_factory
        self._clock = clock
        self._app: Any = None
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"TokenProvider(client_id={self._grant.client_id!r})"

    @property
    def sign_in(self) -> str:
        """The XOAUTH2 user: the signed-in account's own address."""
        return self._grant.sign_in

    @property
    def grant(self) -> OAuthGrant:
        """The grant with the newest refresh token this provider holds."""
        with self._lock:
            return dataclasses.replace(self._grant, refresh_token=self._refresh_token)

    def access_token(self) -> str:
        """A valid access token: the one held, or a new one from the refresh token."""
        with self._lock:
            if self._access_token and self._clock() < self._expires_at - EXPIRY_MARGIN_S:
                return self._access_token
            return self._refresh()

    def refresh(self) -> str:
        """A new access token from the refresh token, now (the connection check uses
        this to prove the refresh token works)."""
        with self._lock:
            return self._refresh()

    def _refresh(self) -> str:
        failure: str | None = None
        result: Any = None
        try:
            if self._app is None:
                # Looked up now, not at import: tests replace ``public_app``.
                factory = self._app_factory or _default_factory()
                self._app = factory(self._grant.client_id)
            result = self._app.acquire_token_by_refresh_token(
                self._refresh_token, scopes=list(SCOPES)
            )
        except Exception as exc:  # noqa: BLE001 - only the class is kept
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the handler, so the service's text is not kept as context.
            raise OAuthError(f"microsoft sign-in failed ({failure})", failure)
        token = result.get("access_token") if isinstance(result, dict) else None
        if not isinstance(token, str) or not token:
            kind = error_code(result)
            raise OAuthError(f"microsoft sign-in refused the refresh token ({kind})", kind)
        expires_in = result.get("expires_in")
        lifetime = float(expires_in) if isinstance(expires_in, int | float) else 3600.0
        self._access_token = token
        self._expires_at = self._clock() + lifetime
        rotated = result.get("refresh_token")
        if isinstance(rotated, str) and rotated and rotated != self._refresh_token:
            self._refresh_token = rotated
            self._write_back(rotated)
        return token

    def _write_back(self, rotated: str) -> None:
        """Save a new refresh token to the vault it came from. Best effort."""
        store = self._grant.secret_store
        if store is None:
            return
        from dbr.mail.vault import save_rotated_token

        failure: str | None = None
        try:
            if save_rotated_token(store, self._grant, self._stored_token, rotated):
                self._stored_token = rotated
        except Exception as exc:  # noqa: BLE001 - only the class is kept
            failure = getattr(exc, "kind", None) or type(exc).__name__
        if failure is not None:
            print(
                f"dbr: mail sign-in: the new refresh token was not saved ({failure}); "
                "this run goes on",
                file=sys.stderr,
            )


__all__ = [
    "AUTHORITY",
    "AUTHORITY_URL",
    "IMAP_HOST",
    "IMAP_PORT",
    "KNOWN_ERRORS",
    "SCOPES",
    "SMTP_HOST",
    "SMTP_PORT",
    "AppFactory",
    "OAuthError",
    "OAuthGrant",
    "TokenProvider",
    "client_id",
    "error_code",
    "public_app",
    "xoauth2",
]
