"""The mail vault: the jobs' runtime loader, the web UI's writer and the connection
check. Offline: an in-memory store, fake Key Vault clients and fake smtplib/imaplib."""

from __future__ import annotations

import imaplib
import smtplib
import traceback
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from dbr.cli import main
from dbr.config import Settings
from dbr.mail import MailError
from dbr.mail.check import check_imap, check_mailbox, check_smtp
from dbr.mail.imap import ImapReader
from dbr.mail.smtp import from_settings as smtp_from_settings
from dbr.mail.vault import (
    IMAP_SECRETS,
    SMTP_SECRETS,
    KeyVaultSecretStore,
    MailboxSettings,
    MailVaultError,
    MemorySecretStore,
    load_mail_settings,
    save_mailbox,
)
from dbr.models import Household

from .conftest import EXAMPLE, FIXTURES

PASSWORD = "vault-s3cret-test"
VAULT = {
    "dbr-smtp-host": "smtp.example.test",
    "dbr-smtp-port": "465",
    "dbr-smtp-username": "removals@example.test",
    "dbr-smtp-password": PASSWORD,
    "dbr-imap-host": "imap.example.test",
    "dbr-imap-port": "993",
    "dbr-imap-username": "removals@example.test",
    "dbr-imap-password": PASSWORD,
    "dbr-imap-authserv-id": "MX.Example.TEST",
}
VAULT_URI = "https://kv-test-dbr-mail-prod.vault.azure.net/"


def _settings(**env: str) -> Settings:
    return Settings.from_env({"DBR_MAIL_VAULT_URI": VAULT_URI, **env})


# --- the runtime loader ---------------------------------------------------------------


def test_vault_values_fill_the_smtp_side_and_read_only_smtp_secrets():
    store = MemorySecretStore(VAULT)
    settings, source = load_mail_settings(_settings(), "smtp", lambda: store)
    assert source == "vault"
    assert (settings.smtp_host, settings.smtp_port) == ("smtp.example.test", 465)
    assert settings.smtp_username == "removals@example.test"
    assert settings.smtp_password == PASSWORD
    assert set(store.reads) <= set(SMTP_SECRETS)
    assert settings.imap_host is None and settings.imap_password is None
    household = Household.model_validate(
        {
            "id": "h",
            "residence_state": "NC",
            "contact_email": "removals@example.test",
            "members": [],
        }
    )
    assert smtp_from_settings(settings, household) is not None


def test_the_inbox_side_never_asks_for_any_smtp_secret():
    store = MemorySecretStore(VAULT)
    settings, source = load_mail_settings(_settings(), "imap", lambda: store)
    assert source == "vault"
    assert set(store.reads) == set(IMAP_SECRETS)
    assert not any(name.startswith("dbr-smtp-") for name in store.reads)
    assert settings.smtp_password is None and settings.smtp_host is None
    assert settings.imap_password == PASSWORD and settings.imap_authserv_id == "mx.example.test"
    assert ImapReader.from_settings(settings) is not None


def test_the_inbox_side_never_falls_back_to_an_smtp_password():
    # Only the SMTP side in the environment: the IMAP side still comes from the vault,
    # whole, and an empty IMAP password there stays empty.
    store = MemorySecretStore({k: v for k, v in VAULT.items() if k != "dbr-imap-password"})
    env = {
        "DBR_SMTP_HOST": "smtp.env.test",
        "DBR_SMTP_USERNAME": "env@example.test",
        "DBR_SMTP_PASSWORD": "env-smtp-password",
    }
    settings, source = load_mail_settings(_settings(**env), "imap", lambda: store)
    assert source == "vault" and settings.imap_password is None
    assert ImapReader.from_settings(settings) is None


@pytest.mark.parametrize("side", ["smtp", "imap"])
def test_the_environment_wins_and_the_vault_is_not_opened(side):
    env = {
        "DBR_SMTP_HOST": "smtp.env.test",
        "DBR_SMTP_USERNAME": "env@example.test",
        "DBR_SMTP_PASSWORD": "env-password",
        "DBR_IMAP_HOST": "imap.env.test",
    }
    opened = []
    settings, source = load_mail_settings(_settings(**env), side, lambda: opened.append(1))
    assert source == "env" and opened == []
    assert settings.smtp_host == "smtp.env.test" and settings.imap_host == "imap.env.test"
    assert settings.imap_password == "env-password"  # the existing env fallback


def test_no_vault_leaves_the_settings_alone():
    settings = Settings.from_env({})
    assert load_mail_settings(settings, "smtp", lambda: None) == (settings, "none")


@pytest.mark.parametrize("missing", ["dbr-smtp-host", "dbr-smtp-password", "dbr-smtp-username"])
def test_a_missing_secret_means_mail_is_not_configured(missing):
    store = MemorySecretStore({k: v for k, v in VAULT.items() if k != missing})
    settings, _ = load_mail_settings(_settings(), "smtp", lambda: store)
    household = Household.model_validate(
        {
            "id": "h",
            "residence_state": "NC",
            "contact_email": "removals@example.test",
            "members": [],
        }
    )
    assert smtp_from_settings(settings, household) is None


def test_missing_ports_use_the_defaults():
    store = MemorySecretStore({k: v for k, v in VAULT.items() if not k.endswith("-port")})
    smtp, _ = load_mail_settings(_settings(), "smtp", lambda: store)
    imap, _ = load_mail_settings(_settings(), "imap", lambda: store)
    assert smtp.smtp_port == 587 and imap.imap_port == 993


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("dbr-smtp-port", "not-a-port"),
        ("dbr-smtp-host", "smtp.example.test:25"),
    ],
)
def test_a_malformed_vault_value_names_the_secret_never_the_value(name, value):
    store = MemorySecretStore({**VAULT, name: value})
    with pytest.raises(ValueError, match=name) as info:
        load_mail_settings(_settings(), "smtp", lambda: store)
    assert value not in str(info.value)


def test_the_vault_address_is_checked():
    assert _settings().mail_vault_uri == VAULT_URI
    for bad in ("http://kv.vault.azure.net/", "kv.vault.azure.net", "https://a b/"):
        with pytest.raises(ValueError, match="DBR_MAIL_VAULT_URI"):
            Settings.from_env({"DBR_MAIL_VAULT_URI": bad})


# --- the Key Vault store: class names only ----------------------------------------------


def _vault_store(client) -> KeyVaultSecretStore:
    store = KeyVaultSecretStore.__new__(KeyVaultSecretStore)
    store.vault_uri = VAULT_URI
    store._client = client
    return store


def test_key_vault_store_reads_writes_and_lists_metadata_only():
    from azure.core.exceptions import ResourceNotFoundError

    when = datetime(2026, 12, 1, tzinfo=UTC)

    class Client:
        def __init__(self):
            self.set_calls = []

        def get_secret(self, name):
            if name == "dbr-imap-host":
                raise ResourceNotFoundError("missing")
            return SimpleNamespace(value="v-" + name)

        def set_secret(self, name, value, **kw):
            self.set_calls.append((name, kw))

        def list_properties_of_secrets(self):
            return [
                SimpleNamespace(
                    name="dbr-smtp-host", enabled=True, updated_on=when, created_on=None
                ),
                SimpleNamespace(
                    name="dbr-smtp-port", enabled=False, updated_on=when, created_on=None
                ),
                SimpleNamespace(
                    name="dbr-web-secret", enabled=True, updated_on=when, created_on=None
                ),
            ]

    client = Client()
    store = _vault_store(client)
    assert store.get("dbr-smtp-host") == "v-dbr-smtp-host"
    assert store.get("dbr-imap-host") is None
    store.set("dbr-smtp-host", "x")
    assert client.set_calls == [("dbr-smtp-host", {"content_type": "text/plain"})]
    status = store.status(["dbr-smtp-host", "dbr-smtp-port", "dbr-imap-host"])
    assert status == {"dbr-smtp-host": when, "dbr-smtp-port": None, "dbr-imap-host": None}


def test_key_vault_errors_carry_the_class_only_and_no_context():
    from azure.core.exceptions import HttpResponseError

    class Client:
        def get_secret(self, name):
            raise HttpResponseError(f"Forbidden reading {PASSWORD}")

        def set_secret(self, name, value, **kw):
            raise HttpResponseError(f"Forbidden writing {value}")

    store = _vault_store(Client())
    for call in (lambda: store.get("dbr-smtp-password"), lambda: store.set("x", PASSWORD)):
        with pytest.raises(MailVaultError) as info:
            call()
        assert info.value.kind == "HttpResponseError"
        assert PASSWORD not in str(info.value)
        assert info.value.__context__ is None and info.value.__cause__ is None
        assert PASSWORD not in "".join(traceback.format_exception(info.value))


def test_save_mailbox_writes_passwords_last_and_reports_how_far_it_got():
    mailbox = MailboxSettings(
        smtp_host="smtp.example.test",
        smtp_port=587,
        imap_host="imap.example.test",
        imap_port=993,
        address="removals@example.test",
        password=PASSWORD,
        authserv_id="mx.example.test",
    )
    store = MemorySecretStore()
    save_mailbox(store, mailbox)
    assert store.writes[-2:] == ["dbr-smtp-password", "dbr-imap-password"]
    assert len(store.writes) == 9

    class Failing(MemorySecretStore):
        def set(self, name, value):
            if len(self.writes) == 3:
                raise MailVaultError("mail vault write failed (Boom)", "Boom")
            super().set(name, value)

    with pytest.raises(MailVaultError, match=r"after 3 of 9 values \(Boom\)") as info:
        save_mailbox(Failing(), mailbox)
    assert info.value.kind == "Boom"
    kept = MemorySecretStore()
    save_mailbox(kept, MailboxSettings(**{**mailbox.__dict__, "password": None}))
    assert len(kept.writes) == 7 and "dbr-smtp-password" not in kept.writes


def test_mailbox_settings_hide_the_password():
    mailbox = MailboxSettings("s.test", 587, "i.test", 993, "a@example.test", PASSWORD, "m.test")
    assert PASSWORD not in repr(mailbox) and PASSWORD not in repr(MemorySecretStore(VAULT))


# --- the CLI ----------------------------------------------------------------------------


def _clean_env(monkeypatch):
    for name in (
        "DBR_SMTP_HOST",
        "DBR_SMTP_PORT",
        "DBR_SMTP_USERNAME",
        "DBR_SMTP_PASSWORD",
        "DBR_IMAP_HOST",
        "DBR_IMAP_PORT",
        "DBR_IMAP_USERNAME",
        "DBR_IMAP_PASSWORD",
        "DBR_IMAP_AUTHSERV_ID",
        "DBR_SENDING_ENABLED",
        "AZURE_OPENAI_ENDPOINT",
        "AZURE_CLIENT_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DBR_MAIL_VAULT_URI", VAULT_URI)


def _inbox(tmp_path):
    return [
        "inbox",
        "--household",
        str(EXAMPLE),
        "--catalog",
        str(FIXTURES / "search_catalog.yaml"),
        "--data-dir",
        str(tmp_path),
    ]


def test_cli_inbox_with_an_empty_vault_reads_nothing_and_succeeds(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)
    store = MemorySecretStore()
    monkeypatch.setattr("dbr.cli.store_for", lambda settings, client_id=None: store)
    assert main(_inbox(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "not set up yet" in out and "nothing read" in out
    assert not any(name.startswith("dbr-smtp-") for name in store.reads)


def test_cli_inbox_reads_the_imap_side_from_the_vault(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)
    store = MemorySecretStore(VAULT)
    monkeypatch.setattr("dbr.cli.store_for", lambda settings, client_id=None: store)
    seen = {}

    class Box:
        def __init__(self, host, port, ssl_context=None, timeout=None):
            seen["server"] = (host, port)

        def login(self, user, password):
            seen["login"] = (user, password == PASSWORD)
            return "OK", []

        def select(self, *a, **kw):
            return "OK", [b"0"]

        def response(self, code):
            return code, [b"5"]

        def uid(self, command, *args):
            return "OK", [b""]

        def logout(self):
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", Box)
    assert main(_inbox(tmp_path)) == 0
    out = capsys.readouterr().out
    assert seen == {"server": ("imap.example.test", 993), "login": ("removals@example.test", True)}
    assert "sender checks: on" in out and PASSWORD not in out
    assert set(store.reads) == set(IMAP_SECRETS)


def test_cli_run_reads_only_the_smtp_side(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)
    store = MemorySecretStore(VAULT)
    monkeypatch.setattr("dbr.cli.store_for", lambda settings, client_id=None: store)
    code = main(
        [
            "run",
            "--household",
            str(EXAMPLE),
            "--catalog",
            str(FIXTURES / "catalog.yaml"),
            "--fixtures",
            str(FIXTURES / "search"),
            "--data-dir",
            str(tmp_path),
        ]
    )
    assert code == 0 and "sending off" in capsys.readouterr().out
    assert store.reads and set(store.reads) <= set(SMTP_SECRETS)


def test_cli_vault_failure_is_one_line_with_the_class_only(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)

    class Down(MemorySecretStore):
        def get(self, name):
            raise MailVaultError("mail vault read failed (ServiceRequestError)", "X")

    monkeypatch.setattr("dbr.cli.store_for", lambda settings, client_id=None: Down())
    assert main(_inbox(tmp_path)) == 1
    err = capsys.readouterr().err
    assert err.strip() == "dbr: mail vault read failed (ServiceRequestError)"


def test_cli_passes_the_managed_identity_client_id(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("AZURE_CLIENT_ID", "client-id-test")
    seen = []

    def fake(settings, client_id=None):
        seen.append((settings.mail_vault_uri, client_id))
        return MemorySecretStore()

    monkeypatch.setattr("dbr.cli.store_for", fake)
    main(_inbox(tmp_path))
    assert seen == [(VAULT_URI, "client-id-test")]


# --- the connection check -------------------------------------------------------------


class FakeSMTP:
    instances: list[FakeSMTP] = []
    login_error: Exception | None = None
    offer_starttls = True

    def __init__(self, host, port, timeout=None, context=None):
        self.calls: list[str] = []
        self.context = context
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")
        return False

    def ehlo(self, name=""):
        self.calls.append("ehlo")

    def has_extn(self, name):
        return self.offer_starttls

    def starttls(self, context=None):
        self.context = context
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append("login")
        if FakeSMTP.login_error is not None:
            raise FakeSMTP.login_error

    def __getattr__(self, name):
        raise AssertionError(f"the check must not call {name}")


class FakeSMTPSSL(FakeSMTP):
    pass


class FakeIMAP:
    instances: list[FakeIMAP] = []
    login_error: Exception | None = None

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.calls: list[tuple] = []
        self.ssl_context = ssl_context
        FakeIMAP.instances.append(self)

    def login(self, user, password):
        self.calls.append(("login",))
        if FakeIMAP.login_error is not None:
            raise FakeIMAP.login_error
        return "OK", []

    def select(self, mailbox="INBOX", readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"3"]

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", []

    def __getattr__(self, name):
        raise AssertionError(f"the check must not call {name}")


@pytest.fixture
def fakes(monkeypatch):
    FakeSMTP.instances, FakeIMAP.instances = [], []
    FakeSMTP.login_error = FakeIMAP.login_error = None
    FakeSMTP.offer_starttls = True
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTPSSL)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)


MAILBOX = MailboxSettings(
    smtp_host="smtp.example.test",
    smtp_port=587,
    imap_host="imap.example.test",
    imap_port=993,
    address="removals@example.test",
    password=PASSWORD,
    authserv_id="mx.example.test",
)


async def test_check_logs_in_and_leaves_on_both_sides(fakes):
    result = await check_mailbox(MAILBOX)
    assert result.ok
    smtp = FakeSMTP.instances[0]
    assert smtp.calls == ["ehlo", "starttls", "ehlo", "login", "quit"]
    assert smtp.context is not None and smtp.context.check_hostname
    imap = FakeIMAP.instances[0]
    assert imap.calls == [("login",), ("select", "INBOX", True), ("logout",)]
    assert imap.ssl_context.check_hostname


def test_check_uses_implicit_tls_on_465(fakes):
    assert check_smtp(MailboxSettings(**{**MAILBOX.__dict__, "smtp_port": 465})) is None
    assert type(FakeSMTP.instances[0]) is FakeSMTPSSL
    assert FakeSMTP.instances[0].calls == ["login", "quit"]


def test_check_refuses_a_server_without_starttls_before_login(fakes):
    FakeSMTP.offer_starttls = False
    assert check_smtp(MAILBOX) == "StartTlsMissing"
    assert "login" not in FakeSMTP.instances[0].calls


async def test_check_failures_name_the_side_and_class_only(fakes):
    FakeSMTP.login_error = smtplib.SMTPAuthenticationError(535, f"bad {PASSWORD}".encode())
    FakeIMAP.login_error = imaplib.IMAP4.error(f"LOGIN failed for {PASSWORD}")
    result = await check_mailbox(MAILBOX)
    assert result.smtp == "SMTPAuthenticationError" and result.imap == "IMAP4.error"
    assert PASSWORD not in repr(result)
    assert FakeIMAP.instances[0].calls[-1] == ("logout",)


async def test_check_times_out(monkeypatch):
    import time

    import dbr.mail.check as check

    monkeypatch.setattr(check, "check_smtp", lambda mailbox: time.sleep(0.5))
    monkeypatch.setattr(check, "check_imap", lambda mailbox: None)
    result = await check_mailbox(MAILBOX, timeout_s=0.05)
    assert result.smtp == "TimeoutError" and result.imap is None


def test_check_imap_reports_a_refused_inbox(fakes, monkeypatch):
    monkeypatch.setattr(FakeIMAP, "select", lambda self, *a, **kw: ("NO", [b"no"]))
    assert check_imap(MAILBOX) == "MailError"
    assert issubclass(MailError, Exception)


def test_key_vault_store_signs_in_with_the_managed_identity(monkeypatch):
    import azure.identity
    import azure.keyvault.secrets

    made = {}

    class MI:
        def __init__(self, client_id=None):
            made["mi"] = client_id

    class Default:
        def __init__(self, **kw):
            made["default"] = kw

    class Client:
        def __init__(self, vault_url, credential, **kw):
            made["client"] = (vault_url, type(credential).__name__, kw)

    monkeypatch.setattr(azure.identity, "ManagedIdentityCredential", MI)
    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", Default)
    monkeypatch.setattr(azure.keyvault.secrets, "SecretClient", Client)
    KeyVaultSecretStore(VAULT_URI, "client-id-test")
    assert made["mi"] == "client-id-test"
    assert made["client"] == (VAULT_URI, "MI", {"retry_total": 2})
    KeyVaultSecretStore(VAULT_URI)
    assert "default" in made  # no client id: az login or the like, never a browser prompt
