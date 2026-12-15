"""The mailbox settings in the mail Key Vault: written by the web UI, read by the jobs.

The mail vault (``kv-<org>-dbr-mail-<env>``) holds only the alias mailbox's settings,
one secret each, named ``dbr-<side>-<setting>``:

    dbr-smtp-host  dbr-smtp-port  dbr-smtp-username  dbr-smtp-password
    dbr-imap-host  dbr-imap-port  dbr-imap-username  dbr-imap-password
    dbr-imap-authserv-id

The web UI's identity may write them (Key Vault Secrets Officer on this vault only);
the jobs' identity may read them (Key Vault Secrets User). Terraform creates the vault
and the roles, never a secret, so no value is ever in Terraform state.

At run time ``load_mail_settings`` reads one side: ``dbr run`` the SMTP side, ``dbr
inbox`` the IMAP side and the authserv-id. The inbox job reads untrusted mail, so it
never asks for ``dbr-smtp-password`` (or any SMTP value). Environment variables win: a
side whose host is set in the environment (``DBR_SMTP_HOST`` or ``DBR_IMAP_HOST``) is
taken from the environment as a whole, never mixed with vault values, so a password is
never sent to a host it was not saved with. A missing secret means that setting is not
set, the same as an empty variable; with no host or password there is no transport.

Errors name the secret or the error's class, never a value.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from dbr.config import authserv_id, host_name, port_number

if TYPE_CHECKING:
    from dbr.config import Settings

Side = Literal["smtp", "imap"]
SMTP_SETTINGS = ("host", "port", "username", "password")
IMAP_SETTINGS = ("host", "port", "username", "password", "authserv_id")
DEFAULT_PORTS = {"smtp": 587, "imap": 993}


def secret_name(side: Side, setting: str) -> str:
    """The Key Vault secret name of one setting, e.g. ``dbr-imap-authserv-id``. Built
    from the setting's name, so the code holds no literal that reads as a password."""
    return f"dbr-{side}-{setting.replace('_', '-')}"


SMTP_SECRETS = tuple(secret_name("smtp", s) for s in SMTP_SETTINGS)
IMAP_SECRETS = tuple(secret_name("imap", s) for s in IMAP_SETTINGS)
ALL_SECRETS = SMTP_SECRETS + IMAP_SECRETS
PASSWORD_SECRETS = (secret_name("smtp", "password"), secret_name("imap", "password"))


class MailVaultError(Exception):
    """Reading or writing the mail vault failed. The message names the step and the
    error's class (``kind``), never a value or the service's own text."""

    def __init__(self, message: str, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind or type(self).__name__


@dataclass(frozen=True)
class MailboxSettings:
    """One mailbox, as the Mailbox page saves it: the address is the SMTP and the IMAP
    login. ``password`` None keeps the stored one."""

    smtp_host: str
    smtp_port: int
    imap_host: str
    imap_port: int
    address: str
    password: str | None = field(repr=False)
    authserv_id: str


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
        # Few retries: a page waits on these calls.
        self._client = SecretClient(vault_url=vault_uri, credential=credential, retry_total=2)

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

    def get(self, name: str) -> str | None:
        secret = self._call("read", self._client.get_secret, name)
        return (secret.value or None) if secret is not None else None

    def set(self, name: str, value: str) -> None:
        self._call("write", self._client.set_secret, name, value, content_type="text/plain")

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


def load_mail_settings(
    settings: Settings, side: Side, open_store: Callable[[], SecretStore | None]
) -> tuple[Settings, str]:
    """``settings`` with one side's mailbox settings filled in from the mail vault.

    Returns the settings and where that side came from: ``env`` (its host is set in the
    environment, which wins; the vault is not opened), ``vault``, or ``none`` (no vault:
    ``open_store`` gave None). Only that side's secrets are read. Raises MailVaultError
    when the vault cannot be read and ValueError (naming the secret, never its value)
    for a malformed port, host or authserv-id."""
    host = settings.smtp_host if side == "smtp" else settings.imap_host
    if host:
        return settings, "env"
    store = open_store()
    if store is None:
        return settings, "none"
    names = SMTP_SETTINGS if side == "smtp" else IMAP_SETTINGS
    raw = {s: store.get(secret_name(side, s)) for s in names}
    values: dict[str, Any] = {
        f"{side}_host": host_name(raw["host"], secret_name(side, "host")),
        f"{side}_port": port_number(raw["port"], DEFAULT_PORTS[side], secret_name(side, "port")),
        f"{side}_username": (raw["username"] or "").strip() or None,
        f"{side}_password": raw["password"] or None,
    }
    if side == "imap":
        values["imap_authserv_id"] = authserv_id(
            raw["authserv_id"], secret_name("imap", "authserv_id")
        )
    return dataclasses.replace(settings, **values), "vault"


def save_mailbox(store: SecretStore, mailbox: MailboxSettings) -> None:
    """Write the mailbox's settings: everything but the passwords first, then the
    password to both sides (unless ``mailbox.password`` is None, which keeps it).

    Raises MailVaultError naming how far it got; the class of the error only."""
    values = {
        secret_name("smtp", "host"): mailbox.smtp_host,
        secret_name("smtp", "port"): str(mailbox.smtp_port),
        secret_name("smtp", "username"): mailbox.address,
        secret_name("imap", "host"): mailbox.imap_host,
        secret_name("imap", "port"): str(mailbox.imap_port),
        secret_name("imap", "username"): mailbox.address,
        secret_name("imap", "authserv_id"): mailbox.authserv_id,
    }
    if mailbox.password is not None:
        for name in PASSWORD_SECRETS:
            values[name] = mailbox.password
    done = 0
    failure: str | None = None
    for name, value in values.items():
        try:
            store.set(name, value)
        except MailVaultError as exc:
            failure = exc.kind
            break
        except Exception as exc:  # noqa: BLE001 - only the class is kept
            failure = type(exc).__name__
            break
        done += 1
    if failure is not None:
        raise MailVaultError(
            f"saving stopped after {done} of {len(values)} values ({failure})", failure
        )
