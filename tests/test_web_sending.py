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


def _articles(html: str) -> list[str]:
    return re.findall(r'<article class="letter">.*?</article>', html, re.S)


def _letters(html: str, heading: str = "Listing letters") -> list[str]:
    """The letters under one heading of the Sending page (the listing letters by default);
    every letter of a page that has no such heading."""
    if f"<h3>{heading}</h3>" not in html:
        return _articles(html)
    found = re.search(rf"<h3>{heading}</h3>(.*?)(?=<h[23]>|\Z)", html, re.S)
    return _articles(found.group(1)) if found else []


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
    household_switch_on(data_dir, catalog=CATALOG)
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
    household_switch_on(data_dir, catalog=CATALOG)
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
    # Off and with no status: the Brokers page counts it instead of listing it.
    assert "(turned off)" not in c.get("/brokers").text
    assert "1 more broker in the catalog is off" in c.get("/brokers").text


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
    household_switch_on(data_dir, catalog=CATALOG)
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


def _brokers_form(c) -> dict[str, str]:
    return _fields(c.get("/settings/brokers").text, "/settings/brokers")


ALL_ON = {"broker_spokeo": "on", "broker_whitepages": "on", "broker_radaris": "on"}


def test_the_brokers_page_offers_the_letter_mode_and_groups_the_brokers(data_dir):
    page = _client(data_dir).get("/settings/brokers").text
    assert "Who gets letters" in page
    assert re.search(r'name="letter_mode" value="matched" checked', page)
    assert re.search(r'name="letter_mode" value="direct" >', page)
    assert "Matched listings only" in page and "Also people-search and largest brokers" in page
    assert "no street," in page and "phone, email, birth year or relative" in page
    assert "People-search sites (3)" in page
    assert "<script" not in page


def test_saving_the_letter_mode_writes_it_and_turns_the_switch_off(data_dir):
    household_switch_on(data_dir, catalog=CATALOG)
    c = _client(data_dir)
    data = {**_brokers_form(c), **ALL_ON, "letter_mode": "direct"}
    r = c.post("/settings/brokers", data=data, follow_redirects=False)
    assert r.headers["location"] == "/settings/brokers?saved=off"
    saved = load_settings(data_dir, HID)
    assert str(saved.letter_mode) == "direct" and not saved.sending_requested
    assert re.search(r'name="letter_mode" value="direct" checked', c.get("/settings/brokers").text)


def test_saving_the_same_mode_keeps_the_switch_on(data_dir):
    household_switch_on(data_dir, catalog=CATALOG)
    c = _client(data_dir)
    data = {**_brokers_form(c), **ALL_ON, "letter_mode": "matched"}
    r = c.post("/settings/brokers", data=data, follow_redirects=False)
    assert r.headers["location"] == "/settings/brokers?saved=1"
    assert load_settings(data_dir, HID).sending_requested


def test_an_unknown_letter_mode_is_refused_and_not_echoed(data_dir):
    c = _client(data_dir)
    data = {**_brokers_form(c), **ALL_ON, "letter_mode": "evil-mode"}
    r = c.post("/settings/brokers", data=data)
    assert r.status_code == 400 and "letter_mode" in _errors(r.text)
    assert "evil" not in r.text
    assert str(load_settings(data_dir, HID).letter_mode) == "matched"


def test_a_stale_form_does_not_save_the_mode(data_dir):
    c = _client(data_dir)
    fields = _brokers_form(c)
    update_settings(data_dir, HID, lambda s: s.model_copy(update={"disabled_brokers": ["radaris"]}))
    r = c.post("/settings/brokers", data={**fields, **ALL_ON, "letter_mode": "direct"})
    assert r.status_code == 409
    assert str(load_settings(data_dir, HID).letter_mode) == "matched"


def test_the_sending_page_shows_each_letter_kind_in_mode_direct(data_dir):
    c = _client(data_dir)
    c.post("/settings/brokers", data={**_brokers_form(c), **ALL_ON, "letter_mode": "direct"})
    page = c.get("/sending").text
    assert "<h3>Listing letters</h3>" in page and "<h3>Direct letters</h3>" in page
    assert "<h3>Follow-up samples</h3>" in page
    direct = _letters(page, "Direct letters")
    assert len(direct) == 2 and "Avery Example at Spokeo" in direct[0]
    assert "direct" in direct[0].split("<p><strong>")[0]
    assert len(_letters(page)) == 2
    followups = _letters(page, "Follow-up samples")
    assert followups and any("reminder" in x.split("<p><strong>")[0] for x in followups)


def test_the_sending_page_shows_no_direct_letter_in_mode_matched(data_dir):
    page = _client(data_dir).get("/sending").text
    assert "<h3>Direct letters</h3>" not in page
    assert "<h3>Follow-up samples</h3>" in page
    assert not any("direct" in x.split("<p><strong>")[0] for x in _articles(page))


def test_a_changed_mode_makes_the_sending_form_stale(data_dir):
    c = _client(data_dir)
    fields = _fields(c.get("/sending").text, "/sending/on")
    update_settings(data_dir, HID, lambda s: s.model_copy(update={"letter_mode": "direct"}))
    r = c.post("/sending/on", data={**fields, "read_previews": "yes"})
    assert r.status_code == 409 and "letters changed" in _errors(r.text)
    assert not load_settings(data_dir, HID).sending_requested


def test_brokers_that_are_off_by_default_are_one_count_on_the_sending_page(data_dir):
    catalog = data_dir / "catalog.yaml"
    catalog.write_text(
        CATALOG.read_text()
        + "  - {id: obscure, name: Obscure, domain: obscure.test, kind: registered_broker,"
        " privacy_email: privacy@obscure.test, default_off: true}\n"
    )
    c = _client(data_dir, catalog=catalog)
    page = c.get("/sending").text
    assert "1 more broker is off by default" in page and "Obscure" not in page
    # The turn-on works with a default-off broker: the page and the gate read the same letters.
    assert _turn_on(c, **{}).status_code in (200, 303)
    assert load_settings(data_dir, HID).sending_requested


def test_opting_in_to_a_default_off_broker_is_saved_as_enabled(data_dir):
    catalog = data_dir / "catalog.yaml"
    catalog.write_text(
        CATALOG.read_text()
        + "  - {id: obscure, name: Obscure, domain: obscure.test, kind: registered_broker,"
        " privacy_email: privacy@obscure.test, default_off: true}\n"
    )
    c = _client(data_dir, catalog=catalog)
    page = c.get("/settings/brokers").text
    assert not re.search(r'name="broker_obscure" value="on" checked', page)
    r = c.post(
        "/settings/brokers",
        data={**_brokers_form(c), **ALL_ON, "broker_obscure": "on"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    saved = load_settings(data_dir, HID)
    assert saved.enabled_brokers == ["obscure"] and saved.disabled_brokers == []
    assert "Obscure: turned off" not in c.get("/sending").text


def test_the_whole_bundled_catalog_works_in_the_brokers_form(data_dir):
    c = _client(data_dir, catalog=None)
    page = c.get("/settings/brokers").text
    assert "<details>" in page and "<details open" not in page
    assert "Other brokers (666)" in page
    fields = _brokers_form(c)
    ids = re.findall(r'name="broker_([\w-]+)" value="on"', page)
    assert len(ids) == 694
    # Everything on, the way a browser posts the whole form.
    r = c.post(
        "/settings/brokers",
        data={**fields, **{f"broker_{i}": "on" for i in ids}, "letter_mode": "direct"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text[:300]
    saved = load_settings(data_dir, HID)
    assert len(saved.enabled_brokers) == 666 and saved.disabled_brokers == []
    # And with only the shown-by-default brokers ticked, nothing else is opted in.
    r = c.post(
        "/settings/brokers",
        data={**_brokers_form(c), "letter_mode": "matched"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    saved = load_settings(data_dir, HID)
    assert saved.enabled_brokers == [] and len(saved.disabled_brokers) == 28
    assert c.get("/sending").status_code == 200 and c.get("/brokers").status_code == 200


def test_turning_sending_on_works_with_the_bundled_catalog(data_dir):
    c = _client(data_dir, catalog=None)
    r = _turn_on(c)
    assert r.status_code in (200, 303) and load_settings(data_dir, HID).sending_requested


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
    assert "letter_intro: letters, digits, spaces and the punctuation" in errors
    assert "letter_intro: no web addresses, domain names, email addresses" in errors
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
    household_switch_on(data_dir, catalog=CATALOG)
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


# --- the letters at turn-on, checked again under the settings lock ------------------------


def test_a_cycle_writing_the_evidence_log_does_not_make_the_page_stale(data_dir):
    c = _client(data_dir)
    fields = _fields(c.get("/sending").text, "/sending/on")
    EvidenceLog(data_dir, HID).write(
        "match",
        cycle_id="c9",
        person_id="parent-1",
        broker_id="spokeo",
        listing_key="k",
        decision="file",
    )
    r = c.post("/sending/on", data={**fields, "read_previews": "yes"}, follow_redirects=False)
    assert r.status_code == 303 and load_settings(data_dir, HID).sending_requested


def _save_lands_before_the_lock(monkeypatch, save):
    """Run ``save`` just before the turn-on's locked write, after its first check."""
    import dbr.web.app as web_app

    real = web_app.update_settings
    done = []

    def late(data_dir, household_id, change, **kw):
        if not done:
            done.append(1)
            save()
        return real(data_dir, household_id, change, **kw)

    monkeypatch.setattr(web_app, "update_settings", late)


@pytest.mark.parametrize("what", ["letters", "brokers", "family"])
def test_a_save_between_the_check_and_the_lock_refuses_the_turn_on(data_dir, monkeypatch, what):
    c = _client(data_dir)
    fields = _fields(c.get("/sending").text, "/sending/on")

    def save():
        if what == "letters":
            update_settings(data_dir, HID, lambda s: s.model_copy(update={"letter_intro": "Hi."}))
        elif what == "brokers":
            update_settings(
                data_dir, HID, lambda s: s.model_copy(update={"disabled_brokers": ["spokeo"]})
            )
        else:
            path = data_dir / "household.yaml"
            path.write_text(path.read_text().replace("Jordan Example", "Jordan Q Example"))

    _save_lands_before_the_lock(monkeypatch, save)
    r = c.post("/sending/on", data={**fields, "read_previews": "yes"})
    assert r.status_code == 409 and "The letters changed" in _errors(r.text)
    stored = load_settings(data_dir, HID)
    assert not stored.sending_requested and stored.sending_fingerprint is None


def test_turning_on_stores_the_fingerprint_of_the_letters_read(data_dir):
    c = _client(data_dir, azure=True)
    page = c.get("/sending").text
    version = _fields(page, "/sending/on")["version"]
    _turn_on(c)
    stored = load_settings(data_dir, HID)
    assert stored.sending_fingerprint == version
    assert "Sending: on" in c.get("/sending").text
    # Turning it off clears it.
    token = _fields(c.get("/sending").text, "/sending/off")["csrf_token"]
    c.post("/sending/off", data={"csrf_token": token})
    assert load_settings(data_dir, HID).sending_fingerprint is None


def test_a_family_edit_after_turn_on_holds_sending_until_turned_on_again(data_dir):
    c = _client(data_dir, azure=True)
    _turn_on(c)
    assert "Sending: on" in c.get("/sending").text
    path = data_dir / "household.yaml"
    path.write_text(path.read_text().replace("residence_state: NC", "residence_state: VA"))
    page = c.get("/sending").text
    assert "Sending: off (letters changed since you turned sending on; read the new previews)" in (
        page
    )
    assert "on, but held: the letters changed since you turned it on" in page
    assert 'action="/sending/on"' in page and 'action="/sending/off"' in page
    _turn_on(c)
    assert "Sending: on" in c.get("/sending").text


def test_turn_on_and_a_letters_save_at_once_never_leave_unread_letters_on(data_dir):
    """Whichever lands first, the switch never ends on for letters the owner did not read:
    a save after the turn-on turns it off, a save before it refuses the turn-on."""
    import threading

    for n in range(6):
        update_settings(
            data_dir,
            HID,
            lambda s: s.model_copy(
                update={
                    "letter_intro": None,
                    "sending_requested": False,
                    "sending_fingerprint": None,
                }
            ),
        )
        a, b = _client(data_dir, azure=True), _client(data_dir, azure=True)
        on_fields = {**_fields(a.get("/sending").text, "/sending/on"), "read_previews": "yes"}
        save_fields = {**_letters_form(b), "letter_intro": f"Hello number {n}.", "action": "save"}
        barrier = threading.Barrier(2)
        codes = {}

        def turn_on(client=a, fields=on_fields, barrier=barrier, codes=codes):
            barrier.wait()
            codes["on"] = client.post("/sending/on", data=fields, follow_redirects=False)

        def save(client=b, fields=save_fields, barrier=barrier, codes=codes):
            barrier.wait()
            codes["save"] = client.post("/settings/letters", data=fields, follow_redirects=False)

        threads = [threading.Thread(target=turn_on), threading.Thread(target=save)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert codes["save"].status_code == 303
        assert codes["on"].status_code in (303, 409)
        stored = load_settings(data_dir, HID)
        assert stored.letter_intro == f"Hello number {n}."
        assert not stored.sending_requested and stored.sending_fingerprint is None
        assert "Sending: off (your switch off)" in a.get("/sending").text


# --- the owner's words only in the letters the owner signs --------------------------------


def test_own_words_go_only_in_the_owners_letters(data_dir):
    c = _client(data_dir)
    data = {**_letters_form(c), "letter_intro": "I hope you are well.", "action": "save"}
    c.post("/settings/letters", data=data)
    letters = _letters(c.get("/sending").text)
    avery, jordan = letters
    assert "Avery Example at Spokeo" in avery and "I hope you are well." in avery
    assert "Jordan Example at Spokeo" in jordan and "I hope you are well." not in jordan
    page = c.get("/settings/letters").text
    assert "Your words go only in the letters you sign" in page
    assert "For Avery Example" in page


def test_own_words_go_in_a_minors_letter_the_owner_signs(data_dir):
    path = data_dir / "household.yaml"
    path.write_text(path.read_text().replace("consent: none", "consent: guardian"))
    c = _client(data_dir)
    data = {**_letters_form(c), "letter_closing": "Many thanks.", "action": "save"}
    c.post("/settings/letters", data=data)
    letters = _letters(c.get("/sending").text)
    riley = next(x for x in letters if "Riley Example at Spokeo" in x)
    assert "Many thanks.\n\nAvery Example" in riley
    jordan = next(x for x in letters if "Jordan Example at Spokeo" in x)
    assert "Many thanks." not in jordan


def test_web_and_jobs_read_the_same_catalog_setting(data_dir, monkeypatch):
    settings = Settings(
        data_dir=data_dir,
        household_file=data_dir / "household.yaml",
        sending_enabled=False,
        azure_openai_endpoint=None,
        azure_openai_deployment=None,
        catalog_file=FIXTURES / "search_catalog.yaml",
    )
    app = create_app(settings, ENTRA, flows=FIXTURES / "search_flows.yaml", clock=lambda: NOW)
    c = TestClient(app, base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    assert "No letter would go yet" in c.get("/sending").text  # the setting's catalog
    monkeypatch.setenv("DBR_CATALOG_FILE", str(FIXTURES / "catalog.yaml"))
    assert Settings.from_env().catalog_file == FIXTURES / "catalog.yaml"
