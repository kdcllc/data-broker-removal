"""The web UI's Sightings page: the household's key of listing search (on and off, written
to the settings file only) and a read-only history of sightings. Offline: it searches
nothing, and the web code loads no ``dbr.search`` module."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from dbr.config import Settings  # noqa: E402
from dbr.household_settings import load_settings, settings_path, update_settings  # noqa: E402
from dbr.models import MatchedHit, MatchLabel  # noqa: E402
from dbr.sightings import SightingStore, sightings_path  # noqa: E402
from dbr.web.app import create_app  # noqa: E402
from dbr.web.settings import AuthMode, WebSettings  # noqa: E402

from .conftest import EXAMPLE, FIXTURES  # noqa: E402

HID = "example-family"
OWNER = "owner-object-id"
SECRET = "s" * 40
ENTRA = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({OWNER}), secret=SECRET)
NOW = datetime(2026, 12, 15, 18, 30, tzinfo=UTC)
CATALOG = FIXTURES / "catalog.yaml"
ROOT = Path(__file__).parent.parent
URL = "https://www.spokeo.example.test/Avery-Example/p123"


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    shutil.copy(EXAMPLE, d / "household.yaml")
    return d


def _client(data_dir, *, azure=False):
    settings = Settings(
        data_dir=data_dir,
        household_file=data_dir / "household.yaml",
        sending_enabled=False,
        search_enabled=azure,
        azure_openai_endpoint=None,
        azure_openai_deployment=None,
    )
    app = create_app(settings, ENTRA, catalog=CATALOG, clock=lambda: NOW)
    c = TestClient(app, base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    return c


def _token(c, action):
    html = c.get("/sightings").text
    form = re.search(rf'<form method="post" action="{action}">.*?</form>', html, re.S)
    assert form, action
    return re.search(r'name="csrf_token" value="([^"]*)"', form.group(0)).group(1)


def _hit(url=URL, label=MatchLabel.CONFIRMED, broker="spokeo"):
    return MatchedHit(broker_id=broker, url=url, label=label, reason="name+city")


def _store(data_dir):
    return SightingStore(data_dir, HID)


def _keep(data_dir, person="parent-1"):
    """One URL seen, then gone (two misses after a letter), one back, one still seen."""
    st = _store(data_dir)
    t0 = NOW - timedelta(days=90)
    sent = {"spokeo": t0 + timedelta(days=1)}
    urls = [URL, "https://www.spokeo.example.test/gone", "https://www.spokeo.example.test/back"]
    st.record_pass(person, [_hit(u) for u in urls], sent, t0)
    keep = [_hit(urls[0]), _hit(urls[2])]
    st.record_pass(person, keep, sent, t0 + timedelta(days=30))  # urls[1] miss 1
    st.record_pass(person, keep[:1], sent, t0 + timedelta(days=60))  # urls[1] gone, [2] miss 1
    st.record_pass(person, keep[:1], sent, t0 + timedelta(days=65))  # [2] gone
    st.record_pass(person, keep, sent, t0 + timedelta(days=70))  # [2] back


# --- the page -----------------------------------------------------------------------------


def test_the_nav_has_sightings_between_sending_and_settings(data_dir):
    page = _client(data_dir).get("/").text
    sending = page.index('href="/sending"')
    sightings = page.index('href="/sightings"')
    assert sending < sightings < page.index('href="/settings/household"')
    assert 'href="/sightings" aria-current="page"' in _client(data_dir).get("/sightings").text


@pytest.mark.parametrize("azure", [False, True])
@pytest.mark.parametrize("household", [False, True])
def test_the_page_shows_both_keys_for_all_four_combinations(data_dir, azure, household):
    if household:
        update_settings(
            data_dir, HID, lambda s: s.model_copy(update={"search_requested": True}), now=NOW
        )
    page = _client(data_dir, azure=azure).get("/sightings").text
    page = re.search(r"<section.*?</section>", page, re.S).group(0)
    on = azure and household
    assert f"<dt>Azure switch</dt><dd>{'on' if azure else 'off'}</dd>" in page
    assert re.search(rf"<dt>Your switch</dt><dd>{'on' if household else 'off'}", page)
    label = "on" if on else "off ("
    assert f"Search: {label}" in page
    assert ("Azure switch off" in page) is (not azure)
    assert "every 30 days" in page and "minors are never" in page


def test_sightings_show_status_url_as_text_and_the_gone_note(data_dir):
    _keep(data_dir)
    page = _client(data_dir).get("/sightings").text
    assert "<td>Spokeo</td>" in page and "<td>confirmed</td>" in page
    assert "<td>seen</td>" in page
    assert "gone from search since 2026-11-15" in page
    assert "back since 2026-11-25" in page
    assert f"<code>{URL}</code>" in page and f'href="{URL}"' not in page
    assert "http" not in re.sub(r"<code>[^<]*</code>", "", re.sub(r"<a [^>]*>", "", page))
    assert "does not mean the broker confirmed a deletion" in page
    assert "Last searched" in page and "2026-" in page


def test_guardian_and_none_have_a_reason_and_no_table(data_dir):
    text = (data_dir / "household.yaml").read_text()
    (data_dir / "household.yaml").write_text(text.replace("consent: none", "consent: guardian"))
    page = _client(data_dir).get("/sightings").text
    riley = page.split("<h3>Riley Example</h3>")[1]
    assert "not searched: a minor, never searched" in riley and "<table>" not in riley
    (data_dir / "household.yaml").write_text(text)
    riley = _client(data_dir).get("/sightings").text.split("<h3>Riley Example</h3>")[1]
    assert "no consent recorded" in riley and "<table>" not in riley


def test_an_adult_with_no_address_shows_kept_sightings(data_dir):
    _keep(data_dir)
    text = (data_dir / "household.yaml").read_text()
    start = text.index("  - id: parent-1")
    block_end = text.index("  - id: parent-2")
    block = re.sub(r"    addresses:\n(      - .*\n)+", "    addresses: []\n", text[start:block_end])
    (data_dir / "household.yaml").write_text(text[:start] + block + text[block_end:])
    avery = _client(data_dir).get("/sightings").text.split("<h3>Avery Example</h3>")[1]
    avery = avery.split("<h3>")[0]
    assert "not searched: no address" in avery and f"<code>{URL}</code>" in avery


def test_a_corrupt_sightings_file_gives_a_page_with_a_note_and_the_switch(data_dir):
    path = sightings_path(data_dir, HID)
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    c = _client(data_dir)
    r = c.get("/sightings")
    assert r.status_code == 200 and "sightings file could not be read" in r.text
    assert 'action="/sightings/on"' in r.text and "not json" not in r.text
    assert (
        c.post("/sightings/on", data={"csrf_token": _token(c, "/sightings/on")}).status_code == 200
    )
    assert load_settings(data_dir, HID).search_requested


def test_search_notes_are_listed_and_do_not_block_the_posts(data_dir):
    path = settings_path(data_dir, HID)
    path.parent.mkdir(parents=True)
    path.write_text("search_requested: maybe\n")
    c = _client(data_dir)
    assert "search_requested: not valid, read as the default" in c.get("/sightings").text
    r = c.post(
        "/sightings/on", data={"csrf_token": _token(c, "/sightings/on")}, follow_redirects=False
    )
    assert r.status_code == 303
    assert load_settings(data_dir, HID).search_requested
    assert not load_settings(data_dir, HID).search_notes


# --- the posts ----------------------------------------------------------------------------


def test_on_and_off_change_only_the_three_search_fields(data_dir):
    update_settings(
        data_dir,
        HID,
        lambda s: s.model_copy(update={"disabled_brokers": ["radaris"], "letter_intro": "Hi."}),
        now=NOW,
    )
    c = _client(data_dir)
    before = load_settings(data_dir, HID).model_dump()
    r = c.post(
        "/sightings/on",
        data={"csrf_token": _token(c, "/sightings/on"), "search_requested": "no"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/sightings?changed=on"
    on = load_settings(data_dir, HID)
    assert on.search_requested and on.search_requested_at == NOW
    assert on.search_requested_by and on.search_requested_by != OWNER
    after = on.model_dump()
    changed = {k for k in after if after[k] != before[k]}
    assert changed == {"search_requested", "search_requested_at", "search_requested_by"}
    assert "Your search switch is on." in c.get("/sightings?changed=on").text
    r = c.post(
        "/sightings/off", data={"csrf_token": _token(c, "/sightings/off")}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"] == "/sightings?changed=off"
    assert load_settings(data_dir, HID).model_dump() == before


def test_a_post_without_the_token_or_from_another_origin_changes_nothing(data_dir):
    c = _client(data_dir)
    token = _token(c, "/sightings/on")
    assert c.post("/sightings/on", data={"x": "1"}).status_code == 403
    assert c.post("/sightings/on", data={"csrf_token": "wrong"}).status_code == 403
    r = c.post(
        "/sightings/on",
        data={"csrf_token": token},
        headers={"origin": "https://attacker.test"},
    )
    assert r.status_code == 403
    assert not settings_path(data_dir, HID).exists()
    assert c.post("/sightings/on", data={"csrf_token": token}).status_code == 200  # follows 303
    assert load_settings(data_dir, HID).search_requested
    assert c.post("/sightings/off", data={"x": "1"}).status_code == 403
    assert load_settings(data_dir, HID).search_requested


def test_on_is_refused_while_a_choice_outside_search_is_not_valid(data_dir):
    path = settings_path(data_dir, HID)
    path.parent.mkdir(parents=True)
    path.write_text("disabled_brokers: 12\n")
    c = _client(data_dir)
    before = path.read_text()
    r = c.post("/sightings/on", data={"csrf_token": _token(c, "/sightings/on")})
    assert r.status_code == 409 and "not valid" in r.text and "Nothing changed" in r.text
    assert path.read_text() == before and not (data_dir / "backups").exists()


def test_off_still_writes_while_a_choice_is_not_valid_and_says_sending_went_off(data_dir):
    path = settings_path(data_dir, HID)
    path.parent.mkdir(parents=True)
    path.write_text("disabled_brokers: 12\nsearch_requested: true\nsending_requested: true\n")
    c = _client(data_dir)
    r = c.post(
        "/sightings/off", data={"csrf_token": _token(c, "/sightings/off")}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"] == "/sightings?changed=off_sending"
    stored = load_settings(data_dir, HID)
    assert not stored.search_requested and not stored.sending_requested
    assert "also turned your sending switch off" in c.get("/sightings?changed=off_sending").text


def test_the_page_never_starts_a_search(data_dir):
    c = _client(data_dir, azure=True)
    c.post("/sightings/on", data={"csrf_token": _token(c, "/sightings/on")})
    assert not sightings_path(data_dir, HID).exists()
    assert not (data_dir / "evidence").exists()


# --- the web code is kept clear of the search ----------------------------------------------


def test_no_web_file_names_the_search_key_or_the_app_vault():
    for f in (ROOT / "src" / "dbr" / "web").rglob("*"):
        if f.is_file() and f.suffix in {".py", ".html", ".css", ".txt", ".js"}:
            text = f.read_text()
            for name in ("dbr-tavily-key", "DBR_TAVILY_API_KEY", "DBR_APP_VAULT_URI"):
                assert name not in text, (f.name, name)


def test_importing_the_web_app_loads_no_search_module():
    code = (
        "import sys, dbr.web.app\n"
        "bad = sorted(m for m in sys.modules if m == 'dbr.search' or m.startswith('dbr.search.'))\n"
        "print('LOADED', bad)\n"
        "sys.exit(1 if bad else 0)\n"
    )
    r = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd=ROOT, check=False
    )
    assert r.returncode == 0, r.stdout + r.stderr
