"""The mail vault: the jobs' runtime loader, the web UI's writer and the connection
check. Offline: an in-memory store, fake Key Vault clients and fake smtplib/imaplib."""

from __future__ import annotations

import imaplib
import json
import smtplib
import threading
import traceback
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from dbr.cli import main
from dbr.config import Settings
from dbr.mail import MailError
from dbr.mail.check import BUSY, CheckBusy, check_imap, check_mailbox, check_smtp
from dbr.mail.imap import ImapReader
from dbr.mail.smtp import from_settings as smtp_from_settings
from dbr.mail.vault import (
    DELETED_HINT,
    IMAP_SECRET,
    MAIL_SECRETS,
    SMTP_SECRET,
    KeyVaultSecretStore,
    MailboxSettings,
    MailVaultError,
    MemorySecretStore,
    load_mail_settings,
    parse_side,
    read_stored,
    same_servers,
    save_mailbox,
)
from dbr.models import Household

from .conftest import EXAMPLE, FIXTURES, household_switch_on

PASSWORD = "vault-s3cret-test"
SMTP_DOC = {
    "host": "smtp.example.test",
    "port": 465,
    "username": "removals@example.test",
    "password": PASSWORD,
}
IMAP_DOC = {
    "host": "imap.example.test",
    "port": 993,
    "username": "removals@example.test",
    "password": PASSWORD,
    "authserv_id": "MX.Example.TEST",
}
VAULT = {"dbr-mail-smtp": json.dumps(SMTP_DOC), "dbr-mail-imap": json.dumps(IMAP_DOC)}
VAULT_URI = "https://kv-test-dbr-mail-prod.vault.azure.net/"


def _settings(**env: str) -> Settings:
    return Settings.from_env({"DBR_MAIL_VAULT_URI": VAULT_URI, **env})


# --- the runtime loader ---------------------------------------------------------------


def test_vault_values_fill_the_smtp_side_and_read_only_smtp_secrets():
    store = MemorySecretStore(VAULT)
    settings, source, problem = load_mail_settings(_settings(), "smtp", lambda: store)
    assert source == "vault" and problem is None
    assert (settings.smtp_host, settings.smtp_port) == ("smtp.example.test", 465)
    assert settings.smtp_username == "removals@example.test"
    assert settings.smtp_password == PASSWORD
    assert store.reads == [SMTP_SECRET]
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


def test_the_inbox_side_reads_only_the_imap_document():
    store = MemorySecretStore(VAULT)
    settings, source, _ = load_mail_settings(_settings(), "imap", lambda: store)
    assert source == "vault"
    assert store.reads == [IMAP_SECRET] and SMTP_SECRET not in store.reads
    assert settings.smtp_password is None and settings.smtp_host is None
    assert settings.imap_password == PASSWORD and settings.imap_authserv_id == "mx.example.test"
    assert ImapReader.from_settings(settings) is not None


def test_the_inbox_side_never_falls_back_to_an_smtp_password():
    # Only the SMTP side in the environment: the IMAP side still comes from the vault,
    # whole, and an empty IMAP password there stays empty.
    store = MemorySecretStore({SMTP_SECRET: VAULT[SMTP_SECRET]})
    env = {
        "DBR_SMTP_HOST": "smtp.env.test",
        "DBR_SMTP_USERNAME": "env@example.test",
        "DBR_SMTP_PASSWORD": "env-smtp-password",
    }
    settings, source, _ = load_mail_settings(_settings(**env), "imap", lambda: store)
    assert source == "vault" and settings.imap_password is None
    assert ImapReader.from_settings(settings) is None
    assert store.reads == [IMAP_SECRET]


@pytest.mark.parametrize("side", ["smtp", "imap"])
def test_the_environment_wins_and_the_vault_is_not_opened(side):
    env = {
        "DBR_SMTP_HOST": "smtp.env.test",
        "DBR_SMTP_USERNAME": "env@example.test",
        "DBR_SMTP_PASSWORD": "env-password",
        "DBR_IMAP_HOST": "imap.env.test",
    }
    opened = []
    settings, source, _ = load_mail_settings(_settings(**env), side, lambda: opened.append(1))
    assert source == "env" and opened == []
    assert settings.smtp_host == "smtp.env.test" and settings.imap_host == "imap.env.test"
    assert settings.imap_password == "env-password"  # the existing env fallback


def test_no_vault_leaves_the_settings_alone():
    settings = Settings.from_env({})
    assert load_mail_settings(settings, "smtp", lambda: None) == (settings, "none", None)


_HOUSEHOLD = {"id": "h", "residence_state": "NC", "contact_email": "a@example.test", "members": []}


@pytest.mark.parametrize("missing", ["host", "port", "username", "password"])
def test_a_partial_document_means_mail_is_not_configured(missing):
    doc = {k: v for k, v in SMTP_DOC.items() if k != missing}
    store = MemorySecretStore({SMTP_SECRET: json.dumps(doc)})
    settings, source, problem = load_mail_settings(_settings(), "smtp", lambda: store)
    assert (
        source == "vault"
        and problem == f"{SMTP_SECRET} is not valid (KeyError); treated as not set"
    )
    assert settings.smtp_host is None and settings.smtp_password is None
    assert smtp_from_settings(settings, Household.model_validate(_HOUSEHOLD)) is None


def test_an_imap_document_without_an_authserv_id_is_not_configured():
    doc = {k: v for k, v in IMAP_DOC.items() if k != "authserv_id"}
    store = MemorySecretStore({IMAP_SECRET: json.dumps(doc)})
    settings, _, problem = load_mail_settings(_settings(), "imap", lambda: store)
    assert problem and "KeyError" in problem and settings.imap_password is None


def test_a_missing_document_means_not_configured_without_a_problem():
    settings, source, problem = load_mail_settings(_settings(), "smtp", lambda: MemorySecretStore())
    assert (source, problem) == ("vault", None) and settings.smtp_host is None


@pytest.mark.parametrize(
    "text",
    [
        f'{{"host": "smtp.example.test", "password": "{PASSWORD}"',  # cut short
        f'["smtp.example.test", 587, "a@example.test", "{PASSWORD}"]',
        json.dumps({**SMTP_DOC, "port": "not-a-port"}),
        json.dumps({**SMTP_DOC, "port": True}),
        json.dumps({**SMTP_DOC, "host": "smtp.example.test:25"}),
        json.dumps({**SMTP_DOC, "username": "a@example.test\r\nBcc: b@example.test"}),
        json.dumps({**SMTP_DOC, "password": ""}),
    ],
)
def test_a_bad_document_is_not_configured_and_never_echoed(text):
    store = MemorySecretStore({SMTP_SECRET: text})
    settings, source, problem = load_mail_settings(_settings(), "smtp", lambda: store)
    assert source == "vault" and settings.smtp_password is None
    assert problem.startswith(f"{SMTP_SECRET} is not valid (")
    assert PASSWORD not in problem and "example.test" not in problem
    with pytest.raises(Exception) as info:
        parse_side("smtp", text)
    assert info.value.__context__ is None and info.value.__cause__ is None
    assert PASSWORD not in "".join(traceback.format_exception(info.value))


def test_missing_ports_are_partial_but_string_ports_are_read():
    store = MemorySecretStore({SMTP_SECRET: json.dumps({**SMTP_DOC, "port": "465"})})
    smtp, _, problem = load_mail_settings(_settings(), "smtp", lambda: store)
    assert problem is None and smtp.smtp_port == 465
    imap, _, _ = load_mail_settings(_settings(), "imap", lambda: MemorySecretStore(VAULT))
    assert imap.imap_port == 993 and imap.imap_authserv_id == "mx.example.test"


def test_read_stored_names_a_bad_side_and_keeps_the_good_one():
    store = MemorySecretStore({**VAULT, SMTP_SECRET: "{not json"})
    stored = read_stored(store)
    assert stored.smtp is None and stored.imap is not None
    assert stored.problems == (f"{SMTP_SECRET} is not valid (JSONDecodeError); treated as not set",)
    assert PASSWORD not in repr(stored)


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
            if name == IMAP_SECRET:
                raise ResourceNotFoundError("missing")
            return SimpleNamespace(value="v-" + name)

        def set_secret(self, name, value, **kw):
            self.set_calls.append((name, kw))

        def list_properties_of_secrets(self):
            return [
                SimpleNamespace(name=SMTP_SECRET, enabled=True, updated_on=when, created_on=None),
                SimpleNamespace(name=IMAP_SECRET, enabled=False, updated_on=when, created_on=None),
                SimpleNamespace(
                    name="dbr-web-secret", enabled=True, updated_on=when, created_on=None
                ),
            ]

    client = Client()
    store = _vault_store(client)
    assert store.get(SMTP_SECRET) == "v-" + SMTP_SECRET
    assert store.get(IMAP_SECRET) is None
    store.set(SMTP_SECRET, "{}")
    assert client.set_calls == [(SMTP_SECRET, {"content_type": "application/json"})]
    status = store.status([SMTP_SECRET, IMAP_SECRET, "dbr-other"])
    assert status == {SMTP_SECRET: when, IMAP_SECRET: None, "dbr-other": None}


class _DeletedClient:
    """A fake SecretClient whose secret was deleted and is still held for recovery."""

    def __init__(self, conflicts: int, recover_fails: bool = False, status_409: bool = False):
        self.conflicts = conflicts
        self.recover_fails = recover_fails
        self.status_409 = status_409
        self.calls: list[str] = []

    def set_secret(self, name, value, **kw):
        from azure.core.exceptions import HttpResponseError, ResourceExistsError

        self.calls.append("set")
        if self.conflicts:
            self.conflicts -= 1
            if self.status_409:
                error = HttpResponseError(f"Conflict {value}")
                error.status_code = 409
                raise error
            raise ResourceExistsError(f"ObjectIsDeletedButRecoverable {value}")

    def list_properties_of_secrets(self):
        return []  # no dbr-mail-oauth: a password save writes only the two sides

    def begin_recover_deleted_secret(self, name):
        self.calls.append("recover")
        if self.recover_fails:
            raise RuntimeError("Forbidden")
        return SimpleNamespace(wait=lambda: self.calls.append("wait"))


@pytest.mark.parametrize("status_409", [False, True])
def test_a_deleted_secret_is_recovered_then_set_again(status_409):
    client = _DeletedClient(conflicts=1, status_409=status_409)
    _vault_store(client).set(SMTP_SECRET, PASSWORD)
    assert client.calls == ["set", "recover", "wait", "set"]


@pytest.mark.parametrize("client", [_DeletedClient(conflicts=2), _DeletedClient(1, True)])
def test_a_deleted_secret_that_stays_deleted_gets_the_fixed_hint(client):
    with pytest.raises(MailVaultError) as info:
        _vault_store(client).set(SMTP_SECRET, PASSWORD)
    assert info.value.hint == DELETED_HINT and DELETED_HINT in str(info.value)
    assert PASSWORD not in "".join(traceback.format_exception(info.value))
    assert info.value.__context__ is None
    with pytest.raises(MailVaultError, match="try again in a minute") as saved:
        save_mailbox(_vault_store(_DeletedClient(conflicts=5)), MAILBOX)
    assert saved.value.hint == DELETED_HINT and str(saved.value).startswith("nothing saved")


def test_key_vault_errors_carry_the_class_only_and_no_context():
    from azure.core.exceptions import HttpResponseError

    class Client:
        def get_secret(self, name):
            raise HttpResponseError(f"Forbidden reading {PASSWORD}")

        def set_secret(self, name, value, **kw):
            raise HttpResponseError(f"Forbidden writing {value}")

    store = _vault_store(Client())
    for call in (lambda: store.get(SMTP_SECRET), lambda: store.set("x", PASSWORD)):
        with pytest.raises(MailVaultError) as info:
            call()
        assert info.value.kind == "HttpResponseError"
        assert PASSWORD not in str(info.value)
        assert info.value.__context__ is None and info.value.__cause__ is None
        assert PASSWORD not in "".join(traceback.format_exception(info.value))


def test_save_mailbox_writes_one_document_per_side_imap_first():
    store = MemorySecretStore()
    save_mailbox(store, MAILBOX)
    assert store.writes == [IMAP_SECRET, SMTP_SECRET] and tuple(store.writes) == MAIL_SECRETS
    assert json.loads(store.get(SMTP_SECRET)) == {
        "host": "smtp.example.test",
        "port": 587,
        "username": "removals@example.test",
        "password": PASSWORD,
    }
    assert json.loads(store.get(IMAP_SECRET)) == {
        "host": "imap.example.test",
        "port": 993,
        "username": "removals@example.test",
        "password": PASSWORD,
        "authserv_id": "mx.example.test",
    }
    stored = read_stored(store)
    assert stored.problems == () and same_servers(MAILBOX, stored)


def test_save_mailbox_keeps_a_different_imap_password():
    store = MemorySecretStore()
    save_mailbox(store, MailboxSettings(**{**MAILBOX.__dict__, "imap_password": "other-pw"}))
    assert json.loads(store.get(IMAP_SECRET))["password"] == "other-pw"
    assert json.loads(store.get(SMTP_SECRET))["password"] == PASSWORD


def test_save_mailbox_reports_which_side_was_saved():
    class Failing(MemorySecretStore):
        def set(self, name, value):
            if name == SMTP_SECRET:
                raise MailVaultError("mail vault write failed (Boom)", "Boom")
            super().set(name, value)

    store = Failing()
    with pytest.raises(MailVaultError) as info:
        save_mailbox(store, MAILBOX)
    assert str(info.value) == (
        f"{IMAP_SECRET} saved, {SMTP_SECRET} not saved: mail vault write failed (Boom)"
    )
    assert info.value.kind == "Boom" and store.writes == [IMAP_SECRET]
    with pytest.raises(ValueError, match="password"):
        save_mailbox(MemorySecretStore(), MailboxSettings(**{**MAILBOX.__dict__, "password": None}))


@pytest.mark.parametrize(
    "change",
    [
        {"smtp_host": "smtp.other.test"},
        {"smtp_port": 465},
        {"imap_host": "imap.other.test"},
        {"imap_port": 143},
        {"address": "other@example.test"},
        {"authserv_id": "mx.other.test"},
    ],
)
def test_same_servers_is_false_for_any_change(change):
    store = MemorySecretStore()
    save_mailbox(store, MAILBOX)
    assert not same_servers(MailboxSettings(**{**MAILBOX.__dict__, **change}), read_stored(store))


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
    assert store.reads == [IMAP_SECRET]


def test_cli_inbox_with_a_bad_document_reads_nothing_and_names_only_the_class(
    tmp_path, capsys, monkeypatch
):
    _clean_env(monkeypatch)
    store = MemorySecretStore({IMAP_SECRET: f'{{"password": "{PASSWORD}"'})
    monkeypatch.setattr("dbr.cli.store_for", lambda settings, client_id=None: store)
    assert main(_inbox(tmp_path)) == 0
    captured = capsys.readouterr()
    assert "nothing read" in captured.out
    assert captured.err.strip() == (
        f"dbr: mail settings: {IMAP_SECRET} is not valid (JSONDecodeError); treated as not set"
    )
    assert PASSWORD not in captured.out + captured.err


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
    assert store.reads == [IMAP_SECRET]


def _run_args(tmp_path):
    return [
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


def test_cli_run_with_sending_on_reads_only_the_smtp_side(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("DBR_SENDING_ENABLED", "true")
    store = MemorySecretStore(VAULT)
    monkeypatch.setattr("dbr.cli.store_for", lambda settings, client_id=None: store)
    sent = []

    async def no_send(self, *args, **kwargs):
        sent.append(1)
        raise MailError("not in tests")

    monkeypatch.setattr("dbr.mail.smtp.SmtpTransport.send", no_send)
    household_switch_on(tmp_path, catalog=FIXTURES / "catalog.yaml")
    assert main(_run_args(tmp_path)) == 0
    assert store.reads == [SMTP_SECRET]


def test_cli_run_with_sending_off_does_not_read_the_vault(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)

    class Down(MemorySecretStore):
        def get(self, name):
            raise MailVaultError("mail vault read failed (ServiceRequestError)", "X")

    opened = []

    def down(settings, client_id=None):
        opened.append(1)
        return Down()

    monkeypatch.setattr("dbr.cli.store_for", down)
    assert main(_run_args(tmp_path)) == 0
    captured = capsys.readouterr()
    assert "sending off" in captured.out and opened == []
    assert captured.err.strip() == "dbr: sending is off: mail settings not read, no email transport"


def test_cli_run_with_sending_on_and_the_vault_down_fails(tmp_path, capsys, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("DBR_SENDING_ENABLED", "true")

    class Down(MemorySecretStore):
        def get(self, name):
            raise MailVaultError("mail vault read failed (ServiceRequestError)", "X")

    monkeypatch.setattr("dbr.cli.store_for", lambda settings, client_id=None: Down())
    household_switch_on(tmp_path, catalog=FIXTURES / "catalog.yaml")
    assert main(_run_args(tmp_path)) == 1
    assert "mail vault read failed (ServiceRequestError)" in capsys.readouterr().err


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


def _wait_idle():
    import concurrent.futures

    import dbr.mail.check as check

    concurrent.futures.wait(list(check._running), timeout=5)
    for _ in range(100):  # the done callbacks run just after
        if not check.running():
            return
        threading.Event().wait(0.01)
    raise AssertionError("a check thread is still running")


async def test_check_times_out_and_socket_timeouts_never_exceed_it(monkeypatch):
    import dbr.mail.check as check

    release = threading.Event()
    seen = []

    def slow(mailbox, timeout_s):
        seen.append(timeout_s)
        release.wait(5)

    def quick(mailbox, timeout_s):
        seen.append(timeout_s)

    monkeypatch.setattr(check, "check_smtp", slow)
    monkeypatch.setattr(check, "check_imap", quick)
    try:
        result = await check_mailbox(MAILBOX, timeout_s=0.05)
        assert result.smtp == "TimeoutError" and result.imap is None
        assert seen == [0.05, 0.05]
    finally:
        release.set()
        _wait_idle()


async def test_a_new_check_is_refused_while_a_timed_out_one_still_runs(monkeypatch):
    import dbr.mail.check as check

    release = threading.Event()
    calls = []

    def slow(mailbox, timeout_s):
        calls.append("smtp")
        release.wait(5)

    def quick(mailbox, timeout_s):
        calls.append("imap")

    monkeypatch.setattr(check, "check_smtp", slow)
    monkeypatch.setattr(check, "check_imap", quick)
    try:
        assert (await check_mailbox(MAILBOX, timeout_s=0.05)).smtp == "TimeoutError"
        with pytest.raises(CheckBusy, match=BUSY):
            await check_mailbox(MAILBOX, timeout_s=0.05)
        assert calls.count("smtp") == 1  # the refused check started nothing
    finally:
        release.set()
        _wait_idle()
    assert (await check_mailbox(MAILBOX, timeout_s=1)).ok
    _wait_idle()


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
    assert made["client"] == (
        VAULT_URI,
        "MI",
        {"retry_total": 2, "connection_timeout": 10, "read_timeout": 20},
    )
    KeyVaultSecretStore(VAULT_URI)
    assert "default" in made  # no client id: az login or the like, never a browser prompt
