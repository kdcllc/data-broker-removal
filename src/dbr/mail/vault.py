"""The mailbox settings in the mail Key Vault: written by the web UI, read by the jobs.

The mail vault (``kv-<org>-dbr-mail-<env>``) holds only the alias mailbox's settings,
one secret per side, each a JSON document written in one call, so a side is never
half-saved. A mailbox that logs in with a password:

    dbr-mail-smtp  {"host", "port", "username", "password"}
    dbr-mail-imap  {"host", "port", "username", "password", "authserv_id", "folder"?}

An Outlook.com mailbox, which logs in with Microsoft sign-in (``dbr.mail.oauth``),
keeps the sign-in in a third secret and no password on either side:

    dbr-mail-oauth {"client_id", "sign_in", "refresh_token", "authority", "saved_at"}
    dbr-mail-smtp  {"auth": "oauth", "host", "port", "username", "from_address"}
    dbr-mail-imap  {"auth": "oauth", "host", "port", "username", "folder",
                    "authserv_id"?}

Disconnecting Outlook.com (the Mailbox page's Disconnect Outlook, or saving a password
mailbox over it) overwrites ``dbr-mail-oauth`` with a document that holds no refresh
token, ``{"disconnected": true, "authority", "saved_at"}``. The secret is overwritten,
not deleted, so the job's role at that secret's scope stays valid for a later sign-in.
A disconnected or missing sign-in means an Outlook.com side is not set up. Key Vault
keeps earlier versions of the secret, so the owner also revokes the app's access in
their Microsoft account (docs/DEPLOY.md).

``username`` is the signed-in account (the XOAUTH2 user), ``from_address`` the alias
mail is sent from, ``folder`` the one folder the inbox reads (``INBOX`` when absent).

The web UI's identity may write them (Key Vault Secrets Officer on this vault only).
The jobs' identity reads them (Key Vault Secrets User on this vault) and, once the
owner has turned on ``mail_oauth_ready``, holds Key Vault Secrets Officer on the one
secret ``dbr-mail-oauth``, so a job can write back a refreshed Microsoft refresh token
(``save_rotated_token``); it writes nothing else. Until then that write-back fails and
the run goes on. Terraform creates the vault and the roles, never a secret, so no value
is ever in Terraform state.

At run time ``load_mail_settings`` reads one side: ``dbr run`` the SMTP document (only
while sending is on), ``dbr inbox`` the IMAP document. The inbox job reads untrusted
mail, so it never asks for ``dbr-mail-smtp``. Both jobs share one identity, which may
read the whole vault, so this split is kept in code only (and tested). Environment
variables win: a side whose host is set in the environment (``DBR_SMTP_HOST`` or
``DBR_IMAP_HOST``) is taken from the environment as a whole, never mixed with vault
values, so a password is never sent to a host it was not saved with.

A document is checked on read with the validators ``dbr.config`` uses for the
variables. A missing, unparsable or partial document means that side is not set up:
no transport. Errors name the secret or the error's class, never a value.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from dbr.config import DEFAULT_FOLDER, authserv_id, host_name, mail_folder, port_number
from dbr.mail.oauth import AUTHORITY, IMAP_HOST, IMAP_PORT, SMTP_HOST, SMTP_PORT, OAuthGrant
from dbr.mail.oauth import client_id as checked_client_id

if TYPE_CHECKING:
    from dbr.config import Settings

Side = Literal["smtp", "imap"]
DEFAULT_PORTS = {"smtp": 587, "imap": 993}


def secret_name(side: Side) -> str:
    """The Key Vault secret that holds one side's settings: ``dbr-mail-smtp`` or
    ``dbr-mail-imap``."""
    return f"dbr-mail-{side}"


SMTP_SECRET = secret_name("smtp")
IMAP_SECRET = secret_name("imap")
# The Microsoft sign-in of an Outlook.com mailbox (its refresh token).
OAUTH_SECRET = "dbr-mail-oauth"  # noqa: S105 - a secret's name, not a value
# The per-side documents, written in this order: IMAP, then SMTP.
MAIL_SECRETS = (IMAP_SECRET, SMTP_SECRET)
# Every secret of the mail vault; an Outlook.com save writes them in this order.
ALL_SECRETS = (OAUTH_SECRET, IMAP_SECRET, SMTP_SECRET)
AUTH_KINDS = ("password", "oauth")
MAX_ADDRESS = 254
# Shown when Key Vault still holds a deleted copy of the secret after a recovery try.
DELETED_HINT = "a deleted copy of this setting is still held by Key Vault; try again in a minute"


class MailVaultError(Exception):
    """Reading or writing the mail vault failed. The message names the step and the
    error's class (``kind``), never a value or the service's own text. ``hint`` is fixed
    advice of ours for the owner, when there is any."""

    def __init__(self, message: str, kind: str = "", hint: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind or type(self).__name__
        self.hint = hint


class MailSettingsInvalid(Exception):
    """A stored document is not valid JSON or misses a setting. The message names the
    secret and the error's class only, never its content."""

    def __init__(self, secret: str, kind: str) -> None:
        super().__init__(f"{secret} is not valid ({kind}); treated as not set")
        self.secret = secret
        self.kind = kind


@dataclass(frozen=True)
class SideSettings:
    """One side's stored settings, checked. ``authserv_id`` and ``folder`` are for IMAP
    only, ``from_address`` for SMTP only. ``auth`` is ``password`` (``password`` set) or
    ``oauth`` (no password: the login uses the ``dbr-mail-oauth`` sign-in)."""

    host: str
    port: int
    username: str
    password: str | None = field(repr=False)
    authserv_id: str | None = None
    auth: str = "password"
    folder: str = DEFAULT_FOLDER
    from_address: str | None = None


@dataclass(frozen=True)
class StoredMailbox:
    """What the mail vault holds now: each side, or None when it is not set (or not
    valid; ``problems`` then names the secret and the error's class)."""

    smtp: SideSettings | None
    imap: SideSettings | None
    problems: tuple[str, ...] = ()
    oauth: OAuthGrant | None = field(default=None, repr=False)

    @property
    def disconnected(self) -> bool:
        """Whether a side logs in with Microsoft sign-in but no sign-in is stored (it was
        disconnected, or is missing or not valid): the mailbox is not set up."""
        return self.oauth is None and any(
            s is not None and s.auth == "oauth" for s in (self.smtp, self.imap)
        )

    @property
    def outlook(self) -> bool:
        """Whether both sides log in with the stored Microsoft sign-in."""
        return (
            self.oauth is not None
            and self.smtp is not None
            and self.imap is not None
            and self.smtp.auth == self.imap.auth == "oauth"
        )


@dataclass(frozen=True)
class MailboxSettings:
    """One mailbox, as the Mailbox page saves it: the address is the SMTP and the IMAP
    login. ``password`` None keeps the stored one (the web UI fills it in before the
    check and the save). ``imap_password`` is the IMAP side's password where it differs
    from ``password`` (a kept password whose two stored copies differ); None means the
    same."""

    smtp_host: str
    smtp_port: int
    imap_host: str
    imap_port: int
    address: str
    password: str | None = field(repr=False)
    authserv_id: str
    imap_password: str | None = field(default=None, repr=False)
    folder: str = DEFAULT_FOLDER

    @property
    def imap_login_password(self) -> str | None:
        return self.imap_password or self.password


@dataclass(frozen=True)
class OutlookMailbox:
    """An Outlook.com mailbox, as the Mailbox page connects it: the app registration,
    the signed-in account (the XOAUTH2 user), the alias mail is sent from, the folder
    the inbox reads and, after the sign-in, the refresh token. ``authserv_id`` may be
    None: sender checks are then off and no confirmation link is opened."""

    client_id: str
    sign_in: str
    from_address: str
    folder: str = DEFAULT_FOLDER
    authserv_id: str | None = None
    refresh_token: str = field(default="", repr=False)
    smtp_host: str = SMTP_HOST
    smtp_port: int = SMTP_PORT
    imap_host: str = IMAP_HOST
    imap_port: int = IMAP_PORT

    @property
    def grant(self) -> OAuthGrant:
        return OAuthGrant(self.client_id, self.sign_in, self.refresh_token)


class SecretStore(Protocol):
    """Where the mailbox settings live. Every call is blocking; the web UI runs them in
    a worker thread."""

    def get(self, name: str) -> str | None:
        """The secret's value, or None when it does not exist (or is empty)."""
        ...

    def set(self, name: str, value: str) -> None:
        """Store a new version of the secret."""
        ...

    def status(self, names: Iterable[str]) -> dict[str, datetime | None]:
        """For each name, when it was last saved, or None when it is not set. Reads
        metadata only, never a value."""
        ...


class MemorySecretStore:
    """An in-memory store for tests and dry runs. ``reads`` lists every name asked for."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self._values = dict(values or {})
        self._updated = {name: datetime.now(UTC) for name in self._values}
        self.reads: list[str] = []
        self.writes: list[str] = []

    def __repr__(self) -> str:
        return f"MemorySecretStore(names={sorted(self._values)})"

    def get(self, name: str) -> str | None:
        self.reads.append(name)
        return self._values.get(name) or None

    def set(self, name: str, value: str) -> None:
        self.writes.append(name)
        self._values[name] = value
        self._updated[name] = datetime.now(UTC)

    def status(self, names: Iterable[str]) -> dict[str, datetime | None]:
        return {n: self._updated.get(n) if self._values.get(n) else None for n in names}


_CONFLICT = "conflict"


class KeyVaultSecretStore:
    """The mail Key Vault, through the official SDK (needs the ``azure`` extra).

    Signs in with the managed identity named by ``client_id`` (Container Apps passes
    the identity's client ID as ``AZURE_CLIENT_ID``); without one, with
    ``DefaultAzureCredential`` (for example ``az login`` on the owner's computer)."""

    def __init__(self, vault_uri: str, client_id: str | None = None) -> None:
        from azure.identity import DefaultAzureCredential, ManagedIdentityCredential
        from azure.keyvault.secrets import SecretClient

        credential: Any = (
            ManagedIdentityCredential(client_id=client_id)
            if client_id
            else DefaultAzureCredential(exclude_interactive_browser_credential=True)
        )
        self.vault_uri = vault_uri
        # Few retries and short timeouts: a page waits on these calls.
        self._client = SecretClient(
            vault_url=vault_uri,
            credential=credential,
            retry_total=2,
            connection_timeout=10,
            read_timeout=20,
        )

    def __repr__(self) -> str:
        return f"KeyVaultSecretStore(vault_uri={self.vault_uri!r})"

    def _call(self, step: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        from azure.core.exceptions import ResourceNotFoundError

        failure: str | None = None
        result: Any = None
        try:
            result = fn(*args, **kwargs)
        except ResourceNotFoundError:
            return None
        except Exception as exc:  # noqa: BLE001 - only the class is kept
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the handler, so the service's text is not kept as context.
            raise MailVaultError(f"mail vault {step} failed ({failure})", failure)
        return result

    def _try_set(self, name: str, value: str) -> str | None:
        """None when the write worked, ``_CONFLICT`` on a 409 (a deleted secret of this
        name is still held for recovery), else the error's class name."""
        from azure.core.exceptions import HttpResponseError, ResourceExistsError

        try:
            self._client.set_secret(name, value, content_type="application/json")
        except ResourceExistsError:
            return _CONFLICT
        except HttpResponseError as exc:
            return _CONFLICT if exc.status_code == 409 else type(exc).__name__
        except Exception as exc:  # noqa: BLE001 - only the class is kept
            return type(exc).__name__
        return None

    def get(self, name: str) -> str | None:
        secret = self._call("read", self._client.get_secret, name)
        return (secret.value or None) if secret is not None else None

    def set(self, name: str, value: str) -> None:
        failure = self._try_set(name, value)
        if failure == _CONFLICT:
            # Purge protection keeps a deleted secret recoverable, and its name cannot be
            # set until it is recovered (Key Vault Secrets Officer may recover).
            recovered = True
            try:
                self._client.begin_recover_deleted_secret(name).wait()
            except Exception:  # noqa: BLE001 - only whether it worked matters
                recovered = False
            failure = self._try_set(name, value) if recovered else _CONFLICT
        if failure == _CONFLICT:
            raise MailVaultError(
                f"mail vault write failed ({DELETED_HINT})", "ResourceExistsError", DELETED_HINT
            )
        if failure is not None:
            raise MailVaultError(f"mail vault write failed ({failure})", failure)

    def status(self, names: Iterable[str]) -> dict[str, datetime | None]:
        wanted = list(names)
        out: dict[str, datetime | None] = dict.fromkeys(wanted)

        def listing() -> None:
            for props in self._client.list_properties_of_secrets():
                if props.name in out and props.enabled is not False:
                    out[props.name] = props.updated_on or props.created_on

        self._call("status", listing)
        return out


def store_for(settings: Settings, client_id: str | None = None) -> SecretStore | None:
    """The mail vault named by ``DBR_MAIL_VAULT_URI``, or None when it is not set.
    Raises ImportError without the ``azure`` extra."""
    if not settings.mail_vault_uri:
        return None
    return KeyVaultSecretStore(settings.mail_vault_uri, client_id)


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise KeyError(name)
    if any(c in value for c in "\r\n\x00"):
        raise ValueError(f"{name} must be one line")
    return value


def _address(value: Any, name: str) -> str:
    """One plain email address (no spaces, one @, at most ``MAX_ADDRESS`` characters)."""
    text = _required_text(value, name).strip()
    local, at, domain = text.rpartition("@")
    if not at or not local or "." not in domain or len(text) > MAX_ADDRESS:
        raise ValueError(f"{name} must be one email address")
    if any(c.isspace() or c in '<>,;"' for c in text):
        raise ValueError(f"{name} must be one email address")
    return text


def parse_side(side: Side, text: str | None) -> SideSettings | None:
    """One side's document, checked with the validators ``dbr.config`` uses. None when
    the secret is not set; raises MailSettingsInvalid (the secret's name and the error's
    class, never the content) when it is not valid JSON or a setting is missing."""
    if text is None:
        return None
    secret = secret_name(side)
    failure: str | None = None
    parsed: SideSettings | None = None
    try:
        doc = json.loads(text)
        if not isinstance(doc, dict):
            raise TypeError(secret)
        auth = doc.get("auth", "password")
        if auth not in AUTH_KINDS:
            raise ValueError("auth")
        oauth = auth == "oauth"
        host = host_name(_required_text(doc.get("host"), "host"), f"{secret}.host")
        port = doc.get("port")
        if isinstance(port, bool) or not isinstance(port, int | str) or port == "":
            raise KeyError("port")
        checked_port = port_number(str(port), DEFAULT_PORTS[side], f"{secret}.port")
        server_id = None
        folder = DEFAULT_FOLDER
        if side == "imap":
            raw_id = doc.get("authserv_id")
            if not oauth or raw_id is not None:
                # Required with a password, as before; optional for Outlook.com, whose
                # owner reads it from a received mail and may add it later.
                server_id = authserv_id(
                    _required_text(raw_id, "authserv_id"), f"{secret}.authserv_id"
                )
            raw_folder = doc.get("folder")
            if raw_folder is not None and not isinstance(raw_folder, str):
                raise TypeError("folder")
            folder = mail_folder(raw_folder, f"{secret}.folder")
        if host is None or (side == "imap" and not oauth and server_id is None):
            raise KeyError("host")
        if oauth and "password" in doc:
            raise ValueError("password")  # an OAuth side never holds one
        parsed = SideSettings(
            host=host,
            port=checked_port,
            username=(
                _address(doc.get("username"), "username")
                if oauth
                else _required_text(doc.get("username"), "username").strip()
            ),
            password=None if oauth else _required_text(doc.get("password"), "password"),
            authserv_id=server_id,
            auth=auth,
            folder=folder,
            from_address=(
                _address(doc.get("from_address"), "from_address")
                if oauth and side == "smtp"
                else None
            ),
        )
    except Exception as exc:  # noqa: BLE001 - only the class is kept
        failure = type(exc).__name__
    if failure is not None:
        # Raised outside the handler: a JSON error carries the document as context.
        raise MailSettingsInvalid(secret, failure)
    return parsed


def side_document(side: Side, mailbox: MailboxSettings) -> str:
    """One side's JSON document, ready for ``set``. The mailbox must carry its
    password."""
    password = mailbox.password if side == "smtp" else mailbox.imap_login_password
    if not password:
        raise ValueError("saving needs the password")
    doc: dict[str, Any] = {
        "host": mailbox.smtp_host if side == "smtp" else mailbox.imap_host,
        "port": mailbox.smtp_port if side == "smtp" else mailbox.imap_port,
        "username": mailbox.address,
        "password": password,
    }
    if side == "imap":
        doc["authserv_id"] = mailbox.authserv_id
        if mailbox.folder != DEFAULT_FOLDER:
            doc["folder"] = mailbox.folder
    return json.dumps(doc)


def parse_oauth(text: str | None) -> OAuthGrant | None:
    """The ``dbr-mail-oauth`` document, checked. None when the secret is not set or
    holds a disconnected sign-in; raises MailSettingsInvalid (the secret's name and the
    error's class only)."""
    if text is None:
        return None
    failure: str | None = None
    parsed: OAuthGrant | None = None
    try:
        doc = json.loads(text)
        if not isinstance(doc, dict):
            raise TypeError(OAUTH_SECRET)
        if doc.get("disconnected") is True:
            # Outlook.com was disconnected: no sign-in, whatever else the document holds.
            return None
        if doc.get("authority", AUTHORITY) != AUTHORITY:
            raise ValueError("authority")
        app = doc.get("client_id")
        if not isinstance(app, str):
            raise KeyError("client_id")
        token = _required_text(doc.get("refresh_token"), "refresh_token")
        parsed = OAuthGrant(
            client_id=checked_client_id(app),
            sign_in=_address(doc.get("sign_in"), "sign_in"),
            refresh_token=token,
        )
    except Exception as exc:  # noqa: BLE001 - only the class is kept
        failure = type(exc).__name__
    if failure is not None:
        raise MailSettingsInvalid(OAUTH_SECRET, failure)
    return parsed


def oauth_document(grant: OAuthGrant, saved_at: datetime | None = None) -> str:
    """The ``dbr-mail-oauth`` JSON document, ready for ``set``."""
    if not grant.refresh_token:
        raise ValueError("saving needs the refresh token")
    when = (saved_at or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps(
        {
            "client_id": grant.client_id,
            "sign_in": grant.sign_in,
            "refresh_token": grant.refresh_token,
            "authority": AUTHORITY,
            "saved_at": when,
        }
    )


def disconnected_document(saved_at: datetime | None = None) -> str:
    """The ``dbr-mail-oauth`` document of a disconnected sign-in: no refresh token."""
    when = (saved_at or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({"disconnected": True, "authority": AUTHORITY, "saved_at": when})


def outlook_documents(mailbox: OutlookMailbox) -> list[tuple[str, str]]:
    """The three documents of an Outlook.com mailbox, in the order they are written:
    the sign-in, then IMAP, then SMTP. Neither side holds a password."""
    imap: dict[str, Any] = {
        "auth": "oauth",
        "host": mailbox.imap_host,
        "port": mailbox.imap_port,
        "username": mailbox.sign_in,
        "folder": mailbox.folder,
    }
    if mailbox.authserv_id:
        imap["authserv_id"] = mailbox.authserv_id
    smtp = {
        "auth": "oauth",
        "host": mailbox.smtp_host,
        "port": mailbox.smtp_port,
        "username": mailbox.sign_in,
        "from_address": mailbox.from_address,
    }
    return [
        (OAUTH_SECRET, oauth_document(mailbox.grant)),
        (IMAP_SECRET, json.dumps(imap)),
        (SMTP_SECRET, json.dumps(smtp)),
    ]


def save_rotated_token(store: SecretStore, grant: OAuthGrant, expected: str, rotated: str) -> bool:
    """Write a refresh token Microsoft rotated back to ``dbr-mail-oauth``, in one call,
    but only while the vault still holds the sign-in this run read (same app, account
    and the refresh token ``expected``). Returns False and writes nothing when a newer
    sign-in was saved meanwhile. Not atomic (Key Vault has no compare-and-set), but the
    read right before the write keeps an older run from replacing a new sign-in."""
    try:
        current = parse_oauth(store.get(OAUTH_SECRET))
    except MailSettingsInvalid:
        return False
    if current is None or (current.client_id, current.sign_in.lower(), current.refresh_token) != (
        grant.client_id,
        grant.sign_in.lower(),
        expected,
    ):
        return False
    store.set(OAUTH_SECRET, oauth_document(dataclasses.replace(current, refresh_token=rotated)))
    return True


def read_stored(store: SecretStore) -> StoredMailbox:
    """Both sides as stored, for the web UI (the form's defaults and a kept password).
    Raises MailVaultError when the vault cannot be read; a side that is not valid is
    None, with the problem named in ``problems``."""
    sides: dict[str, SideSettings | None] = {}
    problems: list[str] = []
    for side in ("smtp", "imap"):
        try:
            sides[side] = parse_side(side, store.get(secret_name(side)))
        except MailSettingsInvalid as exc:
            sides[side] = None
            problems.append(str(exc))
    grant: OAuthGrant | None = None
    if any(s is not None and s.auth == "oauth" for s in sides.values()):
        # Read only when a side uses it: a password mailbox never needs the token.
        try:
            grant = parse_oauth(store.get(OAUTH_SECRET))
        except MailSettingsInvalid as exc:
            problems.append(str(exc))
    return StoredMailbox(
        smtp=sides["smtp"], imap=sides["imap"], problems=tuple(problems), oauth=grant
    )


def load_mail_settings(
    settings: Settings, side: Side, open_store: Callable[[], SecretStore | None]
) -> tuple[Settings, str, str | None]:
    """``settings`` with one side's mailbox settings filled in from the mail vault.

    Returns the settings, where that side came from and a problem, if any. The source
    is ``env`` (its host is set in the environment, which wins; the vault is not
    opened), ``vault``, or ``none`` (no vault: ``open_store`` gave None). Only that
    side's secret is read. A document that is not valid leaves the side unset (no
    transport) and the problem names the secret and the error's class. Raises
    MailVaultError when the vault cannot be read."""
    host = settings.smtp_host if side == "smtp" else settings.imap_host
    if host:
        return settings, "env", None
    store = open_store()
    if store is None:
        return settings, "none", None
    problem: str | None = None
    grant: OAuthGrant | None = None
    try:
        stored = parse_side(side, store.get(secret_name(side)))
        if stored is not None and stored.auth == "oauth":
            raw = store.get(OAUTH_SECRET)
            grant = parse_oauth(raw)
            if grant is None:
                # Missing, or disconnected on the Mailbox page: not set up.
                raise MailSettingsInvalid(OAUTH_SECRET, "Disconnected" if raw else "NotSet")
            if grant.sign_in.lower() != stored.username.lower():
                # A sign-in saved for another account than this side's: not set up
                # until the Mailbox page saves both again.
                raise MailSettingsInvalid(OAUTH_SECRET, "SignInMismatch")
            grant = dataclasses.replace(grant, secret_store=store)
    except MailSettingsInvalid as exc:
        stored, grant, problem = None, None, str(exc)
    if stored is None:
        # Not set up: the side is cleared, so nothing from the environment (such as the
        # SMTP password, which the IMAP login falls back to) stands in for it.
        cleared: dict[str, Any] = {
            f"{side}_host": None,
            f"{side}_username": None,
            f"{side}_password": None,
            f"{side}_oauth": None,
        }
        if side == "imap":
            cleared["imap_authserv_id"] = None
        else:
            cleared["smtp_from"] = None
        return dataclasses.replace(settings, **cleared), "vault", problem
    values: dict[str, Any] = {
        f"{side}_host": stored.host,
        f"{side}_port": stored.port,
        f"{side}_username": stored.username,
        f"{side}_password": stored.password,
        f"{side}_oauth": grant,
    }
    if side == "imap":
        values["imap_authserv_id"] = stored.authserv_id
        values["imap_folder"] = stored.folder
    else:
        values["smtp_from"] = stored.from_address
    return dataclasses.replace(settings, **values), "vault", None


def same_servers(mailbox: MailboxSettings, stored: StoredMailbox) -> bool:
    """Whether the form's servers, ports, address and authserv-id are exactly what is
    stored on both sides: only then may a blank password keep the stored one."""
    smtp, imap = stored.smtp, stored.imap
    if smtp is None or imap is None or "oauth" in (smtp.auth, imap.auth):
        # An Outlook.com side holds no password to keep.
        return False
    return (
        (smtp.host, smtp.port, smtp.username)
        == (mailbox.smtp_host, mailbox.smtp_port, mailbox.address)
        and (imap.host, imap.port, imap.username)
        == (mailbox.imap_host, mailbox.imap_port, mailbox.address)
        and imap.authserv_id == mailbox.authserv_id
    )


def save_mailbox(store: SecretStore, mailbox: MailboxSettings) -> None:
    """Write both sides, each as one document in one call: IMAP first, then SMTP. A
    side is never half-saved. The mailbox must carry its password (a kept one too).

    When the vault holds a ``dbr-mail-oauth`` secret (seen from its metadata, never its
    value), it is overwritten first with a disconnected document, so a password mailbox
    never leaves an Outlook.com refresh token live in the vault.

    Raises MailVaultError naming which side was saved; the class of the error only."""
    documents = [(name, side_document(side, mailbox)) for side, name in _ORDER]
    if store.status([OAUTH_SECRET]).get(OAUTH_SECRET) is not None:
        documents.insert(0, (OAUTH_SECRET, disconnected_document()))
    _write_documents(store, documents)


def disconnect_outlook(store: SecretStore) -> None:
    """Overwrite ``dbr-mail-oauth`` with a disconnected document (no refresh token), in
    one call. The SMTP and IMAP documents are left as they are; an Outlook.com side
    without a sign-in is not set up. Raises MailVaultError (the error's class only)."""
    _write_documents(store, [(OAUTH_SECRET, disconnected_document())])


def save_outlook(store: SecretStore, mailbox: OutlookMailbox) -> None:
    """Write an Outlook.com mailbox: the sign-in, then IMAP, then SMTP, each one
    document in one call. Raises MailVaultError naming what was saved."""
    _write_documents(store, outlook_documents(mailbox))


def _write_documents(store: SecretStore, documents: list[tuple[str, str]]) -> None:
    saved: list[str] = []
    failure: MailVaultError | None = None
    for name, value in documents:
        try:
            store.set(name, value)
        except MailVaultError as exc:
            failure = exc
            break
        except Exception as exc:  # noqa: BLE001 - only the class is kept
            kind = type(exc).__name__
            failure = MailVaultError(f"mail vault write failed ({kind})", kind)
            break
        saved.append(name)
    if failure is not None:
        unsaved = ", ".join(name for name, _ in documents if name not in saved)
        done = f"{', '.join(saved)} saved, {unsaved} not saved" if saved else "nothing saved"
        raise MailVaultError(f"{done}: {failure}", failure.kind, failure.hint)


_ORDER: tuple[tuple[Side, str], ...] = (("imap", IMAP_SECRET), ("smtp", SMTP_SECRET))
