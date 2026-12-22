"""The web UI's settings pages: household settings and the broker mailbox. Offline: an
in-memory secret store and a fake connection check; no mail server or vault is reached."""

from __future__ import annotations

import json
import logging
import re
import shutil

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from dbr.config import Settings  # noqa: E402
from dbr.mail.check import BUSY, CheckBusy, CheckResult  # noqa: E402
from dbr.mail.vault import (  # noqa: E402
    IMAP_SECRET,
    MAIL_SECRETS,
    OAUTH_SECRET,
    SMTP_SECRET,
    MemorySecretStore,
    secret_name,
)
from dbr.profiles import load_household  # noqa: E402
from dbr.web.app import create_app  # noqa: E402
from dbr.web.settings import AuthMode, WebSettings  # noqa: E402

from .conftest import EXAMPLE, FIXTURES  # noqa: E402

OWNER = "owner-object-id"
SECRET = "s" * 40
PASSWORD = "zz-unique-app-password-1234"
ENTRA = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({OWNER}), secret=SECRET)
LOCAL = WebSettings(auth=AuthMode.LOCAL, secret=SECRET)
GMAIL_ADDRESS = "removals@example.test"


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    shutil.copy(EXAMPLE, d / "household.yaml")
    return d


class FakeCheck:
    """Stands in for dbr.mail.check.check_mailbox: records what it was asked to check."""

    def __init__(self, smtp: str | None = None, imap: str | None = None, busy=False) -> None:
        self.result = CheckResult(smtp=smtp, imap=imap)
        self.busy = busy
        self.calls: list = []

    async def __call__(self, mailbox):
        self.calls.append(mailbox)
        if self.busy:
            raise CheckBusy()
        return self.result


def _settings(data_dir) -> Settings:
    return Settings(
        data_dir=data_dir,
        household_file=data_dir / "household.yaml",
        sending_enabled=False,
        azure_openai_endpoint=None,
        azure_openai_deployment=None,
    )


def _client(data_dir, store=None, check=None, web=ENTRA):
    app = create_app(
        _settings(data_dir),
        web,
        catalog=FIXTURES / "search_catalog.yaml",
        flows=FIXTURES / "search_flows.yaml",
        secret_store=store,
        mail_check=check or FakeCheck(),
    )
    if web is LOCAL:
        return TestClient(app, base_url="http://127.0.0.1:8000")
    c = TestClient(app, base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    return c


def _fields(html: str) -> dict[str, str]:
    return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', html))


def _errors(html: str) -> str:
    found = re.search(r'<div class="errors".*?</div>', html, re.S)
    return found.group(0) if found else ""


# --- household settings ---------------------------------------------------------------


def test_household_page_is_in_the_nav_and_shows_the_id_read_only(data_dir):
    c = _client(data_dir)
    assert 'href="/settings/household"' in c.get("/").text
    page = c.get("/settings/household").text
    assert re.search(r'name="household_id" value="example-family" disabled', page)
    assert 'name="residence_state" value="NC"' in page


def test_household_settings_save_state_and_reply_address(data_dir):
    c = _client(data_dir)
    path = data_dir / "household.yaml"
    original = path.read_text()
    form = {
        **_fields(c.get("/settings/household").text),
        "residence_state": "ca",
        "contact_email": "new-alias@example.test",
        "id": "sneaky",
    }
    r = c.post("/settings/household", data=form, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/household?saved=1"
    household = load_household(path)
    assert household.residence_state == "CA" and household.contact_email == "new-alias@example.test"
    assert household.id == "example-family"
    assert [m.id for m in household.members] == ["parent-1", "parent-2", "child-1"]
    backups = list((data_dir / "backups").glob("household-*.yaml"))
    assert len(backups) == 1 and backups[0].read_text() == original
    assert "Saved." in c.get("/settings/household?saved=1").text


def test_an_empty_reply_address_clears_it(data_dir):
    c = _client(data_dir)
    form = {**_fields(c.get("/settings/household").text), "residence_state": "NC"}
    form["contact_email"] = ""
    assert c.post("/settings/household", data=form, follow_redirects=False).status_code == 303
    assert load_household(data_dir / "household.yaml").contact_email is None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"residence_state": "ZZ"}, "residence_state:"),
        ({"residence_state": "North Carolina"}, "residence_state:"),
        ({"residence_state": ""}, "residence_state:"),
        ({"contact_email": "two@example.test, three@example.test"}, "contact_email:"),
        ({"contact_email": "a@example.test\r\nBcc: x@example.test"}, "contact_email:"),
        ({"contact_email": "Name <a@example.test>"}, "contact_email:"),
        ({"contact_email": "no-at-sign"}, "contact_email:"),
    ],
)
def test_household_settings_refuse_bad_input_and_write_nothing(data_dir, change, message):
    c = _client(data_dir)
    path = data_dir / "household.yaml"
    before = path.read_text()
    form = {
        **_fields(c.get("/settings/household").text),
        "residence_state": "NC",
        "contact_email": "a@example.test",
        **change,
    }
    r = c.post("/settings/household", data=form)
    assert r.status_code == 400 and message in _errors(r.text)
    assert path.read_text() == before and not (data_dir / "backups").exists()
    for value in change.values():
        if value:
            assert value not in _errors(r.text)  # never echoed in the message


def test_household_settings_need_csrf_and_a_fresh_version(data_dir):
    c = _client(data_dir)
    path = data_dir / "household.yaml"
    before = path.read_text()
    good = {**_fields(c.get("/settings/household").text), "residence_state": "VA"}
    no_token = {k: v for k, v in good.items() if k != "csrf_token"}
    assert c.post("/settings/household", data=no_token).status_code == 403
    assert c.post("/settings/household", data={**good, "csrf_token": "x"}).status_code == 403
    assert path.read_text() == before
    path.write_text(before + "\n# edited elsewhere\n")
    r = c.post("/settings/household", data=good)
    assert r.status_code == 409 and "changed since" in r.text


def test_family_page_points_to_the_settings_page(data_dir):
    page = _client(data_dir).get("/family").text
    assert re.search(r"changed\s+in the file itself", page) and 'href="/settings/household"' in page
    assert "state of residence and reply mailbox are changed in the file" not in page


# --- mailbox settings -----------------------------------------------------------------


def _mailbox_form(c, **change) -> dict[str, str]:
    form = {
        **_fields(c.get("/settings/mailbox").text),
        "provider": "gmail",
        "address": GMAIL_ADDRESS,
        "password": PASSWORD,
        "use_as_reply": "1",
    }
    form.update(change)
    return {k: v for k, v in form.items() if v is not None}


EXPECTED_GMAIL = {
    SMTP_SECRET: {
        "host": "smtp.gmail.com",
        "port": 587,
        "username": GMAIL_ADDRESS,
        "password": PASSWORD,
    },
    IMAP_SECRET: {
        "host": "imap.gmail.com",
        "port": 993,
        "username": GMAIL_ADDRESS,
        "password": PASSWORD,
        "authserv_id": "mx.google.com",
    },
}


def _stored(docs=None) -> MemorySecretStore:
    return MemorySecretStore({k: json.dumps(v) for k, v in (docs or EXPECTED_GMAIL).items()})


def _doc(store, name):
    return json.loads(store.get(name))


def test_mailbox_page_shows_status_per_side_never_a_password(data_dir):
    store = MemorySecretStore({SMTP_SECRET: json.dumps(EXPECTED_GMAIL[SMTP_SECRET])})
    c = _client(data_dir, store)
    page = c.get("/settings/mailbox").text
    assert PASSWORD not in page
    assert re.search(r"\bsmtp\.gmail\.com\b", page)  # the Gmail preset's label
    rows = dict(re.findall(r"<code>(dbr-[a-z-]+)</code></td>\s*<td>(.*?)</td>", page))
    assert set(rows) == {*MAIL_SECRETS, OAUTH_SECRET}
    assert rows[SMTP_SECRET] == "set" and "not set" in rows[IMAP_SECRET]
    assert 'type="password" value="" autocomplete="new-password"' in page


def test_the_form_is_filled_in_from_the_stored_settings(data_dir):
    other = {
        SMTP_SECRET: {
            "host": "smtp.example.test",
            "port": 465,
            "username": "alias@mail.example.test",
            "password": PASSWORD,
        },
        IMAP_SECRET: {
            "host": "imap.example.test",
            "port": 993,
            "username": "alias@mail.example.test",
            "password": PASSWORD,
            "authserv_id": "mx.example.test",
        },
    }
    page = _client(data_dir, _stored(other)).get("/settings/mailbox").text
    assert PASSWORD not in page
    assert re.search(r'value="other" checked', page) and not re.search(
        r'value="gmail" checked', page
    )
    for name, value in (
        ("address", "alias@mail.example.test"),
        ("smtp_host", "smtp.example.test"),
        ("smtp_port", "465"),
        ("imap_host", "imap.example.test"),
        ("imap_port", "993"),
        ("authserv_id", "mx.example.test"),
    ):
        assert re.search(rf'name="{name}"[^>]*value="{re.escape(value)}"', page), name
    gmail = _client(data_dir, _stored()).get("/settings/mailbox").text
    assert re.search(r'value="gmail" checked', gmail)
    assert re.search(rf'name="address"[^>]*value="{GMAIL_ADDRESS}"', gmail)


def test_a_bad_stored_document_is_named_by_class_and_not_shown(data_dir):
    store = MemorySecretStore({SMTP_SECRET: f'{{"password": "{PASSWORD}"', IMAP_SECRET: "[]"})
    page = _client(data_dir, store).get("/settings/mailbox").text
    assert f"{SMTP_SECRET} is not valid (JSONDecodeError)" in page
    assert f"{IMAP_SECRET} is not valid (TypeError)" in page
    assert PASSWORD not in page


def test_gmail_preset_checks_then_writes_one_document_per_side(data_dir):
    store, check = MemorySecretStore(), FakeCheck()
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/mailbox?saved=1"
    assert len(check.calls) == 1
    checked = check.calls[0]
    assert (checked.smtp_host, checked.smtp_port) == ("smtp.gmail.com", 587)
    assert (checked.imap_host, checked.imap_port) == ("imap.gmail.com", 993)
    assert checked.address == GMAIL_ADDRESS and checked.password == PASSWORD
    # One write per side, IMAP first: each side is saved whole or not at all.
    assert store.writes == [IMAP_SECRET, SMTP_SECRET]
    assert {n: _doc(store, n) for n in EXPECTED_GMAIL} == EXPECTED_GMAIL
    assert load_household(data_dir / "household.yaml").contact_email == GMAIL_ADDRESS
    saved = c.get("/settings/mailbox?saved=1").text
    assert "Saved to the mail Key Vault" in saved and PASSWORD not in saved


def test_gmail_app_password_spaces_are_removed(data_dir):
    store = MemorySecretStore()
    c = _client(data_dir, store)
    c.post("/settings/mailbox", data=_mailbox_form(c, password="abcd efgh ijkl mnop"))
    assert _doc(store, SMTP_SECRET)["password"] == "abcdefghijklmnop"
    assert _doc(store, IMAP_SECRET)["password"] == "abcdefghijklmnop"


def test_reply_address_is_left_alone_when_unticked(data_dir):
    path = data_dir / "household.yaml"
    before = path.read_text()
    store = MemorySecretStore()
    c = _client(data_dir, store)
    form = _mailbox_form(c, use_as_reply=None)
    assert c.post("/settings/mailbox", data=form, follow_redirects=False).status_code == 303
    assert path.read_text() == before and store.writes


def test_other_provider_uses_the_typed_servers(data_dir):
    store, check = MemorySecretStore(), FakeCheck()
    c = _client(data_dir, store, check)
    form = _mailbox_form(
        c,
        provider="other",
        address="alias@mail.example.test",
        smtp_host="SMTP.Example.TEST",
        smtp_port="465",
        imap_host="imap.example.test",
        imap_port="",
        authserv_id="mx.example.test",
        use_as_reply=None,
    )
    assert c.post("/settings/mailbox", data=form, follow_redirects=False).status_code == 303
    assert check.calls[0].smtp_host == "smtp.example.test"
    assert _doc(store, SMTP_SECRET)["port"] == 465 and _doc(store, IMAP_SECRET)["port"] == 993
    assert _doc(store, IMAP_SECRET)["authserv_id"] == "mx.example.test"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"smtp_host": ""}, "smtp_host: required"),
        ({"smtp_host": "smtp.example.test:587"}, "smtp_host:"),
        ({"smtp_host": "bad host"}, "smtp_host:"),
        ({"imap_host": "imap.example.test/x"}, "imap_host:"),
        ({"smtp_port": "abc"}, "smtp_port:"),
        ({"imap_port": "70000"}, "imap_port:"),
        ({"imap_port": "+993"}, "imap_port:"),
        ({"authserv_id": ""}, "authserv_id: required"),
        ({"authserv_id": "mx.example.test; dmarc=pass"}, "authserv_id:"),
        ({"address": "two@example.test, x@example.test"}, "address:"),
        ({"address": ""}, "address: required"),
        ({"password": "line\nbreak"}, "password:"),
        ({"provider": "yahoo"}, "provider:"),
    ],
)
def test_other_provider_validation_saves_nothing_and_checks_nothing(data_dir, change, message):
    store, check = MemorySecretStore(), FakeCheck()
    c = _client(data_dir, store, check)
    form = _mailbox_form(
        c,
        provider="other",
        smtp_host="smtp.example.test",
        smtp_port="587",
        imap_host="imap.example.test",
        imap_port="993",
        authserv_id="mx.example.test",
    )
    form.update(change)
    r = c.post("/settings/mailbox", data=form)
    assert r.status_code == 400 and message in _errors(r.text)
    assert store.writes == [] and check.calls == []
    assert PASSWORD not in r.text
    for value in change.values():
        if value and value not in ("yahoo",):
            assert value not in _errors(r.text)


def test_a_failed_check_saves_nothing_and_shows_only_the_class_name(data_dir):
    path = data_dir / "household.yaml"
    before = path.read_text()
    store = MemorySecretStore()
    check = FakeCheck(smtp="SMTPAuthenticationError", imap=None)
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c))
    assert r.status_code == 400
    errors = _errors(r.text)
    assert "SMTP: <code>SMTPAuthenticationError</code>" in errors and "app password" in errors
    assert "IMAP:" not in errors and "Nothing was saved" in errors
    assert store.writes == [] and path.read_text() == before
    assert PASSWORD not in r.text


def test_blank_password_keeps_the_stored_one_and_checks_with_it(data_dir):
    store = _stored()
    check = FakeCheck()
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c, password=""), follow_redirects=False)
    assert r.status_code == 303
    assert check.calls[0].password == PASSWORD  # the stored one, for the check only
    assert check.calls[0].imap_login_password == PASSWORD
    # Both documents are written again, whole, with the stored password.
    assert store.writes == [IMAP_SECRET, SMTP_SECRET]
    assert {n: _doc(store, n) for n in EXPECTED_GMAIL} == EXPECTED_GMAIL


def test_blank_password_keeps_two_different_stored_passwords(data_dir):
    docs = {**EXPECTED_GMAIL, IMAP_SECRET: {**EXPECTED_GMAIL[IMAP_SECRET], "password": "imap-pw"}}
    store, check = _stored(docs), FakeCheck()
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c, password=""), follow_redirects=False)
    assert r.status_code == 303
    assert check.calls[0].password == PASSWORD and check.calls[0].imap_login_password == "imap-pw"
    assert _doc(store, SMTP_SECRET)["password"] == PASSWORD
    assert _doc(store, IMAP_SECRET)["password"] == "imap-pw"


OTHER_STORED = {
    SMTP_SECRET: {
        "host": "smtp.example.test",
        "port": 587,
        "username": "alias@mail.example.test",
        "password": PASSWORD,
    },
    IMAP_SECRET: {
        "host": "imap.example.test",
        "port": 993,
        "username": "alias@mail.example.test",
        "password": PASSWORD,
        "authserv_id": "mx.example.test",
    },
}
OTHER_FORM = {
    "provider": "other",
    "address": "alias@mail.example.test",
    "smtp_host": "smtp.example.test",
    "smtp_port": "587",
    "imap_host": "imap.example.test",
    "imap_port": "993",
    "authserv_id": "mx.example.test",
    "password": "",
    "use_as_reply": None,
}


@pytest.mark.parametrize(
    "change",
    [
        {"smtp_host": "smtp.attacker.test"},
        {"smtp_port": "465"},
        {"imap_host": "imap.attacker.test"},
        {"imap_port": "994"},
        {"address": "someone@mail.example.test"},
        {"authserv_id": "mx.attacker.test"},
        {"provider": "gmail"},
    ],
)
def test_blank_password_with_a_changed_server_checks_and_saves_nothing(data_dir, change):
    store, check = _stored(OTHER_STORED), FakeCheck()
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c, **{**OTHER_FORM, **change}))
    assert r.status_code == 400
    assert "password: required when the server or address changes" in _errors(r.text)
    assert check.calls == [] and store.writes == []
    assert PASSWORD not in r.text


def test_blank_password_with_the_same_other_servers_is_kept(data_dir):
    store, check = _stored(OTHER_STORED), FakeCheck()
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c, **OTHER_FORM), follow_redirects=False)
    assert r.status_code == 303 and check.calls[0].password == PASSWORD
    assert {n: _doc(store, n) for n in OTHER_STORED} == OTHER_STORED


def test_blank_password_with_only_one_side_stored_is_refused(data_dir):
    store = _stored({SMTP_SECRET: EXPECTED_GMAIL[SMTP_SECRET]})
    check = FakeCheck()
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c, password=""))
    assert r.status_code == 400 and "password: required" in _errors(r.text)
    assert check.calls == [] and store.writes == []


def test_a_busy_check_is_refused_and_saves_nothing(data_dir):
    store, check = MemorySecretStore(), FakeCheck(busy=True)
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c))
    assert r.status_code == 429 and BUSY in _errors(r.text)
    assert store.writes == [] and PASSWORD not in r.text


def test_blank_password_with_nothing_stored_is_refused(data_dir):
    store, check = MemorySecretStore(), FakeCheck()
    c = _client(data_dir, store, check)
    r = c.post("/settings/mailbox", data=_mailbox_form(c, password="   "))
    assert r.status_code == 400 and "password: required" in r.text
    assert store.writes == [] and check.calls == []


def test_the_password_is_never_in_any_response_body(data_dir, caplog):
    caplog.set_level(logging.DEBUG)
    store = _stored()
    bodies = []
    for check in (FakeCheck(), FakeCheck(smtp="IMAP4.error", imap="TimeoutError")):
        c = _client(data_dir, store, check)
        bodies.append(c.get("/settings/mailbox").text)
        bodies.append(c.post("/settings/mailbox", data=_mailbox_form(c)).text)
        bodies.append(c.post("/settings/mailbox", data=_mailbox_form(c, address="bad")).text)
        bodies.append(c.post("/settings/mailbox", data=_mailbox_form(c, password="")).text)
    for body in bodies:
        assert PASSWORD not in body
    assert PASSWORD not in caplog.text


def test_mailbox_post_needs_csrf(data_dir):
    store, check = MemorySecretStore(), FakeCheck()
    c = _client(data_dir, store, check)
    form = _mailbox_form(c)
    del form["csrf_token"]
    assert c.post("/settings/mailbox", data=form).status_code == 403
    assert store.writes == [] and check.calls == []


def test_a_stale_household_file_with_the_reply_box_ticked_saves_nothing(data_dir):
    store, check = MemorySecretStore(), FakeCheck()
    c = _client(data_dir, store, check)
    form = _mailbox_form(c)
    path = data_dir / "household.yaml"
    path.write_text(path.read_text() + "\n# edited elsewhere\n")
    r = c.post("/settings/mailbox", data=form)
    assert r.status_code == 409 and store.writes == [] and check.calls == []


def test_a_vault_that_refuses_the_write_is_reported_by_class(data_dir):
    class Refusing(MemorySecretStore):
        def set(self, name, value):
            if name == SMTP_SECRET:
                raise PermissionError(f"denied for {value}")
            super().set(name, value)

    store = Refusing()
    c = _client(data_dir, store)
    r = c.post("/settings/mailbox", data=_mailbox_form(c))
    assert r.status_code == 502 and "PermissionError" in r.text
    assert f"{IMAP_SECRET} saved, {SMTP_SECRET} not saved" in r.text and "Save again" in r.text
    assert "denied for" not in r.text and PASSWORD not in r.text
    assert store.writes == [IMAP_SECRET]


def test_a_deleted_secret_shows_the_fixed_hint(data_dir):
    from dbr.mail.vault import DELETED_HINT, MailVaultError

    class Deleted(MemorySecretStore):
        def set(self, name, value):
            raise MailVaultError(
                f"mail vault write failed ({DELETED_HINT})", "ResourceExistsError", DELETED_HINT
            )

    c = _client(data_dir, Deleted())
    r = c.post("/settings/mailbox", data=_mailbox_form(c))
    assert r.status_code == 502 and DELETED_HINT in _errors(r.text)
    assert "Save again" not in r.text


def test_without_a_vault_the_page_explains_and_writes_nothing(data_dir):
    check = FakeCheck()
    for web in (LOCAL, ENTRA):
        c = _client(data_dir, None, check, web=web)
        page = c.get("/settings/mailbox").text
        assert "Saving needs the mail Key Vault" in page and "DBR_SMTP_PASSWORD" in page
        assert 'name="password"' not in page
        r = c.post(
            "/settings/mailbox",
            data={
                **_fields(c.get("/settings/household").text),
                "address": GMAIL_ADDRESS,
                "password": PASSWORD,
                "provider": "gmail",
            },
        )
        assert r.status_code == 409 and PASSWORD not in r.text
    assert check.calls == []
    files = [p.name for p in data_dir.rglob("*") if p.is_file()]
    assert files == ["household.yaml"]
    assert PASSWORD not in (data_dir / "household.yaml").read_text()


def test_secret_names_are_the_two_documented_ones():
    assert MAIL_SECRETS == ("dbr-mail-imap", "dbr-mail-smtp")
    assert secret_name("smtp") == SMTP_SECRET == "dbr-mail-smtp"


def test_the_app_opens_the_vault_named_in_the_settings(data_dir, monkeypatch):
    import dataclasses

    monkeypatch.setenv("AZURE_CLIENT_ID", "web-client-id-test")
    seen = []

    def fake(settings, client_id=None):
        seen.append((settings.mail_vault_uri, client_id))
        return MemorySecretStore()

    monkeypatch.setattr("dbr.web.app.store_for", fake)
    uri = "https://kv-test-dbr-mail-prod.vault.azure.net/"
    settings = dataclasses.replace(_settings(data_dir), mail_vault_uri=uri)
    app = create_app(
        settings,
        ENTRA,
        catalog=FIXTURES / "search_catalog.yaml",
        flows=FIXTURES / "search_flows.yaml",
    )
    c = TestClient(app, base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    page = c.get("/settings/mailbox").text
    assert seen == [(uri, "web-client-id-test")]
    assert 'name="password"' in page and "Saving needs the mail Key Vault" not in page
