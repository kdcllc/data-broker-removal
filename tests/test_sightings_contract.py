from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from dbr.config import Settings
from dbr.gate import fingerprint_for, send_gate
from dbr.household_settings import _parse, load_settings, settings_path
from dbr.models import (
    Broker,
    MatchedHit,
    MatchLabel,
    PersonSearch,
    Sighting,
    SightingsFile,
)
from dbr.search.tavily import TAVILY_URL, TavilyClient
from dbr.sightings import sightings_path

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def broker(**kw) -> Broker:
    base = {"id": "acme", "name": "Acme", "domain": "acme.test", "kind": "people_search"}
    return Broker(**(base | kw))


def sighting(**kw) -> Sighting:
    base = {
        "household_id": "fam",
        "person_id": "avery",
        "broker_id": "acme",
        "url": "https://acme.test/p/1",
        "label": MatchLabel.LIKELY,
        "reason": "name+city",
        "first_seen": NOW,
        "last_seen": NOW,
    }
    return Sighting(**(base | kw))


def test_broker_aliases():
    assert broker(aliases=["sister.test"]).aliases == ["sister.test"]
    assert broker().aliases == []
    for bad in (["Bad.Test"], ["acme.test"], ["a.test", "a.test"], ["nodot"]):
        with pytest.raises(ValidationError):
            broker(aliases=bad)


def test_sighting_rules():
    assert sighting().misses == 0
    for bad in (
        {"label": MatchLabel.NOT_ME},
        {"url": "ftp://acme.test/x"},
        {"url": "https://acme.test/" + "a" * 2048},
        {"reason": "Has Space"},
        {"reason": "a" * 81},
        {"misses": -1},
        {"first_seen": datetime(2026, 1, 1)},
    ):
        with pytest.raises(ValidationError):
            sighting(**bad)


def test_matched_hit_and_person_search():
    hit = MatchedHit(broker_id="acme", url="https://acme.test/p", label="confirmed", reason="x")
    assert hit.label is MatchLabel.CONFIRMED
    assert PersonSearch(household_id="fam", person_id="avery").passes == 0
    with pytest.raises(ValidationError):
        PersonSearch(household_id="fam", person_id="avery", passes=-1)


def test_sightings_file_household_must_match():
    ok = SightingsFile(
        household_id="fam",
        people=[PersonSearch(household_id="fam", person_id="avery")],
        sightings=[sighting()],
    )
    assert ok.version == 1
    with pytest.raises(ValidationError):
        SightingsFile(household_id="other", sightings=[sighting()])
    with pytest.raises(ValidationError):
        SightingsFile(
            household_id="fam", people=[PersonSearch(household_id="x", person_id="avery")]
        )


def test_settings_search_flag(monkeypatch):
    base = {"DBR_DATA_DIR": "/tmp/x"}
    assert Settings.from_env(base).search_enabled is False
    for junk in ("false", "junk", ""):
        assert Settings.from_env(base | {"DBR_SEARCH_ENABLED": junk}).search_enabled is False
    assert Settings.from_env(base | {"DBR_SEARCH_ENABLED": "true"}).search_enabled is True
    s = Settings(Path("/x"), None, False, None, None)
    assert s.search_enabled is False and s.tavily_api_key is None and s.app_vault_uri is None
    s = Settings.from_env(
        base
        | {"DBR_TAVILY_API_KEY": "tvly-secret-key", "DBR_APP_VAULT_URI": "https://v.vault.test"}
    )
    assert s.tavily_api_key == "tvly-secret-key"
    assert "tvly-secret-key" not in repr(s)
    assert s.app_vault_uri == "https://v.vault.test/"
    with pytest.raises(ValueError, match="DBR_APP_VAULT_URI must be an https://"):
        Settings.from_env(base | {"DBR_APP_VAULT_URI": "http://v.test"})


def test_household_settings_search_fields_lenient(tmp_path, household, brokers):
    assert load_settings(tmp_path, "fam").search_requested is False
    for text in ("search_requested: 'yes'\n", "search_requested: 1\n", "search_requested_by: x\n"):
        parsed = _parse("household_id: fam\n" + text, "fam")
        assert parsed.search_requested is False and parsed.search_requested_by is None
        assert (
            len(parsed.search_notes) == 1
            and parsed.search_notes[0].startswith(text.split(":")[0])
            and parsed.notes == []
        )
    good = _parse(
        "search_requested: true\nsearch_requested_by: owner\n"
        "search_requested_at: 2026-12-01T00:00:00Z\n",
        "fam",
    )
    assert good.search_requested and good.search_notes == []


def test_bad_search_field_does_not_hold_sending(tmp_path, household, brokers):
    from dbr.household_settings import update_settings

    hid = household.id
    update_settings(
        tmp_path,
        hid,
        lambda s: s.model_copy(
            update={
                "sending_requested": True,
                "sending_requested_at": NOW,
                "sending_requested_by": "owner",
                "sending_fingerprint": fingerprint_for(household, brokers, s),
            }
        ),
        now=NOW,
    )
    path = settings_path(tmp_path, hid)
    path.write_text(path.read_text() + "search_requested: 'yes'\nsearch_requested_by: x\n")
    loaded = load_settings(tmp_path, hid)
    assert loaded.notes == [] and len(loaded.search_notes) == 2
    gate = send_gate(True, loaded, fingerprint=fingerprint_for(household, brokers, loaded))
    assert gate.on


def test_contract_constants():
    assert sightings_path(Path("/d"), "fam") == Path("/d/sightings/fam.json")
    assert TAVILY_URL == "https://api.tavily.com/search"


def test_tavily_repr_hides_key():
    assert "tvly-secret" not in repr(TavilyClient("tvly-secret"))


def test_tavily_urlopen_is_guarded_and_refuses_redirects():
    import urllib.request

    import dbr.search.tavily as t

    with pytest.raises(AssertionError):
        t.urlopen("https://api.tavily.com/search")
    handler = t._NoRedirect()
    req = urllib.request.Request(TAVILY_URL, headers={"Authorization": "Bearer k"})
    assert handler.redirect_request(req, None, 302, "Found", {}, "https://evil.test/") is None


def test_sightings_imports_no_search_module():
    code = (
        "import sys, dbr.sightings; "
        "bad = [m for m in sys.modules if m == 'dbr.search' or m.startswith('dbr.search.')]; "
        "sys.exit(1 if bad else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


def test_tavily_opener_refuses_a_redirect():
    import urllib.error
    import urllib.request

    import dbr.search.tavily as t

    assert any(isinstance(h, t._NoRedirect) for h in t._opener.handlers)
    assert not any(type(h) is urllib.request.HTTPRedirectHandler for h in t._opener.handlers)

    calls = []

    class Fake302(urllib.request.BaseHandler):
        handler_order = 100

        def https_open(self, req):
            calls.append(req.full_url)
            from email.message import Message

            hdrs = Message()
            hdrs["Location"] = "https://evil.test/"

            class Resp:
                code = 302
                msg = "Found"
                headers = hdrs
                url = req.full_url

                def read(self):
                    return b""

                def close(self):
                    pass

                def info(self):
                    return hdrs

            return Resp()

    opener = urllib.request.build_opener(t._NoRedirect, Fake302)
    with pytest.raises(urllib.error.HTTPError):
        opener.open(urllib.request.Request(t.TAVILY_URL, headers={"Authorization": "Bearer k"}))
    assert len(calls) == 1
    code = "import dbr.search.tavily as t; assert t.urlopen.__self__ is t._opener"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
