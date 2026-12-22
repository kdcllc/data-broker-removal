"""Connecting an Outlook.com mailbox on the Mailbox page: Microsoft's device code
sign-in with no JavaScript. Offline: a fake msal application, an in-memory secret store
and a fake connection check; nothing reaches Microsoft, a mail server or a vault."""

from __future__ import annotations

import json
import logging
import re
import shutil
import stat
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from dbr.config import Settings  # noqa: E402
from dbr.mail.check import CheckBusy, CheckResult  # noqa: E402
from dbr.mail.oauth import SCOPES, TokenProvider  # noqa: E402
from dbr.mail.vault import (  # noqa: E402
    IMAP_SECRET,
    OAUTH_SECRET,
    SMTP_SECRET,
    MemorySecretStore,
    OutlookMailbox,
)
from dbr.profiles import load_household  # noqa: E402
from dbr.web.app import create_app  # noqa: E402
from dbr.web.outlook import PENDING_DIR, verification_url  # noqa: E402
from dbr.web.settings import AuthMode, WebSettings  # noqa: E402

from .conftest import EXAMPLE, FIXTURES  # noqa: E402

OWNER = "owner-object-id"
ENTRA = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({OWNER}), secret="s" * 40)
APP_ID = "0f1e2d3c-4b5a-6978-8091-a2b3c4d5e6f7"
SIGN_IN = "owner@example.test"
ALIAS = "removals@example.test"
NEW_ALIAS = "brokers@example.test"
DEVICE_CODE = "device-code-0123456789-secret"
USER_CODE = "ABCD-EFGH"
REFRESH = "rt-from-sign-in-secret"
ROTATED = "rt-rotated-secret"
ACCESS = "at-from-sign-in-secret"
SECRETS = (DEVICE_CODE, REFRESH, ROTATED, ACCESS)
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    shutil.copy(EXAMPLE, d / "household.yaml")
    return d


def flow(**change):
    return {
        "device_code": DEVICE_CODE,
        "user_code": USER_CODE,
        "verification_uri": "https://www.microsoft.com/link",
        "expires_in": 900,
        "interval": 5,
        "message": f"To sign in, use a web browser to open the page and enter {USER_CODE}",
        **change,
    }


def signed_in(who=SIGN_IN, refresh=REFRESH):
    answer = {
        "access_token": ACCESS,
        "expires_in": 3600,
        "id_token_claims": {"preferred_username": who, "name": "Example Owner"},
    }
    if refresh:
        answer["refresh_token"] = refresh
    return answer


class FakeMicrosoft:
    """Stands in for msal.PublicClientApplication across a whole sign-in."""

    def __init__(self, start=None, polls=(), refreshes=()):
        self.start = start if start is not None else flow()
        self.polls = list(polls)
        self.refreshes = list(refreshes) or [
            {"access_token": "at-2", "expires_in": 3600, "refresh_token": ROTATED}
        ]
        self.built: list[str] = []
        self.started: list[tuple] = []
        self.polled: list[dict] = []

    def __call__(self, client_id):
        self.built.append(client_id)
        return self

    def initiate_device_flow(self, scopes):
        self.started.append(tuple(scopes))
        if isinstance(self.start, Exception):
            raise self.start
        return dict(self.start)

    def acquire_token_by_device_flow(self, flow, exit_condition):
        assert exit_condition(flow) is True  # one round, no waiting loop
        self.polled.append(dict(flow))
        answer = self.polls.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def acquire_token_by_refresh_token(self, refresh_token, scopes):
        return self.refreshes.pop(0)


class FakeCheck:
    """Stands in for check_mailbox; refreshes the token as the real check does."""

    def __init__(self, result=None, busy=False):
        self.result = result or CheckResult(smtp=None, imap=None)
        self.busy = busy
        self.calls: list[tuple] = []

    async def __call__(self, mailbox, tokens=None):
        self.calls.append((mailbox, tokens))
        if self.busy:
            raise CheckBusy()
        if isinstance(mailbox, OutlookMailbox):
            assert isinstance(tokens, TokenProvider)
            tokens.refresh()
        return self.result


def _client(data_dir, store, microsoft, check=None, clock=None, busy=lambda: False):
    settings = Settings(
        data_dir=data_dir,
        household_file=data_dir / "household.yaml",
        sending_enabled=False,
        azure_openai_endpoint=None,
        azure_openai_deployment=None,
    )
    app = create_app(
        settings,
        ENTRA,
        catalog=FIXTURES / "search_catalog.yaml",
        flows=FIXTURES / "search_flows.yaml",
        secret_store=store,
        mail_check=check or FakeCheck(),
        clock=clock or (lambda: NOW),
        outlook_app=microsoft,
        check_busy=busy,
    )
    c = TestClient(app, base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    return c


def _hidden(html: str) -> dict[str, str]:
    return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', html))


def _connect_form(c, **change) -> dict[str, str]:
    form = {
        **_hidden(c.get("/settings/mailbox").text),
        "client_id": APP_ID,
        "sign_in": SIGN_IN,
        "from_address": ALIAS,
        "folder": "Broker replies",
        "authserv_id": "",
        "use_as_reply": "1",
    }
    for k, v in change.items():
        if v is None:
            form.pop(k, None)
        else:
            form[k] = v
    return form


def _csrf(c) -> dict[str, str]:
    return {"csrf_token": _hidden(c.get("/settings/mailbox").text)["csrf_token"]}


def _pending(data_dir):
    return data_dir / PENDING_DIR / "example-family.json"


def _connect(c, **change):
    return c.post("/settings/mailbox/outlook/connect", data=_connect_form(c, **change))


# --- starting the sign-in -------------------------------------------------------------


def test_connect_starts_a_device_flow_and_shows_the_code_never_the_device_code(data_dir):
    store, ms = MemorySecretStore(), FakeMicrosoft()
    c = _client(data_dir, store, ms)
    r = _connect(c)
    assert r.status_code == 200 and r.history and r.history[0].status_code == 303
    assert ms.built == [APP_ID] and ms.started == [SCOPES]
    page = r.text
    assert f"<code>{USER_CODE}</code>" in page
    assert 'href="https://www.microsoft.com/link"' in page
    assert 'action="/settings/mailbox/outlook/finish"' in page
    assert "<script" not in page
    assert DEVICE_CODE not in page and "To sign in, use a web browser" not in page
    assert DEVICE_CODE not in json.dumps(dict(r.cookies)) + str(r.headers)
    path = _pending(data_dir)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    kept = json.loads(path.read_text())
    assert kept["flow"]["device_code"] == DEVICE_CODE and "message" not in kept["flow"]
    assert kept["mailbox"]["sign_in"] == SIGN_IN and "refresh_token" not in kept["mailbox"]
    assert store.writes == []  # nothing is saved until the sign-in finishes


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example.test/link",
        "http://www.microsoft.com/link",
        "https://microsoft.com.evil.test/link",
        "https://user@www.microsoft.com/link",
        "https://www.microsoft.com:8443/link",
        "https://www.microsoft.com/link?next=https://evil.test",
        "javascript:alert(1)",
    ],
)
def test_a_sign_in_address_off_microsofts_hosts_is_refused(data_dir, uri):
    c = _client(data_dir, MemorySecretStore(), FakeMicrosoft(start=flow(verification_uri=uri)))
    r = _connect(c)
    assert r.status_code == 502 and "own sign-in address" in r.text
    assert uri not in r.text and not _pending(data_dir).exists()


def test_verification_hosts_allowed():
    for ok in (
        "https://www.microsoft.com/link",
        "https://microsoft.com/devicelogin",
        "https://login.microsoftonline.com/common/oauth2/deviceauth",
        "https://login.live.com/oauth20_remoteconnect.srf",
    ):
        assert verification_url(ok) == ok
    assert verification_url("https://WWW.Microsoft.com/link") == "https://www.microsoft.com/link"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"client_id": "not-a-guid"}, "client_id: the Application (client) ID"),
        ({"sign_in": "nope"}, "sign_in: one plain email address"),
        ({"from_address": ""}, "from_address: required"),
        ({"folder": "bad\tfolder"}, "folder: must be plain ASCII"),
        ({"folder": "x" * 201}, "folder: must be at most 200"),
        ({"authserv_id": "not a host"}, "authserv_id: must be a host name"),
    ],
)
def test_bad_input_starts_nothing(data_dir, change, message):
    ms = FakeMicrosoft()
    c = _client(data_dir, MemorySecretStore(), ms)
    r = _connect(c, **change)
    assert r.status_code == 400 and message in r.text
    assert ms.started == [] and not _pending(data_dir).exists()


def test_microsoft_refusing_to_start_shows_only_the_class(data_dir):
    ms = FakeMicrosoft(start=ConnectionError(f"proxy said {DEVICE_CODE}"))
    r = _connect(_client(data_dir, MemorySecretStore(), ms))
    assert r.status_code == 502 and "(ConnectionError)" in r.text and DEVICE_CODE not in r.text
    ms = FakeMicrosoft(start={"error": "invalid_client", "error_description": "AADSTS7000"})
    r = _connect(_client(data_dir, MemorySecretStore(), ms))
    assert r.status_code == 502 and "AADSTS7000" not in r.text
    assert not _pending(data_dir).exists()


def test_every_outlook_post_needs_csrf(data_dir):
    ms = FakeMicrosoft(polls=[signed_in()])
    store = MemorySecretStore()
    c = _client(data_dir, store, ms)
    form = _connect_form(c)
    del form["csrf_token"]
    assert c.post("/settings/mailbox/outlook/connect", data=form).status_code == 403
    assert ms.started == []
    _connect(c)
    for step in ("finish", "cancel", "disconnect"):
        wrong = {"csrf_token": "x" * 40}
        assert c.post(f"/settings/mailbox/outlook/{step}", data=wrong).status_code == 403
    assert ms.polled == [] and _pending(data_dir).exists() and store.writes == []


def test_without_a_vault_nothing_is_started(data_dir):
    ms = FakeMicrosoft()
    c = _client(data_dir, None, ms)
    page = c.get("/settings/mailbox").text
    assert "outlook/connect" not in page  # no form to post without a vault
    csrf = _hidden(c.get("/settings/household").text)["csrf_token"]
    form = {**_connect_form(c), "csrf_token": csrf}
    r = c.post("/settings/mailbox/outlook/connect", data=form)
    assert r.status_code == 409 and ms.started == [] and not _pending(data_dir).exists()


def test_a_stale_household_file_with_the_reply_box_ticked_starts_nothing(data_dir):
    ms = FakeMicrosoft()
    c = _client(data_dir, MemorySecretStore(), ms)
    form = _connect_form(c)
    path = data_dir / "household.yaml"
    path.write_text(path.read_text() + "\n# edited elsewhere\n")
    r = c.post("/settings/mailbox/outlook/connect", data=form)
    assert r.status_code == 409 and ms.started == []


# --- finishing it ---------------------------------------------------------------------


def test_finish_before_the_sign_in_says_not_yet_and_keeps_the_flow(data_dir):
    pending = {"error": "authorization_pending", "error_description": f"wait {DEVICE_CODE}"}
    ms = FakeMicrosoft(polls=[pending])
    store = MemorySecretStore()
    c = _client(data_dir, store, ms)
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 200 and "Not yet" in r.text and f"<code>{USER_CODE}</code>" in r.text
    assert ms.polled[0]["device_code"] == DEVICE_CODE
    assert _pending(data_dir).exists() and store.writes == []
    assert DEVICE_CODE not in r.text


def test_finish_after_the_sign_in_checks_then_saves_the_newest_token(data_dir):
    ms = FakeMicrosoft(polls=[signed_in(who=SIGN_IN.upper())])
    store, check = MemorySecretStore(), FakeCheck()
    c = _client(data_dir, store, ms, check)
    _connect(c, authserv_id="MX.Example.TEST", from_address=NEW_ALIAS)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/mailbox?saved=1"
    mailbox, tokens = check.calls[0]
    assert isinstance(mailbox, OutlookMailbox) and mailbox.sign_in == SIGN_IN
    assert mailbox.from_address == NEW_ALIAS and mailbox.folder == "Broker replies"
    assert store.writes == [OAUTH_SECRET, IMAP_SECRET, SMTP_SECRET]
    oauth = json.loads(store.get(OAUTH_SECRET))
    assert oauth["refresh_token"] == ROTATED and oauth["client_id"] == APP_ID
    imap = json.loads(store.get(IMAP_SECRET))
    assert imap["folder"] == "Broker replies" and imap["authserv_id"] == "mx.example.test"
    assert json.loads(store.get(SMTP_SECRET))["from_address"] == NEW_ALIAS
    assert not _pending(data_dir).exists()
    # The reply address is the alias, and the page shows the connection, never a token.
    assert load_household(data_dir / "household.yaml").contact_email == NEW_ALIAS
    page = c.get("/settings/mailbox?saved=1").text
    assert "Saved to the mail Key Vault" in page
    assert re.search(rf'name="client_id" value="{APP_ID}"', page)
    assert re.search(rf'name="from_address" type="email" value="{NEW_ALIAS}"', page)
    assert all(s not in page for s in SECRETS)


def test_another_account_signed_in_saves_nothing_and_ends_the_sign_in(data_dir):
    ms = FakeMicrosoft(polls=[signed_in(who="someone-else@example.test")])
    store, check = MemorySecretStore(), FakeCheck()
    c = _client(data_dir, store, ms, check)
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 400 and "another account" in r.text
    assert "someone-else" not in r.text
    assert store.writes == [] and check.calls == [] and not _pending(data_dir).exists()


def test_no_refresh_token_saves_nothing(data_dir):
    ms = FakeMicrosoft(polls=[signed_in(refresh=None)])
    store = MemorySecretStore()
    c = _client(data_dir, store, ms)
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 400 and "offline_access" in r.text and store.writes == []


def test_a_declined_sign_in_names_the_code_only_and_ends_it(data_dir):
    answer = {"error": "authorization_declined", "error_description": f"AADSTS {DEVICE_CODE}"}
    ms = FakeMicrosoft(polls=[answer])
    store = MemorySecretStore()
    c = _client(data_dir, store, ms)
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 400 and "(authorization_declined)" in r.text
    assert "AADSTS" not in r.text and not _pending(data_dir).exists() and store.writes == []


def test_a_failed_check_saves_nothing_and_shows_only_classes(data_dir):
    ms = FakeMicrosoft(polls=[signed_in()])
    store = MemorySecretStore()
    check = FakeCheck(CheckResult(smtp="SMTPAuthenticationError", imap=None))
    c = _client(data_dir, store, ms, check)
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 400 and "<code>SMTPAuthenticationError</code>" in r.text
    assert "not the alias" in r.text  # our hint, not the server's words
    assert store.writes == []
    token_fail = FakeCheck(CheckResult(smtp=None, imap=None, token="invalid_grant"))
    c = _client(data_dir, store, FakeMicrosoft(polls=[signed_in()]), token_fail)
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 400 and "Microsoft sign-in: <code>invalid_grant</code>" in r.text
    assert store.writes == []


def test_a_busy_check_saves_nothing(data_dir):
    store = MemorySecretStore()
    c = _client(data_dir, store, FakeMicrosoft(polls=[signed_in()]), FakeCheck(busy=True))
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 429 and store.writes == []


def test_a_check_already_running_is_refused_before_the_code_is_redeemed(data_dir):
    # Once Microsoft has redeemed the device code, its refresh token exists only in this
    # request: a busy check must be found before the poll, and the sign-in kept.
    ms = FakeMicrosoft(polls=[signed_in()])
    store, check, busy = MemorySecretStore(), FakeCheck(), [True]
    c = _client(data_dir, store, ms, check, busy=lambda: busy[0])
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 429 and "press Finish sign-in again" in r.text
    assert ms.polled == [] and check.calls == [] and store.writes == []
    assert _pending(data_dir).exists() and f"<code>{USER_CODE}</code>" in r.text
    busy[0] = False
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c), follow_redirects=False)
    assert r.status_code == 303 and store.writes == [OAUTH_SECRET, IMAP_SECRET, SMTP_SECRET]


def test_the_real_busy_signal_is_the_connection_checks_own():
    from dbr.mail import check as mail_check_module

    assert create_app.__kwdefaults__["check_busy"] is mail_check_module.running


def test_an_expired_sign_in_is_cleared(data_dir):
    now = [NOW]
    ms = FakeMicrosoft(polls=[signed_in()])
    store = MemorySecretStore()
    c = _client(data_dir, store, ms, clock=lambda: now[0])
    _connect(c)
    csrf = _csrf(c)
    now[0] = NOW + timedelta(minutes=16)  # past the 15 minutes a sign-in is kept
    r = c.post("/settings/mailbox/outlook/finish", data=csrf)
    assert r.status_code == 409 and "The sign-in expired" in r.text
    assert ms.polled == [] and not _pending(data_dir).exists() and store.writes == []
    r = c.post("/settings/mailbox/outlook/finish", data=csrf)
    assert r.status_code == 409 and "No sign-in is waiting" in r.text
    # The page itself also drops an expired sign-in and says so.
    now[0] = NOW
    _connect(c)
    now[0] = NOW + timedelta(minutes=16)
    page = c.get("/settings/mailbox").text
    assert "expired before it was finished" in page and not _pending(data_dir).exists()


def test_the_page_never_deletes_an_expired_sign_in_without_the_lock(data_dir):
    now = [NOW]
    c = _client(data_dir, MemorySecretStore(), FakeMicrosoft(), clock=lambda: now[0])
    _connect(c)
    lock = _pending(data_dir).with_name("example-family.json.lock")
    lock.write_text("a sign-in step")  # another request holds the lock
    now[0] = NOW + timedelta(minutes=16)
    page = c.get("/settings/mailbox").text
    assert "expired before it was finished" in page and "outlook/finish" not in page
    assert _pending(data_dir).exists()  # left for the step that holds the lock
    lock.unlink()
    c.get("/settings/mailbox")
    assert not _pending(data_dir).exists()


def test_the_page_keeps_a_sign_in_started_while_it_found_an_expired_one(data_dir, monkeypatch):
    # The page reads without the lock; before it deletes, it reads again under the lock,
    # so a sign-in written in between is kept.
    import dbr.web.app as web_app

    now = [NOW]
    c = _client(data_dir, MemorySecretStore(), FakeMicrosoft(), clock=lambda: now[0])
    _connect(c)
    now[0] = NOW + timedelta(minutes=16)
    real = web_app.read_pending
    fresh = []

    def racing(data_dir_, key, at, *, delete=True):
        result = real(data_dir_, key, at, delete=delete)
        if not delete and not fresh:
            fresh.append(True)
            now[0] = NOW  # a new sign-in lands before the page takes the lock
        return result

    monkeypatch.setattr(web_app, "read_pending", racing)
    c.get("/settings/mailbox")
    assert _pending(data_dir).exists()


def test_cancel_deletes_the_pending_sign_in(data_dir):
    c = _client(data_dir, MemorySecretStore(), FakeMicrosoft())
    _connect(c)
    assert _pending(data_dir).exists()
    r = c.post("/settings/mailbox/outlook/cancel", data=_csrf(c))
    assert r.status_code == 200 and not _pending(data_dir).exists()
    assert "outlook/finish" not in r.text and USER_CODE not in r.text


def test_a_finish_already_running_is_refused(data_dir):
    ms = FakeMicrosoft(polls=[signed_in()])
    store = MemorySecretStore()
    c = _client(data_dir, store, ms)
    _connect(c)
    lock = _pending(data_dir).with_name("example-family.json.lock")
    lock.write_text("someone else")
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c))
    assert r.status_code == 429 and ms.polled == [] and store.writes == []


def test_the_reply_address_is_kept_when_the_household_changed_during_sign_in(data_dir):
    c = _client(data_dir, MemorySecretStore(), FakeMicrosoft(polls=[signed_in()]))
    _connect(c, from_address="brokers@example.test")
    path = data_dir / "household.yaml"
    before = load_household(path).contact_email
    assert before != "brokers@example.test"
    path.write_text(path.read_text() + "\n# edited elsewhere\n")
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c), follow_redirects=False)
    assert r.headers["location"] == "/settings/mailbox?saved=1&reply=kept"
    assert load_household(path).contact_email == before
    assert "left as it was" in c.get(r.headers["location"]).text


# --- disconnecting --------------------------------------------------------------------


def _connected(data_dir, **kw):
    store = MemorySecretStore()
    c = _client(data_dir, store, FakeMicrosoft(polls=[signed_in()]), **kw)
    _connect(c)
    r = c.post("/settings/mailbox/outlook/finish", data=_csrf(c), follow_redirects=False)
    assert r.status_code == 303
    store.writes.clear()
    return c, store


def test_disconnect_removes_the_refresh_token_and_leaves_no_mailbox(data_dir):
    c, store = _connected(data_dir)
    page = c.get("/settings/mailbox").text
    assert "outlook/disconnect" in page
    assert re.search(r"\baccount\.microsoft\.com\b", page)
    r = c.post("/settings/mailbox/outlook/disconnect", data=_csrf(c), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/mailbox?disconnected=1"
    assert store.writes == [OAUTH_SECRET]
    doc = json.loads(store.get(OAUTH_SECRET))
    assert doc["disconnected"] is True and "refresh_token" not in doc
    assert all(s not in store.get(OAUTH_SECRET) for s in SECRETS)
    page = c.get(r.headers["location"]).text
    assert "Outlook.com is disconnected" in page
    assert "account.microsoft.com, Privacy, Apps and services" in page
    assert "disconnected <span" in page  # the sign-in row
    assert "outlook/disconnect" not in page  # nothing left to disconnect
    # The form no longer shows the Outlook.com mailbox as set up.
    assert f'value="{APP_ID}"' not in page
    # Disconnecting again is harmless.
    r = c.post("/settings/mailbox/outlook/disconnect", data=_csrf(c))
    assert r.status_code == 200


def test_disconnect_also_drops_a_sign_in_in_progress(data_dir):
    c, store = _connected(data_dir)
    _connect(c)
    assert _pending(data_dir).exists()
    c.post("/settings/mailbox/outlook/disconnect", data=_csrf(c))
    assert not _pending(data_dir).exists()


def test_disconnect_waits_for_a_finish_in_progress(data_dir):
    c, store = _connected(data_dir)
    _connect(c)
    lock = _pending(data_dir).with_name("example-family.json.lock")
    lock.write_text("a finish is running")
    r = c.post("/settings/mailbox/outlook/disconnect", data=_csrf(c))
    assert r.status_code == 429 and store.writes == []


def test_disconnect_without_a_vault_changes_nothing(data_dir):
    c = _client(data_dir, None, FakeMicrosoft())
    csrf = _hidden(c.get("/settings/household").text)["csrf_token"]
    r = c.post("/settings/mailbox/outlook/disconnect", data={"csrf_token": csrf})
    assert r.status_code == 409


def test_a_refused_disconnect_says_so(data_dir):
    class Refuses(MemorySecretStore):
        def set(self, name, value):
            from dbr.mail.vault import MailVaultError

            raise MailVaultError("mail vault write failed (HttpResponseError)", "x")

    c = _client(data_dir, Refuses(), FakeMicrosoft())
    r = c.post("/settings/mailbox/outlook/disconnect", data=_csrf(c))
    assert r.status_code == 502 and "refused the change" in r.text


def test_saving_a_password_mailbox_disconnects_outlook(data_dir):
    c, store = _connected(data_dir)
    form = {
        **_hidden(c.get("/settings/mailbox").text),
        "provider": "gmail",
        "address": "family.removals@example.test",
        "password": "abcd efgh ijkl mnop",
        "folder": "INBOX",
    }
    r = c.post("/settings/mailbox", data=form, follow_redirects=False)
    assert r.status_code == 303
    assert store.writes == [OAUTH_SECRET, IMAP_SECRET, SMTP_SECRET]
    assert json.loads(store.get(OAUTH_SECRET))["disconnected"] is True
    assert all(s not in store.get(OAUTH_SECRET) for s in SECRETS)
    page = c.get("/settings/mailbox").text
    assert "outlook/disconnect" not in page and "Outlook.com is disconnected" not in page


def test_no_token_or_device_code_in_any_response_or_log(data_dir, caplog):
    caplog.set_level(logging.DEBUG)
    ms = FakeMicrosoft(
        polls=[{"error": "authorization_pending"}, signed_in(who="x@example.test"), signed_in()]
    )
    store = MemorySecretStore()
    c = _client(data_dir, store, ms)
    bodies = [_connect(c).text]
    bodies.append(c.post("/settings/mailbox/outlook/finish", data=_csrf(c)).text)
    bodies.append(c.post("/settings/mailbox/outlook/finish", data=_csrf(c)).text)
    bodies.append(_connect(c).text)
    bodies.append(c.post("/settings/mailbox/outlook/finish", data=_csrf(c)).text)
    bodies.append(c.get("/settings/mailbox").text)
    assert store.writes  # the last one saved
    for text in [*bodies, caplog.text]:
        assert all(s not in text for s in SECRETS)
