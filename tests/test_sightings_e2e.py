"""Listing sightings end to end: several `dbr scheduled` runs over simulated months on a
canned search client, the direct letters sent through a recording transport, and the
Sightings page read back. Offline; fictional ``.test`` data only; files under ``tmp_path``."""

from __future__ import annotations

import asyncio
import re
import shutil
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from dbr import cli  # noqa: E402
from dbr.agents.request import RequestAgent  # noqa: E402
from dbr.catalog import load_catalog  # noqa: E402
from dbr.config import Settings  # noqa: E402
from dbr.evidence import EvidenceLog  # noqa: E402
from dbr.followups import letters_pass  # noqa: E402
from dbr.gate import LiveGate, fingerprint_for, read_settings  # noqa: E402
from dbr.household_settings import Schedule, update_settings  # noqa: E402
from dbr.ledger import Ledger, ThreadState  # noqa: E402
from dbr.models import CycleRequest, LetterKind, MatchLabel  # noqa: E402
from dbr.outbox import Outbox, RecordingTransport  # noqa: E402
from dbr.profiles import load_household  # noqa: E402
from dbr.search import Query, SearchHit  # noqa: E402
from dbr.sightings import SightingStore, status  # noqa: E402
from dbr.web.app import create_app  # noqa: E402
from dbr.web.settings import AuthMode, WebSettings  # noqa: E402
from dbr.workflow import build_workflow, run_cycle  # noqa: E402

from .conftest import FIXTURES, household_switch_on  # noqa: E402

HID = "pemberly-family"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
KEY = "tvly-canned-key-0000"
FIX = FIXTURES / "sightings"
CATALOG = FIX / "e2e_catalog.yaml"
OWNER = "owner-object-id"
ENTRA = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({OWNER}), secret="s" * 40)
NAMES = {"self": "Harper Pemberly", "agreed": "Rowan Pemberly"}
FORBIDDEN = [
    "Sage",  # the minor
    "Larch",  # a street
    "Birch",
    "555-01",  # a phone
    "pemberly-family.test",  # an email domain
    "harper@",
    "1980",  # a birth year
    "1982",
    "2013",
]


class CannedSearch:
    """A canned SearchClient: records every query, never touches the network. Per person,
    the same four catalog listings: a page on the main domain (confirmed), a page on the
    alias domain (likely), a street-and-city address page (likely, for the person who has
    a street), and a page on a third broker, which can be taken away (``missing``)."""

    def __init__(self) -> None:
        self.queries: list[Query] = []
        self.missing: set[str] = set()  # catalog host names whose pages are not returned

    def search(self, query: Query) -> list[SearchHit]:
        self.queries.append(query)
        name = query.text.split('"')[1]
        slug = name.lower().replace(" ", "-")
        age = 46 if name.startswith("Harper") else 44
        hits = [
            SearchHit(
                url=f"https://finder.test/p/{slug}",
                title=f"{name} in Fairhaven VA",
                content=f"{name}, age {age}, Fairhaven, VA",
            ),
            SearchHit(
                url=f"https://www.finder-sister.test/people/{slug}",
                title=f"{name} in Fairhaven VA",
                content="Public records",
            ),
            SearchHit(
                url="https://lookup.test/address/14-larch-avenue-fairhaven-va",
                title="14 Larch Avenue Fairhaven VA residents",
                content="Who lives at 14 Larch Avenue, Fairhaven, VA",
            ),
            SearchHit(
                url=f"https://records.test/p/{slug}",
                title=f"{name} in Fairhaven VA",
                content=f"{name}, age {age}, Fairhaven, VA",
            ),
            SearchHit(url="https://news.example.test/story", title=f"{name} wins a prize"),
        ]
        return [h for h in hits if not any(f"//{m}/" in h.url for m in self.missing)]

    def texts(self) -> list[str]:
        return [q.text for q in self.queries]


class Rig:
    def __init__(self, tmp_path, monkeypatch, *, search: bool) -> None:
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.household_file = self.data / "household.yaml"
        shutil.copy(FIX / "e2e_family.yaml", self.household_file)
        self.brokers = load_catalog(CATALOG)
        self.household = load_household(self.household_file)
        self.now = T0
        self.transport = RecordingTransport()
        self.evidence = EvidenceLog(self.data, HID)
        self.ledger = Ledger(self.data, HID)
        self.client = CannedSearch()
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(cli, "_now", lambda: self.now)
        monkeypatch.setattr(cli, "_search_client", lambda key: self.client)
        monkeypatch.delenv("DBR_SENDING_ENABLED", raising=False)
        if search:
            monkeypatch.setenv("DBR_SEARCH_ENABLED", "true")
            monkeypatch.setenv("DBR_TAVILY_API_KEY", KEY)
        household_switch_on(self.data, HID, catalog=CATALOG, household_file=self.household_file)
        update_settings(
            self.data,
            HID,
            lambda s: s.model_copy(update={"schedule": Schedule.OFF, "search_requested": search}),
        )

    def stored(self):
        return read_settings(self.data, HID)[0]

    def fingerprint(self) -> str:
        return fingerprint_for(self.household, self.brokers, self.stored())

    def outbox(self, azure: bool) -> Outbox:
        gate = LiveGate(
            azure=True,
            data_dir=self.data,
            household_id=HID,
            fingerprint=self.fingerprint(),
            max_age=0,
            environ=lambda: "true" if azure else "false",
        )
        return Outbox(
            gate=gate,
            evidence=self.evidence,
            email=self.transport,
            reply_to=self.household.contact_email,
            ledger=self.ledger,
            clock=lambda: self.now,
        )

    async def queue_letters(self) -> None:
        """A cycle with the Azure key off: every direct letter is queued, none is sent."""
        workflow = build_workflow(
            requester=RequestAgent(),
            outbox=self.outbox(False),
            evidence=self.evidence,
            ledger=self.ledger,
            clock=lambda: self.now,
        )
        request = CycleRequest(household=self.household, brokers=self.brokers)
        report = await run_cycle(workflow, request)
        assert report.sending_enabled is False and self.transport.sent == []

    async def letters(self):
        """The daily letters pass with both keys on: it sends the queued direct letters."""
        return await letters_pass(
            household=self.household,
            brokers_on=self.brokers,
            ledger=self.ledger,
            outbox=self.outbox(True),
            requester=RequestAgent(),
            now=self.now,
            evidence=self.evidence,
        )

    async def check(self, capsys, *extra: str) -> str:
        """One `dbr scheduled` run; the text of its `search:` line."""
        capsys.readouterr()
        code = await asyncio.to_thread(
            cli.main,
            [
                "scheduled",
                "--household",
                str(self.household_file),
                "--data-dir",
                str(self.data),
                "--catalog",
                str(CATALOG),
                *extra,
            ],
        )
        assert code == 0
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("search:")]
        assert len(lines) == 1
        return lines[0]

    def at(self, when: datetime) -> None:
        self.now = when

    def sightings(self, person: str | None = None):
        data = SightingStore(self.data, HID).load().sightings
        return [s for s in data if person in (None, s.person_id)]

    def page(self) -> str:
        settings = Settings(
            data_dir=self.data,
            household_file=self.household_file,
            sending_enabled=False,
            search_enabled=True,
            azure_openai_endpoint=None,
            azure_openai_deployment=None,
        )
        app = create_app(settings, ENTRA, catalog=CATALOG, clock=lambda: self.now)
        c = TestClient(app, base_url="https://testserver")
        c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
        res = c.get("/sightings")
        assert res.status_code == 200
        return res.text


def _rows(page: str, host: str) -> list[str]:
    """The table rows of the page whose URL is on ``host``."""
    return [r for r in re.findall(r"<tr>.*?</tr>", page, re.S) if f"//{host}/" in r]


async def _run_timeline(rig: Rig, capsys) -> dict[str, str]:
    out: dict[str, str] = {}
    out["day0"] = await rig.check(capsys)
    rig.at(T0 + timedelta(minutes=15))
    out["15m"] = await rig.check(capsys)
    rig.at(T0 + timedelta(hours=1))
    await rig.queue_letters()
    result = await rig.letters()
    out["letters_sent"] = str(len([a for a in result.actions if a.status.value == "sent"]))
    rig.at(T0 + 30 * DAY)
    rig.client.missing = {"records.test"}
    out["day30"] = await rig.check(capsys)
    rig.at(T0 + 60 * DAY)
    out["day60"] = await rig.check(capsys)
    return out


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch, search=True)


async def test_the_whole_story_over_ninety_days(rig, capsys):
    # run 1: the baseline
    line = await rig.check(capsys)
    assert line.startswith("search: 2 people · 6 queries · new 7 · seen 0 · gone 0 · back 0")
    assert len(rig.client.queries) == 6
    base = rig.sightings()
    assert {s.person_id for s in base} == {"self", "agreed"}
    by = {(s.person_id, s.broker_id, s.url.split("//")[1].split("/")[0]): s for s in base}
    # the alias domain is the main broker's, and its page is labelled likely
    alias = by[("self", "finder", "www.finder-sister.test")]
    assert alias.label is MatchLabel.LIKELY and alias.url.endswith("/harper-pemberly")
    assert by[("self", "finder", "finder.test")].label is MatchLabel.CONFIRMED
    # an address page (street and city, no name) is likely, and only for the person with a street
    address = by[("self", "lookup", "lookup.test")]
    assert address.label is MatchLabel.LIKELY and "street" in address.reason
    assert not [s for s in base if s.person_id == "agreed" and s.broker_id == "lookup"]
    assert all(s.household_id == HID and status(s) == "seen" for s in base)
    assert len(base) == 7  # 4 for self, 3 for agreed
    assert (rig.data / "sightings" / f"{HID}.json").exists()

    # a second check started at once queries nobody
    assert await rig.check(capsys) == "search: nothing due"
    assert len(rig.client.queries) == 6

    # 15 minutes later nobody is due; two checks back to back query once in all
    rig.at(T0 + timedelta(minutes=15))
    assert await rig.check(capsys) == "search: nothing due"
    assert len(rig.client.queries) == 6

    # the daily letters pass sends direct letters, to catalog addresses only
    rig.at(T0 + timedelta(hours=1))
    await rig.queue_letters()
    assert {t.state for t in rig.ledger.threads()} == {ThreadState.QUEUED}
    await rig.letters()
    sent = rig.transport.sent
    assert len(sent) == 9  # three people, three brokers
    assert {m["to"] for m in sent} == {f"privacy@{b}.test" for b in ("finder", "lookup", "records")}
    assert {t.kind for t in rig.ledger.threads()} == {LetterKind.DIRECT}
    assert {t.state for t in rig.ledger.threads()} == {ThreadState.SENT}
    assert not any("Sage" in m["body"] and "parent or guardian" not in m["body"] for m in sent)

    # day 30: the records.test listing is not returned: one miss, still seen; the rest seen
    rig.at(T0 + 30 * DAY)
    rig.client.missing = {"records.test"}
    line = await rig.check(capsys)
    assert line.startswith("search: 2 people · 6 queries · new 0 · seen 5 · gone 0 · back 0")
    assert {status(s) for s in rig.sightings()} == {"seen"}
    assert {s.misses for s in rig.sightings() if s.broker_id == "records"} == {1}
    # a second check started right after queries nothing
    assert await rig.check(capsys) == "search: nothing due"
    assert len(rig.client.queries) == 12

    # day 60: still missing: gone (since day 60); the others are seen
    rig.at(T0 + 60 * DAY)
    line = await rig.check(capsys)
    assert "seen 5 · gone 2 · back 0" in line
    gone = [s for s in rig.sightings() if status(s) == "gone"]
    assert {(s.person_id, s.broker_id) for s in gone} == {
        ("self", "records"),
        ("agreed", "records"),
    }
    assert {s.gone_since for s in gone} == {T0 + 60 * DAY}
    assert {status(s) for s in rig.sightings() if s.broker_id != "records"} == {"seen"}
    page = rig.page()
    gone_rows = _rows(page, "records.test")
    assert len(gone_rows) == 2
    for row in gone_rows:
        assert "gone from search since 2027-01-30" in row and "<td>Records</td>" in row
    for host in ("finder.test", "www.finder-sister.test", "lookup.test"):
        assert _rows(page, host)
        assert not any("gone from search" in r for r in _rows(page, host))

    # day 90: the listing returns: back
    rig.at(T0 + 90 * DAY)
    rig.client.missing = set()
    line = await rig.check(capsys)
    assert "seen 5 · gone 0 · back 2" in line
    assert {status(s) for s in rig.sightings() if s.broker_id == "records"} == {"back"}
    page = rig.page()
    back_rows = _rows(page, "records.test")
    assert len(back_rows) == 2
    for row in back_rows:
        assert "back since 2027-03-01" in row and "gone from search" not in row
    assert not any("gone from search since" in r for r in re.findall(r"<tr>.*?</tr>", page, re.S))

    # nothing was ever queried that names the minor or carries a street, phone, email or year
    texts = rig.client.texts()
    assert len(texts) == 24  # four searches of two people, three queries each
    for text in texts:
        assert text.split('"')[1] in NAMES.values()
        for forbidden in FORBIDDEN:
            assert forbidden not in text
    domains = {d for q in rig.client.queries for d in q.include_domains}
    assert domains == {"finder.test", "finder-sister.test", "lookup.test", "records.test"}
    for q in rig.client.queries:
        assert not any(f in str(q) for f in FORBIDDEN)


async def test_the_letters_are_the_same_with_search_off(tmp_path, monkeypatch, capsys):
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    results = {}
    for name, search in (("on", True), ("off", False)):
        with monkeypatch.context() as mp:
            rig = Rig(tmp_path / name, mp, search=search)
            await _run_timeline(rig, capsys)
            results[name] = rig
    on_rig, off_rig = results["on"], results["off"]
    assert on_rig.client.queries and off_rig.client.queries == []
    assert not (off_rig.data / "sightings").exists()
    assert on_rig.transport.sent  # something was composed
    assert on_rig.transport.sent == off_rig.transport.sent  # recipients, subjects, bodies
    assert on_rig.fingerprint() == off_rig.fingerprint()
    assert on_rig.stored().sending_fingerprint == off_rig.stored().sending_fingerprint
    assert [(t.person_id, t.broker_id, t.key) for t in on_rig.ledger.threads()] == [
        (t.person_id, t.broker_id, t.key) for t in off_rig.ledger.threads()
    ]


async def test_search_alone_sends_no_letters_and_letters_alone_search_nothing(rig, capsys):
    # the search keys on, the send gate's Azure key off: queries run, no letter goes
    await rig.check(capsys)
    await rig.queue_letters()
    assert rig.transport.sent == [] and rig.client.queries
    # a search key off with sending on: the letters go, no new query
    before = len(rig.client.queries)
    rig.monkeypatch.setenv("DBR_SEARCH_ENABLED", "false")
    rig.at(T0 + 40 * DAY)
    assert await rig.check(capsys) == "search: off (Azure switch off)"
    await rig.letters()
    assert len(rig.transport.sent) == 9
    assert len(rig.client.queries) == before


async def test_the_household_switch_off_stops_all_queries(rig, capsys):
    await rig.check(capsys)
    assert len(rig.client.queries) == 6
    rig.at(T0 + 31 * DAY)  # both people are due again
    update_settings(rig.data, HID, lambda s: s.model_copy(update={"search_requested": False}))
    assert await rig.check(capsys) == "search: off (household switch off)"
    assert len(rig.client.queries) == 6
    assert {s.last_seen for s in rig.sightings()} == {T0}  # the page was not searched either
    # the same day, switch back on: they were due, only the key held them back
    update_settings(rig.data, HID, lambda s: s.model_copy(update={"search_requested": True}))
    assert (await rig.check(capsys)).startswith("search: 2 people · 6 queries")
    assert len(rig.client.queries) == 12


async def test_the_azure_switch_off_stops_all_queries(rig, capsys):
    await rig.check(capsys)
    rig.at(T0 + 31 * DAY)
    rig.monkeypatch.setenv("DBR_SEARCH_ENABLED", "false")
    assert await rig.check(capsys) == "search: off (Azure switch off)"
    assert len(rig.client.queries) == 6
    rig.monkeypatch.setenv("DBR_SEARCH_ENABLED", "true")
    assert (await rig.check(capsys)).startswith("search: 2 people · 6 queries")
    assert len(rig.client.queries) == 12


async def test_no_letters_means_a_missing_listing_is_never_gone(rig, capsys):
    """Without a sent letter the listing may simply have dropped out of search."""
    await rig.check(capsys)
    rig.client.missing = {"records.test"}
    for days in (30, 60, 90):
        rig.at(T0 + days * DAY)
        await rig.check(capsys)
    records = [s for s in rig.sightings() if s.broker_id == "records"]
    assert records and {status(s) for s in records} == {"seen"}
    assert not any("gone from search" in r for r in _rows(rig.page(), "records.test"))
