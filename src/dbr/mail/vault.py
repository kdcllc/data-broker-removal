"""The mailbox settings in the mail Key Vault: written by the web UI, read by the jobs.

The mail vault (``kv-<org>-dbr-mail-<env>``) holds only the alias mailbox's settings,
one secret per side, each a JSON document written in one call, so a side is never
half-saved:

    dbr-mail-smtp  {"host", "port", "username", "password"}
    dbr-mail-imap  {"host", "port", "username", "password", "authserv_id"}

The web UI's identity may write them (Key Vault Secrets Officer on this vault only);
the jobs' identity may read them (Key Vault Secrets User). Terraform creates the vault
and the roles, never a secret, so no value is ever in Terraform state.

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

from dbr.config import authserv_id, host_name, port_number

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
# Written in this order: IMAP, then SMTP.
MAIL_SECRETS = (IMAP_SECRET, SMTP_SECRET)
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
    """One side's stored settings, checked. ``authserv_id`` is for IMAP only."""

    host: str
    port: int
    username: str
    password: str = field(repr=False)
    authserv_id: str | None = None


@dataclass(frozen=True)
class StoredMailbox:
    """What the mail vault holds now: each side, or None when it is not set (or not
    valid; ``problems`` then names the secret and the error's class)."""

    smtp: SideSettings | None
    imap: SideSettings | None
    problems: tuple[str, ...] = ()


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

    @property
    def imap_login_password(self) -> str | None:
        return self.imap_password or self.password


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
        host = host_name(_required_text(doc.get("host"), "host"), f"{secret}.host")
        port = doc.get("port")
        if isinstance(port, bool) or not isinstance(port, int | str) or port == "":
            raise KeyError("port")
        checked_port = port_number(str(port), DEFAULT_PORTS[side], f"{secret}.port")
        server_id = None
        if side == "imap":
            server_id = authserv_id(
                _required_text(doc.get("authserv_id"), "authserv_id"), f"{secret}.authserv_id"
            )
        if host is None or (side == "imap" and server_id is None):
            raise KeyError("host")
        parsed = SideSettings(
            host=host,
            port=checked_port,
            username=_required_text(doc.get("username"), "username").strip(),
            password=_required_text(doc.get("password"), "password"),
            authserv_id=server_id,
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
    return json.dumps(doc)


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
    return StoredMailbox(smtp=sides["smtp"], imap=sides["imap"], problems=tuple(problems))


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
    try:
        stored = parse_side(side, store.get(secret_name(side)))
    except MailSettingsInvalid as exc:
        stored, problem = None, str(exc)
    if stored is None:
        # Not set up: the side is cleared, so nothing from the environment (such as the
        # SMTP password, which the IMAP login falls back to) stands in for it.
        cleared: dict[str, Any] = {
            f"{side}_host": None,
            f"{side}_username": None,
            f"{side}_password": None,
        }
        if side == "imap":
            cleared["imap_authserv_id"] = None
        return dataclasses.replace(settings, **cleared), "vault", problem
    values: dict[str, Any] = {
        f"{side}_host": stored.host,
        f"{side}_port": stored.port,
        f"{side}_username": stored.username,
        f"{side}_password": stored.password,
    }
    if side == "imap":
        values["imap_authserv_id"] = stored.authserv_id
    return dataclasses.replace(settings, **values), "vault", None


def same_servers(mailbox: MailboxSettings, stored: StoredMailbox) -> bool:
    """Whether the form's servers, ports, address and authserv-id are exactly what is
    stored on both sides: only then may a blank password keep the stored one."""
    smtp, imap = stored.smtp, stored.imap
    if smtp is None or imap is None:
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

    Raises MailVaultError naming which side was saved; the class of the error only."""
    documents = [(name, side_document(side, mailbox)) for side, name in _ORDER]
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
