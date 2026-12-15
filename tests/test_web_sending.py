"""The web UI's Sending page (the household's key of the send gate, after the letter
previews), the Brokers settings (brokers turned off) and the Letters settings (the
owner's own words). Offline: the pages build previews from files and send nothing."""

from __future__ import annotations

import hashlib
import re
import shutil
from datetime import UTC, datetime

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from dbr.config import Settings  # noqa: E402
from dbr.evidence import EvidenceLog  # noqa: E402
from dbr.household_settings import (  # noqa: E402
    load_settings,
    settings_path,
    update_settings,
)
from dbr.web.app import create_app  # noqa: E402
from dbr.web.settings import AuthMode, WebSettings  # noqa: E402

from .conftest import EXAMPLE, FIXTURES, household_switch_on  # noqa: E402

HID = "example-family"
OWNER = "owner-object-id"
SECRET = "s" * 40
ENTRA = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({OWNER}), secret=SECRET)
LOCAL = WebSettings(auth=AuthMode.LOCAL, secret=SECRET)
NOW = datetime(2026, 12, 15, 18, 30, tzinfo=UTC)
CATALOG = FIXTURES / "catalog.yaml"  # spokeo: email · whitepages: web form · radaris: none
FORM = {"content-type": "application/x-www-form-urlencoded"}


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    shutil.copy(EXAMPLE, d / "household.yaml")
    return d


def _client(data_dir, *, web=ENTRA, azure=False, catalog=CATALOG):
    settings = Settings(
        data_dir=data_dir,
        household_file=data_dir / "household.yaml",
        sending_enabled=azure,
        azure_openai_endpoint=None,
        azure_openai_deployment=None,
    )
    app = create_app(
        settings,
        web,
        catalog=catalog,
        flows=FIXTURES / "search_flows.yaml",
        clock=lambda: NOW,
    )
    if web is LOCAL:
        return TestClient(app, base_url="http://127.0.0.1:8000")
    c = TestClient(app, base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    return c


def _fields(html: str, action: str | None = None) -> dict[str, str]:
    if action is not None:
        found = re.search(
            rf'<form method="post" action="{re.escape(action)}">.*?</form>', html, re.S
        )
        assert found, action
        html = found.group(0)
    return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', html))


def _errors(html: str) -> str:
    found = re.search(r'<div class="errors".*?</div>', html, re.S)
    return found.group(0) if found else ""


def _letters(html: str) -> list[str]:
    return re.findall(r'<article class="letter">.*?</article>', html, re.S)


def _turn_on(c, **extra):
    fields = _fields(c.get("/sending").text, "/sending/on")
    return c.post("/sending/on", data={**fields, "read_previews": "yes", **extra})


# --- the Sending page --------------------------------------------------------------------


def test_sending_is_in_the_nav_and_shows_both_keys(data_dir):
    c = _client(data_dir)
    assert '<a href="/sending"' in c.get("/").text
    page = c.get("/sending").text
    assert "Sending: off (Azure switch off; your switch off)" in page
    assert "<dt>Azure switch</dt><dd>off</dd>" in page
    assert "<dt>Your switch</dt><dd>off</dd>" in page
    # With the Azure switch off the page says turning yours on has no effect yet, and where
    # the Azure switch lives.
    assert "has no effect yet" in page and "resources/container-apps/main.tf" in page


def test_the_preview_shows_each_letter_that_would_go_and_what_is_skipped(data_dir):
    page = _client(data_dir).get("/sending").text
    letters = _letters(page)
    # Two people with consent x one broker with a removal email.
    assert len(letters) == 2
    assert "Avery Example at Spokeo" in letters[0] and "Jordan Example at Spokeo" in letters[1]
    assert "To privacy@spokeo.example.test" in letters[0]
    assert "Personal information deletion request (Spokeo) [ref " in letters[0]
    assert "- Page: [example listing: the page a cycle finds at Spokeo]" in letters[0]
    assert (
        "- Name: Avery Example" in letters[0]
        and "Places: Riverton, VA, Springfield, NC" in (letters[0])
    )
    assert "example listing" in page and "No listing page is saved" in page
    assert "Riley Example: no consent recorded" in page
    assert "Whitepages: only a web form in the catalog" in page
    assert "Radaris: no removal email in the catalog yet" in page


def test_with_no_broker_email_the_page_says_none_would_go_and_shows_the_wording(data_dir):
    page = _client(data_dir, catalog=FIXTURES / "search_catalog.yaml").get("/sending").text
    assert "No letter would go yet" in page
    letters = _letters(page)
    assert len(letters) == 2 and "Example Broker" in letters[0]
    assert "To " not in letters[0].split("<p><strong>")[0]  # no address for the example


def test_the_preview_counts_listings_the_latest_cycle_marked(data_dir):
    log = EvidenceLog(data_dir, HID)
    for cycle, decision in (("c1", "file"), ("c2", "file"), ("c2", "file"), ("c2", "skip")):
        log.write(
            "match",
            cycle_id=cycle,
            person_id="parent-1",
            broker_id="spokeo",
            listing_key="k",
            decision=decision,
        )
    page = _client(data_dir).get("/sending").text
    assert "the latest cycle marked 2 listing(s) here for removal" in _letters(page)[0]
    assert "from the latest cycle, c2" in page


def test_turning_on_needs_the_checkbox_and_records_when_and_who(data_dir):
    c = _client(data_dir)
    fields = _fields(c.get("/sending").text, "/sending/on")
    r = c.post("/sending/on", data=fields)
    assert r.status_code == 400 and "read_previews: tick" in _errors(r.text)
    assert not load_settings(data_dir, HID).sending_requested
    r = c.post("/sending/on", data={**fields, "read_previews": "yes"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/sending?changed=on"
    stored = load_settings(data_dir, HID)
    assert stored.sending_requested and stored.sending_requested_at == NOW
    expected = hashlib.sha256(OWNER.encode()).hexdigest()[:12]
    assert stored.sending_requested_by == expected
    assert OWNER not in settings_path(data_dir, HID).read_text()
    page = c.get("/sending?changed=on").text
    assert "Your switch is on. Nothing is sent until the Azure switch is on too." in page
    assert "Sending: off (Azure switch off)" in page
    assert "<dt>Your switch</dt><dd>on, since 2026-12-15 18:30 UTC</dd>" in page
    assert 'action="/sending/off"' in page and 'action="/sending/on"' not in page


def test_local_mode_records_the_owner(data_dir):
    c = _client(data_dir, web=LOCAL)
    assert _turn_on(c).status_code == 200  # followed to the page
    assert load_settings(data_dir, HID).sending_requested_by == "owner"


def test_with_both_keys_on_the_badge_says_sending_on(data_dir):
    c = _client(data_dir, azure=True)
    assert "sending ON" not in c.get("/").text
    _turn_on(c)
    page = c.get("/sending").text
    assert "Sending: on" in page and "has no effect yet" not in page
    assert "sending ON" in c.get("/").text


def test_turning_on_refuses_previews_that_changed_since_they_were_read(data_dir):
    c = _client(data_dir)
    fields = _fields(c.get("/sending").text, "/sending/on")
    # The wording changes in another tab: the letters read are not the letters now.
    update_settings(data_dir, HID, lambda s: s.model_copy(update={"letter_intro": "Hi there."}))
    r = c.post("/sending/on", data={**fields, "read_previews": "yes"})
    assert r.status_code == 409 and "The letters changed" in _errors(r.text)
    assert not load_settings(data_dir, HID).sending_requested


def test_turning_on_refuses_while_a_choice_in_the_file_is_not_valid(data_dir):
    path = settings_path(data_dir, HID)
    path.parent.mkdir(parents=True)
    path.write_text("disabled_brokers: 12\n")
    c = _client(data_dir)
    page = c.get("/sending").text
    assert "disabled_brokers: not valid, read as the default" in page
    r = _turn_on(c)
    assert r.status_code == 409 and "not valid" in _errors(r.text)
    assert "12" not in _errors(r.text)


def test_turning_off_is_always_allowed_and_reads_nothing_but_the_token(data_dir):
    c = _client(data_dir, azure=True)
    household_switch_on(data_dir)
    token = _fields(c.get("/sending").text, "/sending/off")["csrf_token"]
    r = c.post("/sending/off", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/sending?changed=off"
    stored = load_settings(data_dir, HID)
    assert not stored.sending_requested and stored.sending_requested_at is None
    assert "Your switch is off. Nothing is sent." in c.get("/sending?changed=off").text


def test_the_switch_posts_need_the_csrf_token(data_dir):
    c = _client(data_dir)
    c.get("/sending")
    r = c.post("/sending/on", data={"read_previews": "yes", "version": "x"})
    assert r.status_code == 403
    household_switch_on(data_dir)
    assert c.post("/sending/off", data={"x": "1"}).status_code == 403
    assert load_settings(data_dir, HID).sending_requested


def test_previews_are_escaped(data_dir):
    text = (
        (data_dir / "household.yaml")
        .read_text()
        .replace("full_name: Jordan Example", 'full_name: "Jordan <b>Example</b>"')
    )
    (data_dir / "household.yaml").write_text(text)
    page = _client(data_dir).get("/sending").text
    assert "<b>Example</b>" not in page and "Jordan &lt;b&gt;Example&lt;/b&gt;" in page


# --- brokers ----------------------------------------------------------------------------


def test_brokers_settings_list_each_catalog_broker_with_its_method(data_dir):
    page = _client(data_dir).get("/settings/brokers").text
    assert 'href="/settings/brokers"' in page and 'href="/settings/letters"' in page
    for broker_id in ("spokeo", "whitepages", "radaris"):
        assert re.search(rf'name="broker_{broker_id}" value="on" checked', page)
    assert 'Spokeo <span class="small">(request by: email)' in page
    assert 'Whitepages <span class="small">(request by: web form (not built yet)' in page


def test_turning_a_broker_off_saves_the_off_list_and_skips_it_in_the_preview(data_dir):
    c = _client(data_dir)
    fields = _fields(c.get("/settings/brokers").text, "/settings/brokers")
    data = {**fields, "broker_whitepages": "on", "broker_radaris": "on"}  # spokeo off
    r = c.post("/settings/brokers", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/brokers?saved=1"
    assert load_settings(data_dir, HID).disabled_brokers == ["spokeo"]
    assert not re.search(
        r'name="broker_spokeo" value="on" checked', c.get("/settings/brokers").text
    )
    page = c.get("/sending").text
    assert "Spokeo: turned off for this household" in page and "No letter would go yet" in page
    assert "(turned off)" in c.get("/brokers").text


def test_an_unknown_broker_is_refused_and_not_echoed(data_dir):
    c = _client(data_dir)
    fields = _fields(c.get("/settings/brokers").text, "/settings/brokers")
    r = c.post("/settings/brokers", data={**fields, "broker_evil-site": "on"})
    assert r.status_code == 400 and "only catalog brokers" in _errors(r.text)
    assert "evil" not in _errors(r.text)
    r = c.post("/settings/brokers", data={**fields, "broker_spokeo": "yes"})
    assert r.status_code == 400
    assert load_settings(data_dir, HID).disabled_brokers == []


def test_broker_ids_the_catalog_no_longer_lists_stay_off(data_dir):
    update_settings(
        data_dir, HID, lambda s: s.model_copy(update={"disabled_brokers": ["gone-broker"]})
    )
    c = _client(data_dir)
    fields = _fields(c.get("/settings/brokers").text, "/settings/brokers")
    c.post("/settings/brokers", data={**fields, "broker_spokeo": "on", "broker_radaris": "on"})
    assert load_settings(data_dir, HID).disabled_brokers == ["gone-broker", "whitepages"]


def test_a_stale_brokers_form_saves_nothing(data_dir):
    c = _client(data_dir)
    fields = _fields(c.get("/settings/brokers").text, "/settings/brokers")
    update_settings(data_dir, HID, lambda s: s.model_copy(update={"disabled_brokers": ["radaris"]}))
    r = c.post("/settings/brokers", data={**fields, "broker_spokeo": "on"})
    assert r.status_code == 409
    assert load_settings(data_dir, HID).disabled_brokers == ["radaris"]


def test_changing_the_brokers_turns_the_household_switch_off(data_dir):
    household_switch_on(data_dir)
    c = _client(data_dir)
    fields = _fields(c.get("/settings/brokers").text, "/settings/brokers")
    # Saving the same choices keeps the switch on.
    same = {**fields, "broker_spokeo": "on", "broker_whitepages": "on", "broker_radaris": "on"}
    r = c.post("/settings/brokers", data=same, follow_redirects=False)
    assert r.headers["location"] == "/settings/brokers?saved=1"
    assert load_settings(data_dir, HID).sending_requested
    fields = _fields(c.get("/settings/brokers").text, "/settings/brokers")
    r = c.post("/settings/brokers", data={**fields, "broker_spokeo": "on"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/brokers?saved=off"
    assert not load_settings(data_dir, HID).sending_requested
    assert "your sending switch was turned off" in c.get("/settings/brokers?saved=off").text


# --- letters ----------------------------------------------------------------------------


def _letters_form(c) -> dict[str, str]:
    return _fields(c.get("/settings/letters").text, "/settings/letters")


def test_the_letters_page_shows_the_fixed_parts_and_an_example(data_dir):
    page = _client(data_dir).get("/settings/letters").text
    assert 'name="letter_intro"' in page and 'name="letter_closing"' in page
    assert "The fixed part" in page and "at most 600 characters and 8" in page
    letter = _letters(page)[0]
    assert "For Avery Example" in page and "Example Broker" in letter


def test_preview_shows_the_letter_and_saves_nothing(data_dir):
    c = _client(data_dir)
    data = {
        **_letters_form(c),
        "letter_intro": "I hope you are well.",
        "letter_closing": "Many thanks.",
        "action": "preview",
    }
    r = c.post("/settings/letters", data=data)
    assert r.status_code == 200 and "Preview only: nothing was saved." in r.text
    letter = _letters(r.text)[0]
    assert "Hello,\n\nI hope you are well.\n\nI am asking you" in letter
    assert "once it is done.\n\nMany thanks.\n\nAvery Example" in letter
    assert load_settings(data_dir, HID).letter_intro is None


def test_saving_the_wording_writes_it_and_the_letters_use_it(data_dir):
    c = _client(data_dir)
    data = {**_letters_form(c), "letter_intro": "  I hope you are well.  \r\n", "action": "save"}
    r = c.post("/settings/letters", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/letters?saved=1"
    stored = load_settings(data_dir, HID)
    assert stored.letter_intro == "  I hope you are well." and stored.letter_closing is None
    assert "Hello,\n\n  I hope you are well.\n\nI am asking" in _letters(c.get("/sending").text)[0]
    # Blank means the default again.
    data = {**_letters_form(c), "letter_intro": "", "letter_closing": "", "action": "save"}
    c.post("/settings/letters", data=data)
    assert load_settings(data_dir, HID).letter_intro is None


def test_wording_errors_name_the_rule_and_never_echo_the_text(data_dir):
    c = _client(data_dir)
    bad = "Write to avery@example.test or see https://example.test"
    data = {**_letters_form(c), "letter_intro": bad, "letter_closing": "Bcc: x", "action": "save"}
    r = c.post("/settings/letters", data=data)
    errors = _errors(r.text)
    assert r.status_code == 400
    assert "letter_intro: no email addresses" in errors
    assert "letter_intro: no web addresses or domain names" in errors
    assert "letter_closing: no lines that start with a label and a colon" in errors
    assert "avery@" not in errors and "https" not in errors and "Bcc" not in errors
    assert load_settings(data_dir, HID).letter_intro is None


def test_own_words_are_escaped_in_the_preview(data_dir):
    c = _client(data_dir)
    data = {**_letters_form(c), "letter_intro": "<script>x</script>", "action": "preview"}
    r = c.post("/settings/letters", data=data)
    assert "<script>" not in r.text and "&lt;script&gt;x&lt;/script&gt;" in r.text


def test_guardian_letters_show_the_guardian_opener(data_dir):
    text = (data_dir / "household.yaml").read_text().replace("consent: none", "consent: guardian")
    (data_dir / "household.yaml").write_text(text)
    page = _client(data_dir).get("/settings/letters").text
    letters = _letters(page)
    assert len(letters) == 2
    assert "I am the parent or guardian of Riley Example, a minor" in letters[1]
    assert letters[1].rstrip().endswith("Avery Example</pre>\n</article>")


def test_changing_the_wording_turns_the_household_switch_off(data_dir):
    household_switch_on(data_dir)
    c = _client(data_dir)
    data = {**_letters_form(c), "letter_closing": "Thanks.", "action": "save"}
    r = c.post("/settings/letters", data=data, follow_redirects=False)
    assert r.headers["location"] == "/settings/letters?saved=off"
    stored = load_settings(data_dir, HID)
    assert stored.letter_closing == "Thanks." and not stored.sending_requested


def test_a_stale_letters_form_saves_nothing(data_dir):
    c = _client(data_dir)
    form = _letters_form(c)
    update_settings(data_dir, HID, lambda s: s.model_copy(update={"letter_closing": "Bye."}))
    r = c.post("/settings/letters", data={**form, "letter_intro": "Hi.", "action": "save"})
    assert r.status_code == 409
    assert load_settings(data_dir, HID).letter_intro is None
