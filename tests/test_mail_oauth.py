"""An Outlook.com mailbox: Microsoft sign-in (OAuth2) tokens, the mail vault's sign-in
document, XOAUTH2 logins for SMTP and IMAP, the folder the inbox reads and the
connection check. Offline: a fake msal application, an in-memory store and fake
smtplib/imaplib classes; nothing reaches Microsoft or a mail server."""

from __future__ import annotations

import base64
import imaplib
import json
import smtplib
import traceback

import pytest

from dbr.config import Settings, mail_folder
from dbr.mail import MailboxUnavailable, NotSent
from dbr.mail.check import check_mailbox
from dbr.mail.imap import ImapReader, mailbox_argument
from dbr.mail.oauth import (
    IMAP_HOST,
    SCOPES,
    SMTP_HOST,
    OAuthError,
    OAuthGrant,
    TokenProvider,
    client_id,
    xoauth2,
)
from dbr.mail.smtp import from_settings as smtp_from_settings
from dbr.mail.vault import (
    ALL_SECRETS,
    IMAP_SECRET,
    OAUTH_SECRET,
    SMTP_SECRET,
    MailboxSettings,
    MailVaultError,
    MemorySecretStore,
    OutlookMailbox,
    disconnect_outlook,
    disconnected_document,
    load_mail_settings,
    outlook_documents,
    parse_oauth,
    parse_side,
    read_stored,
    same_servers,
    save_mailbox,
    save_outlook,
    save_rotated_token,
    side_document,
)
from dbr.models import Household

from .conftest import EXAMPLE

APP_ID = "0f1e2d3c-4b5a-6978-8091-a2b3c4d5e6f7"
SIGN_IN = "owner@example.test"
ALIAS = "removals@example.test"
REFRESH = "fake-refresh-old"
ROTATED = "fake-refresh-new"
ACCESS = "fake-access-token"
SECRETS = (REFRESH, ROTATED, ACCESS)
VAULT_URI = "https://kv-test-dbr-mail-prod.vault.azure.net/"

MAILBOX = OutlookMailbox(
    client_id=APP_ID,
    sign_in=SIGN_IN,
    from_address=ALIAS,
    folder="Broker replies",
    authserv_id="mx.example.test",
    refresh_token=REFRESH,
)


class FakeApp:
    """Stands in for msal.PublicClientApplication: answers refresh-token exchanges from
    a list (a dict, or an exception to raise)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def acquire_token_by_refresh_token(self, refresh_token, scopes):
        self.calls.append((refresh_token, tuple(scopes)))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def ok(token=ACCESS, refresh=None, expires_in=3600):
    answer = {"access_token": token, "expires_in": expires_in, "token_type": "Bearer"}
    if refresh:
        answer["refresh_token"] = refresh
    return answer


def provider(app, grant=None, clock=lambda: 1000.0):
    built = []

    def factory(cid):
        built.append(cid)
        return app

    tokens = TokenProvider(grant or MAILBOX.grant, app_factory=factory, clock=clock)
    return tokens, built


def stored_outlook(**change) -> MemorySecretStore:
    store = MemorySecretStore()
    save_outlook(store, OutlookMailbox(**{**MAILBOX.__dict__, **change}))
    store.writes.clear()
    return store


# --- sign-in values -------------------------------------------------------------------


def test_xoauth2_is_user_then_bearer_token_and_refuses_separators():
    assert xoauth2(SIGN_IN, ACCESS) == f"user={SIGN_IN}\x01auth=Bearer {ACCESS}\x01\x01"
    for user, token in ((f"{SIGN_IN}\x01x", ACCESS), (SIGN_IN, "a\r\nb")):
        with pytest.raises(ValueError, match="one line"):
            xoauth2(user, token)


def test_client_id_is_a_guid_and_the_error_names_no_value():
    assert client_id(APP_ID.upper()) == APP_ID
    for bad in ("", "not-a-guid", APP_ID + "0", f" {APP_ID}x"):
        with pytest.raises(ValueError) as exc:
            client_id(bad)
        assert bad not in str(exc.value) or not bad


def test_tests_never_build_a_real_msal_application():
    tokens = TokenProvider(MAILBOX.grant)  # the default factory: refused by conftest
    with pytest.raises(OAuthError) as exc:
        tokens.access_token()
    assert exc.value.kind == "AssertionError"


# --- the token provider ---------------------------------------------------------------


def test_refresh_asks_for_both_outlook_scopes_and_caches_the_access_token():
    app = FakeApp(ok())
    now = [1000.0]
    tokens, built = provider(app, clock=lambda: now[0])
    assert tokens.access_token() == ACCESS
    assert tokens.access_token() == ACCESS  # cached
    assert app.calls == [(REFRESH, SCOPES)]
    assert set(SCOPES) == {
        "https://outlook.office.com/SMTP.Send",
        "https://outlook.office.com/IMAP.AccessAsUser.All",
    }
    assert built == [APP_ID]
    now[0] += 3600 - 299  # inside the margin before expiry: refreshed again
    app.answers.append(ok(token="at-2"))
    assert tokens.access_token() == "at-2"
    assert len(app.calls) == 2


def test_a_refused_refresh_names_a_known_code_or_refused_never_the_text():
    text = f"AADSTS70000: token {REFRESH} was revoked"
    for answer, kind in (
        ({"error": "invalid_grant", "error_description": text}, "invalid_grant"),
        ({"error": "some_new_code", "error_description": text}, "refused"),
        ({}, "refused"),
    ):
        tokens, _ = provider(FakeApp(answer))
        with pytest.raises(OAuthError) as exc:
            tokens.refresh()
        assert exc.value.kind == kind
        assert text not in str(exc.value) and REFRESH not in str(exc.value)


def test_an_exception_while_refreshing_keeps_only_its_class():
    tokens, _ = provider(FakeApp(ConnectionError(f"proxy said {REFRESH}")))
    with pytest.raises(OAuthError) as exc:
        tokens.refresh()
    assert exc.value.kind == "ConnectionError"
    assert exc.value.__context__ is None and exc.value.__cause__ is None
    shown = "".join(traceback.format_exception(exc.value))
    assert REFRESH not in shown


def test_a_rotated_refresh_token_is_used_and_written_back_to_the_vault():
    store = stored_outlook()
    grant = OAuthGrant(APP_ID, SIGN_IN, REFRESH, secret_store=store)
    app = FakeApp(ok(refresh=ROTATED), ok(refresh=ROTATED))
    tokens, _ = provider(app, grant)
    tokens.refresh()
    assert tokens.grant.refresh_token == ROTATED
    assert store.writes == [OAUTH_SECRET]
    saved = json.loads(store.get(OAUTH_SECRET))
    assert saved["refresh_token"] == ROTATED and saved["sign_in"] == SIGN_IN
    tokens.refresh()  # the same token again: nothing new to write
    assert app.calls[1][0] == ROTATED and store.writes == [OAUTH_SECRET]


def test_the_write_back_never_replaces_a_newer_sign_in(capsys):
    store = stored_outlook(refresh_token="rt-from-a-newer-sign-in")
    grant = OAuthGrant(APP_ID, SIGN_IN, REFRESH, secret_store=store)
    tokens, _ = provider(FakeApp(ok(refresh=ROTATED)), grant)
    assert tokens.refresh() == ACCESS
    assert store.writes == []
    assert json.loads(store.get(OAUTH_SECRET))["refresh_token"] == "rt-from-a-newer-sign-in"
    other = stored_outlook(sign_in="other@example.test")
    assert not save_rotated_token(other, grant, REFRESH, ROTATED)
    assert not save_rotated_token(MemorySecretStore(), grant, REFRESH, ROTATED)
    assert capsys.readouterr().err == ""


def test_a_failed_write_back_is_reported_by_class_and_the_run_goes_on(capsys):
    class Refuses(MemorySecretStore):
        def set(self, name, value):
            raise MailVaultError(f"refused {value}", "HttpResponseError")

    store = Refuses({OAUTH_SECRET: stored_outlook().get(OAUTH_SECRET)})
    grant = OAuthGrant(APP_ID, SIGN_IN, REFRESH, secret_store=store)
    tokens, _ = provider(FakeApp(ok(refresh=ROTATED)), grant)
    assert tokens.access_token() == ACCESS
    err = capsys.readouterr().err
    assert "(HttpResponseError)" in err
    assert all(s not in err for s in SECRETS)


def test_the_provider_and_grant_never_show_a_token():
    tokens, _ = provider(FakeApp(ok(refresh=ROTATED)))
    tokens.refresh()
    shown = repr(tokens) + repr(tokens.grant) + repr(MAILBOX) + str(MAILBOX)
    assert all(s not in shown for s in SECRETS)


# --- the mail vault -------------------------------------------------------------------


def test_an_outlook_mailbox_is_three_documents_written_sign_in_first():
    store = MemorySecretStore()
    save_outlook(store, MAILBOX)
    assert tuple(store.writes) == ALL_SECRETS == (OAUTH_SECRET, IMAP_SECRET, SMTP_SECRET)
    oauth = json.loads(store.get(OAUTH_SECRET))
    assert {k: v for k, v in oauth.items() if k != "saved_at"} == {
        "client_id": APP_ID,
        "sign_in": SIGN_IN,
        "refresh_token": REFRESH,
        "authority": "consumers",
    }
    assert oauth["saved_at"].endswith("Z")
    assert json.loads(store.get(SMTP_SECRET)) == {
        "auth": "oauth",
        "host": SMTP_HOST,
        "port": 587,
        "username": SIGN_IN,
        "from_address": ALIAS,
    }
    assert json.loads(store.get(IMAP_SECRET)) == {
        "auth": "oauth",
        "host": IMAP_HOST,
        "port": 993,
        "username": SIGN_IN,
        "folder": "Broker replies",
        "authserv_id": "mx.example.test",
    }
    for name in (SMTP_SECRET, IMAP_SECRET):
        assert "password" not in json.loads(store.get(name))
        assert REFRESH not in store.get(name)


def test_without_an_authserv_id_the_imap_document_has_none_and_still_reads():
    docs = dict(outlook_documents(OutlookMailbox(**{**MAILBOX.__dict__, "authserv_id": None})))
    assert "authserv_id" not in json.loads(docs[IMAP_SECRET])
    side = parse_side("imap", docs[IMAP_SECRET])
    assert side is not None and side.authserv_id is None and side.auth == "oauth"


def test_a_failed_outlook_write_names_what_was_saved():
    class FailsOnImap(MemorySecretStore):
        def set(self, name, value):
            if name == IMAP_SECRET:
                raise MailVaultError("mail vault write failed (X)", "X")
            super().set(name, value)

    with pytest.raises(MailVaultError) as exc:
        save_outlook(FailsOnImap(), MAILBOX)
    assert str(exc.value).startswith(f"{OAUTH_SECRET} saved, {IMAP_SECRET}, {SMTP_SECRET} not")
    assert REFRESH not in str(exc.value)


@pytest.mark.parametrize(
    "change",
    [
        {"authority": "common"},
        {"client_id": "not-a-guid"},
        {"refresh_token": ""},
        {"sign_in": "not an address"},
    ],
)
def test_a_bad_sign_in_document_is_named_by_class_only(change):
    doc = {**json.loads(dict(outlook_documents(MAILBOX))[OAUTH_SECRET]), **change}
    with pytest.raises(Exception) as exc:
        parse_oauth(json.dumps(doc))
    assert OAUTH_SECRET in str(exc.value) and REFRESH not in str(exc.value)


@pytest.mark.parametrize(
    ("side", "change"),
    [
        ("smtp", {"password": "an-old-password"}),  # an OAuth side never holds one
        ("smtp", {"from_address": "two@example.test, three@example.test"}),
        ("smtp", {"auth": "magic"}),
        ("imap", {"folder": "bad\r\nA1 DELETE INBOX"}),
        ("imap", {"folder": 7}),
    ],
)
def test_a_bad_outlook_side_document_is_not_valid(side, change):
    name = SMTP_SECRET if side == "smtp" else IMAP_SECRET
    doc = {**json.loads(dict(outlook_documents(MAILBOX))[name]), **change}
    with pytest.raises(Exception) as exc:
        parse_side(side, json.dumps(doc))
    assert type(exc.value).__name__ == "MailSettingsInvalid"
    assert "DELETE" not in str(exc.value) and "an-old-password" not in str(exc.value)


def test_jobs_load_the_sign_in_with_the_vault_for_the_write_back():
    store = stored_outlook()
    base = Settings.from_env({"DBR_MAIL_VAULT_URI": VAULT_URI})
    smtp, source, problem = load_mail_settings(base, "smtp", lambda: store)
    assert (source, problem) == ("vault", None)
    assert (smtp.smtp_host, smtp.smtp_port, smtp.smtp_username) == (SMTP_HOST, 587, SIGN_IN)
    assert smtp.smtp_password is None and smtp.smtp_from == ALIAS
    assert smtp.smtp_oauth.refresh_token == REFRESH and smtp.smtp_oauth.secret_store is store
    assert store.reads == [SMTP_SECRET, OAUTH_SECRET]
    store.reads.clear()
    imap, _, _ = load_mail_settings(base, "imap", lambda: store)
    assert (imap.imap_host, imap.imap_username, imap.imap_folder) == (
        IMAP_HOST,
        SIGN_IN,
        "Broker replies",
    )
    assert imap.imap_password is None and imap.imap_authserv_id == "mx.example.test"
    assert imap.imap_oauth.client_id == APP_ID
    # The inbox never asks for the SMTP document.
    assert store.reads == [IMAP_SECRET, OAUTH_SECRET]
    assert all(s not in repr(smtp) + repr(imap) for s in SECRETS)


@pytest.mark.parametrize(
    ("docs", "kind"),
    [
        ("no-oauth", "NotSet"),
        ("other-account", "SignInMismatch"),
        ("bad-oauth", "JSONDecodeError"),
    ],
)
def test_an_outlook_side_without_a_matching_sign_in_is_not_set_up(docs, kind):
    store = stored_outlook()
    if docs == "no-oauth":
        store = MemorySecretStore({n: store.get(n) for n in (SMTP_SECRET, IMAP_SECRET)})
    elif docs == "other-account":
        other = stored_outlook(sign_in="other@example.test")
        store.set(OAUTH_SECRET, other.get(OAUTH_SECRET))
    else:
        store.set(OAUTH_SECRET, '{"refresh_token": "' + REFRESH)
    base = Settings.from_env({"DBR_MAIL_VAULT_URI": VAULT_URI})
    for side in ("smtp", "imap"):
        loaded, _, problem = load_mail_settings(base, side, lambda: store)
        assert problem == f"{OAUTH_SECRET} is not valid ({kind}); treated as not set"
        assert getattr(loaded, f"{side}_host") is None and getattr(loaded, f"{side}_oauth") is None
    assert REFRESH not in str(problem)


def test_the_stored_outlook_mailbox_reads_back_and_keeps_no_password():
    stored = read_stored(stored_outlook())
    assert stored.outlook and stored.problems == ()
    assert stored.oauth is not None and stored.oauth.sign_in == SIGN_IN
    form = MailboxSettings(
        smtp_host=SMTP_HOST,
        smtp_port=587,
        imap_host=IMAP_HOST,
        imap_port=993,
        address=SIGN_IN,
        password=None,
        authserv_id="mx.example.test",
    )
    # A blank password can never be "kept" from an Outlook.com side: there is none.
    assert not same_servers(form, stored)


def test_a_password_mailbox_never_reads_the_sign_in_document():
    store = MemorySecretStore(
        {
            OAUTH_SECRET: dict(outlook_documents(MAILBOX))[OAUTH_SECRET],
            SMTP_SECRET: json.dumps(
                {"host": "smtp.example.test", "port": 587, "username": ALIAS, "password": "pw"}
            ),
        }
    )
    stored = read_stored(store)
    assert stored.oauth is None and not stored.outlook
    assert OAUTH_SECRET not in store.reads
    loaded, _, _ = load_mail_settings(
        Settings.from_env({"DBR_MAIL_VAULT_URI": VAULT_URI}), "smtp", lambda: store
    )
    assert loaded.smtp_oauth is None and loaded.smtp_password == "pw"


# --- disconnecting --------------------------------------------------------------------

PASSWORD_MAILBOX = MailboxSettings(
    smtp_host="smtp.example.test",
    smtp_port=587,
    imap_host="imap.example.test",
    imap_port=993,
    address=ALIAS,
    password="app-password-secret",
    authserv_id="mx.example.test",
)


def test_disconnect_leaves_no_refresh_token_and_the_sides_not_set_up():
    store = stored_outlook()
    disconnect_outlook(store)
    doc = json.loads(store.get(OAUTH_SECRET))
    assert doc["disconnected"] is True and "refresh_token" not in doc
    assert REFRESH not in store.get(OAUTH_SECRET)
    assert parse_oauth(store.get(OAUTH_SECRET)) is None
    # A disconnected marker wins over anything else left in the document.
    assert parse_oauth(json.dumps({**json.loads(store.get(OAUTH_SECRET)), "x": 1})) is None
    stored = read_stored(store)
    assert stored.disconnected and not stored.outlook and stored.oauth is None
    base = Settings.from_env({"DBR_MAIL_VAULT_URI": VAULT_URI})
    for side in ("smtp", "imap"):
        loaded, source, problem = load_mail_settings(base, side, lambda: store)
        assert source == "vault"
        assert problem == f"{OAUTH_SECRET} is not valid (Disconnected); treated as not set"
        assert getattr(loaded, f"{side}_host") is None and getattr(loaded, f"{side}_oauth") is None
    # A job still holding the old token cannot bring the sign-in back.
    grant = OAuthGrant(APP_ID, SIGN_IN, REFRESH)
    assert save_rotated_token(store, grant, REFRESH, ROTATED) is False
    assert ROTATED not in store.get(OAUTH_SECRET)


def test_saving_a_password_mailbox_disconnects_a_stored_sign_in_first():
    store = stored_outlook()
    store.writes.clear()
    store.reads.clear()
    save_mailbox(store, PASSWORD_MAILBOX)
    assert store.writes == [OAUTH_SECRET, IMAP_SECRET, SMTP_SECRET]
    assert store.reads == []  # the sign-in is seen from its metadata, never its value
    assert parse_oauth(store.get(OAUTH_SECRET)) is None
    assert REFRESH not in store.get(OAUTH_SECRET)
    stored = read_stored(store)
    assert not stored.disconnected and stored.smtp is not None and stored.smtp.auth == "password"


def test_saving_a_password_mailbox_without_a_sign_in_writes_only_the_two_sides():
    store = MemorySecretStore()
    save_mailbox(store, PASSWORD_MAILBOX)
    assert store.writes == [IMAP_SECRET, SMTP_SECRET] and store.reads == []


def test_the_disconnected_document_is_fixed_text():
    from datetime import UTC, datetime

    when = datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC)
    assert json.loads(disconnected_document(when)) == {
        "disconnected": True,
        "authority": "consumers",
        "saved_at": "2026-12-22T01:02:03Z",
    }


# --- the folder -----------------------------------------------------------------------


def test_folder_names_are_checked_and_quoted_for_select():
    assert mail_folder("", "f") == "INBOX" and mail_folder("  Brokers ", "f") == "Brokers"
    assert mailbox_argument("INBOX") == "INBOX"
    assert mailbox_argument("Brokers/2026") == "Brokers/2026"
    assert mailbox_argument("Broker replies") == '"Broker replies"'
    assert mailbox_argument("Data & brokers") == '"Data &- brokers"'
    assert mailbox_argument('say "hi" \\ there') == '"say \\"hi\\" \\\\ there"'
    for bad in ("x\r\nA1 DELETE INBOX", "tab\there", "nul\x00", "Brokers é", "x" * 201):
        with pytest.raises(ValueError) as exc:
            mailbox_argument(bad)
        assert "DELETE" not in str(exc.value)


def test_the_password_imap_path_reads_the_configured_folder(monkeypatch):
    env = {
        "DBR_IMAP_HOST": "imap.example.test",
        "DBR_IMAP_USERNAME": ALIAS,
        "DBR_IMAP_PASSWORD": "pw",
        "DBR_IMAP_FOLDER": "Broker replies",
    }
    reader = ImapReader.from_settings(Settings.from_env(env))
    assert reader is not None and reader.mailbox == "Broker replies"
    assert Settings.from_env({}).imap_folder == "INBOX"
    with pytest.raises(ValueError, match="DBR_IMAP_FOLDER"):
        Settings.from_env({"DBR_IMAP_FOLDER": "bad\nfolder"})


def test_a_password_mailbox_writes_its_folder_only_when_it_is_not_inbox():
    box = MailboxSettings(
        smtp_host="smtp.example.test",
        smtp_port=587,
        imap_host="imap.example.test",
        imap_port=993,
        address=ALIAS,
        password="pw",
        authserv_id="mx.example.test",
    )
    assert "folder" not in json.loads(side_document("imap", box))
    moved = MailboxSettings(**{**box.__dict__, "folder": "Brokers"})
    doc = side_document("imap", moved)
    assert json.loads(doc)["folder"] == "Brokers"
    assert parse_side("imap", doc).folder == "Brokers"


# --- SMTP and IMAP with XOAUTH2 -------------------------------------------------------


class FakeSMTP:
    instances: list[FakeSMTP] = []
    refuse = False
    refuse_rcpt = False

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port
        self.calls: list[str] = []
        self.auth_user: str | None = None
        self.sent = None
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")
        return False

    def ehlo(self, name=""):
        self.calls.append("ehlo")

    def has_extn(self, name):
        return name.lower() == "starttls"

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        raise AssertionError("an Outlook.com login never uses a password")

    def auth(self, mechanism, authobject, *, initial_response_ok=True):
        assert mechanism == "XOAUTH2" and initial_response_ok
        first = authobject()
        self.calls.append("auth")
        self.auth_user = first.split("\x01")[0]
        self.auth_token = first.split("\x01")[1]
        if FakeSMTP.refuse:
            # The server's error challenge is answered with an empty line, then 535.
            assert authobject(b'{"status":"401"}') == ""
            raise smtplib.SMTPAuthenticationError(535, b"5.7.3 Authentication unsuccessful")
        return 235, b"OK"

    def send_message(self, msg):
        self.calls.append("send")
        if FakeSMTP.refuse_rcpt:
            raise smtplib.SMTPRecipientsRefused(
                {str(msg["To"]): (550, b"5.1.1 mailbox unavailable")}
            )
        self.sent = msg


class FakeIMAP:
    instances: list[FakeIMAP] = []

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.host = host
        self.calls: list[tuple] = []
        FakeIMAP.instances.append(self)

    def login(self, user, password):
        raise AssertionError("an Outlook.com login never uses a password")

    def authenticate(self, mechanism, authobject):
        initial = authobject(b"")
        self.calls.append(("authenticate", mechanism, initial.decode().split("\x01")[0]))
        assert authobject(b'{"status":"401"}') == b""  # a second round answers empty
        return "OK", [b"done"]

    def select(self, mailbox="INBOX", readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"0"]

    def response(self, code):
        return code, [b"9"]

    def uid(self, command, *args):
        self.calls.append(("uid", command))
        return "OK", [b""]

    def logout(self):
        self.calls.append(("logout",))
        return "BYE", []


@pytest.fixture
def servers(monkeypatch):
    FakeSMTP.instances, FakeIMAP.instances = [], []
    FakeSMTP.refuse = False
    FakeSMTP.refuse_rcpt = False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)


@pytest.fixture
def microsoft(monkeypatch):
    """The module-level msal factory, replaced (the jobs' path builds its own provider)."""
    app = FakeApp(ok(), ok(), ok())
    monkeypatch.setattr("dbr.mail.oauth.public_app", lambda cid: app)
    return app


def _loaded(side):
    store = stored_outlook()
    base = Settings.from_env({"DBR_MAIL_VAULT_URI": VAULT_URI})
    return load_mail_settings(base, side, lambda: store)[0]


async def test_outlook_mail_goes_out_as_the_alias_with_the_sign_in_as_xoauth2_user(
    servers, microsoft
):
    household = Household.model_validate(_household_dict())
    transport = smtp_from_settings(_loaded("smtp"), household)
    assert transport is not None and (transport.host, transport.port) == (SMTP_HOST, 587)
    await transport.send(to="privacy@broker.test", subject="s", body="b", reply_to=ALIAS)
    smtp = FakeSMTP.instances[0]
    assert smtp.calls == ["ehlo", "starttls", "ehlo", "auth", "send", "quit"]
    assert smtp.auth_user == f"user={SIGN_IN}"  # the main account, never the alias
    assert smtp.auth_token == f"auth=Bearer {ACCESS}"
    assert smtp.sent["From"] == ALIAS and smtp.sent["Reply-To"] == ALIAS
    assert "Sender" not in smtp.sent  # so the envelope sender is the From address
    assert microsoft.calls == [(REFRESH, SCOPES)]


async def test_a_refused_xoauth2_login_is_mailbox_unavailable_with_the_class_only(
    servers, microsoft
):
    FakeSMTP.refuse = True
    transport = smtp_from_settings(_loaded("smtp"), Household.model_validate(_household_dict()))
    with pytest.raises(MailboxUnavailable) as exc:
        await transport.send(to="privacy@broker.test", subject="s", body="b", reply_to=None)
    assert str(exc.value) == "smtp mailbox unavailable (SMTPAuthenticationError)"
    assert "send" not in FakeSMTP.instances[0].calls


async def test_an_outlook_send_refused_at_rcpt_is_not_sent(servers, microsoft):
    FakeSMTP.refuse_rcpt = True
    transport = smtp_from_settings(_loaded("smtp"), Household.model_validate(_household_dict()))
    with pytest.raises(NotSent) as exc:
        await transport.send(to="privacy@broker.test", subject="s", body="b", reply_to=None)
    assert not isinstance(exc.value, MailboxUnavailable)  # the login went through
    assert str(exc.value) == "smtp server refused the message (SMTPRecipientsRefused)"
    smtp = FakeSMTP.instances[0]
    assert smtp.calls == ["ehlo", "starttls", "ehlo", "auth", "send", "quit"]
    assert smtp.auth_user == f"user={SIGN_IN}"


async def test_a_refused_token_sends_nothing(servers, monkeypatch):
    app = FakeApp({"error": "invalid_grant", "error_description": f"bad {REFRESH}"})
    monkeypatch.setattr("dbr.mail.oauth.public_app", lambda cid: app)
    transport = smtp_from_settings(_loaded("smtp"), Household.model_validate(_household_dict()))
    # The refresh fails before any server is asked: nothing sent, not uncertain.
    with pytest.raises(MailboxUnavailable) as exc:
        await transport.send(to="privacy@broker.test", subject="s", body="b", reply_to=None)
    assert "invalid_grant" in str(exc.value) and REFRESH not in str(exc.value)
    assert FakeSMTP.instances == [] or "send" not in FakeSMTP.instances[0].calls


async def test_outlook_inbox_reads_only_its_folder_read_only_with_xoauth2(servers, microsoft):
    reader = ImapReader.from_settings(_loaded("imap"))
    assert reader is not None and reader.mailbox == "Broker replies"
    batch = await reader.fetch_new(0)
    assert batch.mails == [] and batch.uidvalidity == 9
    imap = FakeIMAP.instances[0]
    assert imap.host == IMAP_HOST
    assert imap.calls[0] == ("authenticate", "XOAUTH2", f"user={SIGN_IN}")
    assert imap.calls[1] == ("select", '"Broker replies"', True)
    assert imap.calls[-1] == ("logout",)


# --- the connection check -------------------------------------------------------------


async def test_the_outlook_check_refreshes_then_logs_in_to_both_and_sends_nothing(servers):
    app = FakeApp(ok(refresh=ROTATED))
    tokens, _ = provider(app)
    result = await check_mailbox(MAILBOX, tokens)
    assert result.ok and result.token is None
    assert app.calls == [(REFRESH, SCOPES)]
    assert FakeSMTP.instances[0].calls == ["ehlo", "starttls", "ehlo", "auth", "quit"]
    assert FakeSMTP.instances[0].auth_user == f"user={SIGN_IN}"
    imap = FakeIMAP.instances[0]
    assert [c[0] for c in imap.calls] == ["authenticate", "select", "logout"]
    assert imap.calls[1] == ("select", '"Broker replies"', True)
    assert tokens.grant.refresh_token == ROTATED  # the web UI saves the newest


async def test_a_failed_token_refresh_is_the_only_failure_and_no_server_is_contacted(servers):
    tokens, _ = provider(FakeApp({"error": "invalid_client", "error_description": "x"}))
    result = await check_mailbox(MAILBOX, tokens)
    assert not result.ok and result.token == "invalid_client"
    assert (result.smtp, result.imap) == (None, None)
    assert FakeSMTP.instances == [] and FakeIMAP.instances == []


async def test_the_outlook_check_needs_a_token_provider():
    with pytest.raises(ValueError, match="token provider"):
        await check_mailbox(MAILBOX)


def _household_dict() -> dict:
    import yaml

    data = yaml.safe_load(EXAMPLE.read_text())
    data["contact_email"] = ALIAS
    return data


def test_xoauth2_initial_response_is_base64_on_the_wire_by_smtplib():
    # smtplib base64-encodes what the auth object returns; the format is the one the
    # owner's working test sent by hand.
    wire = base64.b64encode(xoauth2(SIGN_IN, ACCESS).encode()).decode()
    assert base64.b64decode(wire).decode().startswith(f"user={SIGN_IN}\x01auth=Bearer ")


# --- the inbox job --------------------------------------------------------------------


def test_cli_inbox_reads_the_outlook_folder_and_writes_back_a_rotated_token(
    tmp_path, capsys, monkeypatch, servers
):
    from dbr.cli import main

    from .conftest import FIXTURES

    for name in (
        "DBR_IMAP_HOST",
        "DBR_IMAP_USERNAME",
        "DBR_IMAP_PASSWORD",
        "DBR_IMAP_AUTHSERV_ID",
        "DBR_IMAP_FOLDER",
        "DBR_SMTP_HOST",
        "DBR_SMTP_USERNAME",
        "DBR_SMTP_PASSWORD",
        "AZURE_OPENAI_ENDPOINT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DBR_MAIL_VAULT_URI", VAULT_URI)
    store = stored_outlook()
    monkeypatch.setattr("dbr.cli.store_for", lambda settings, client_id=None: store)
    app = FakeApp(ok(refresh=ROTATED))
    monkeypatch.setattr("dbr.mail.oauth.public_app", lambda cid: app)
    args = ["inbox", "--household", str(EXAMPLE), "--catalog"]
    args += [str(FIXTURES / "search_catalog.yaml"), "--data-dir", str(tmp_path)]
    assert main(args) == 0
    captured = capsys.readouterr()
    imap = FakeIMAP.instances[0]
    assert imap.calls[0] == ("authenticate", "XOAUTH2", f"user={SIGN_IN}")
    assert imap.calls[1] == ("select", '"Broker replies"', True)
    assert "sender checks: on" in captured.out
    # The inbox read only the IMAP side and the sign-in, and wrote back only the sign-in.
    assert SMTP_SECRET not in store.reads
    assert store.writes == [OAUTH_SECRET]
    assert json.loads(store.get(OAUTH_SECRET))["refresh_token"] == ROTATED
    assert all(s not in captured.out + captured.err for s in SECRETS)
