"""The broker-outreach goal, end to end: the whole life of a request (search, letter,
reminder, reply, answer, final notice), the send gate, a crash between reserve and finish,
and direct mode on the bundled catalog. Every outside service is a fake: the fixture
searcher, a recording transport, saved mail in a directory, FastAPI's TestClient. A socket
guard fails any live network call in this module. Fictional ``.test`` data only; every file
is written under ``tmp_path``."""

from __future__ import annotations

import json
import re
import socket
import urllib.request
from datetime import UTC, datetime, timedelta

import pytest

from dbr.agents.inbox import InboxAgent, InboxState, LinkOpener, run_inbox
from dbr.agents.match import MatchAgent
from dbr.agents.request import RequestAgent
from dbr.agents.scout import FixtureSearcher, ScoutAgent
from dbr.catalog import load_catalog
from dbr.evidence import EvidenceLog
from dbr.followups import letters_pass
from dbr.gate import LiveGate, fingerprint_for, read_settings
from dbr.household_settings import default_off_ids, update_settings
from dbr.ledger import DAILY_LIMIT, Ledger, ThreadState
from dbr.legal import STATE_LAWS
from dbr.letters import channel_for
from dbr.models import (
    ActionStatus,
    BrokerTier,
    Channel,
    CycleRequest,
    LetterKind,
    LetterMode,
    Listing,
)
from dbr.outbox import Outbox, RecordingTransport
from dbr.profiles import load_household
from dbr.workflow import build_workflow, run_cycle

from .conftest import EXAMPLE, FIXTURES, household_switch_on

HID = "example-family"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
AUTHSERV = "mail.example.test"
PF = "peoplefinder.example.test"
BROKER = "peoplefinder-example"
URL = f"https://{PF}/p/avery-example-1"
CATALOG = (
    "brokers:\n"
    f"  - {{id: {BROKER}, name: PeopleFinder Example, domain: {PF}, kind: people_search,"
    f" privacy_email: privacy@{PF}}}\n"
)
LISTING = {
    "listings": [
        {
            "url": URL,
            "name": "Avery Example",
            "locations": ["Springfield, NC", "Riverton, VA"],
            "relatives": ["Jordan Example"],
        }
    ]
}
ID_ASK = (
    "Before we can process your request, please send a copy of your government-issued photo ID."
)
REFUSAL = "Your request is denied. We will not remove your record."
LAW_NAMES = [law.name.lower() for law in STATE_LAWS.values()]


# --- the socket guard --------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any attempt to open a connection or resolve a name fails the test."""

    def refuse(*args, **kwargs):
        raise AssertionError("a live network call in an offline test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def test_the_socket_guard_stops_any_live_call():
    with pytest.raises(AssertionError, match="live network call"):
        socket.create_connection(("broker.example.test", 443))
    with pytest.raises(AssertionError, match="live network call"):
        socket.socket().connect(("127.0.0.1", 9))
    with pytest.raises(AssertionError, match="live network call"):
        urllib.request.urlopen("http://broker.example.test/")  # noqa: S310


# --- the rig -----------------------------------------------------------------------------


class Crash(BaseException):
    """A process dying: not an Exception, so nothing in the code under test handles it."""


class CrashTransport(RecordingTransport):
    def __init__(self) -> None:
        super().__init__()
        self.crash: str | None = None  # "before": dies before the mail goes; "after": after

    async def send(self, *, to, subject, body, reply_to):
        if self.crash == "before":
            raise Crash
        msg_id = await super().send(to=to, subject=subject, body=body, reply_to=reply_to)
        if self.crash == "after":
            raise Crash
        return msg_id


class CrashEvidence(EvidenceLog):
    def __init__(self, data_dir, household_id, crash_step: str) -> None:
        super().__init__(data_dir, household_id)
        self.crash_step = crash_step

    def write(self, step, **fields):
        if step == self.crash_step:
            raise Crash
        return super().write(step, **fields)


class NoLinks:
    """The confirmation-link client: the sending gate is never on for links here."""

    def __init__(self) -> None:
        self.requested: list[str] = []

    async def open(self, url, domain):
        self.requested.append(url)
        raise AssertionError("no link may be opened")


class Rig:
    """One household's files under ``tmp_path`` and the fakes around them. Each call to
    ``cycle`` / ``letters`` builds a fresh outbox (a new job) reading the gate again."""

    def __init__(self, tmp_path, *, state="VA", bundled=False, found=True) -> None:
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.household_file = self.data / "household.yaml"
        text = EXAMPLE.read_text().replace("residence_state: NC", f"residence_state: {state}")
        assert f"residence_state: {state}" in text
        self.household_file.write_text(text)
        self.catalog_path = None if bundled else tmp_path / "catalog.yaml"
        if self.catalog_path is not None:
            self.catalog_path.write_text(CATALOG)
        self.brokers = load_catalog(self.catalog_path)
        self.household = load_household(self.household_file)
        self.search_dir = tmp_path / "search"
        self.search_dir.mkdir()
        if found:
            (self.search_dir / f"{BROKER}.json").write_text(json.dumps(LISTING))
        self.mailbox = tmp_path / "mailbox"
        self.mailbox.mkdir()
        self.now = T0
        self.azure = True
        self.transport = CrashTransport()
        self.links = NoLinks()
        self.evidence = EvidenceLog(self.data, HID)
        self.ledger = Ledger(self.data, HID)
        self._mails = 0
        self.reports: list = []

    # a new process: nothing in memory survives, the files do
    def fresh_process(self) -> None:
        self.evidence = EvidenceLog(self.data, HID)
        self.ledger = Ledger(self.data, HID)

    # the owner's side
    def turn_on(self, mode: LetterMode | None = None) -> None:
        if mode is not None:
            update_settings(self.data, HID, lambda s: s.model_copy(update={"letter_mode": mode}))
        household_switch_on(
            self.data, HID, catalog=self.catalog_path, household_file=self.household_file
        )

    def household_off(self) -> None:
        update_settings(self.data, HID, lambda s: s.model_copy(update={"sending_requested": False}))

    def stored(self):
        return read_settings(self.data, HID)[0]

    def mode(self) -> LetterMode:
        stored = self.stored()
        return stored.letter_mode if stored else LetterMode.MATCHED

    def off_ids(self) -> set[str]:
        stored = self.stored()
        return stored.brokers_off(self.brokers) if stored else default_off_ids(self.brokers)

    # the job's side
    def outbox(self) -> Outbox:
        gate = LiveGate(
            azure=True,
            data_dir=self.data,
            household_id=HID,
            fingerprint=fingerprint_for(self.household, self.brokers, self.stored()),
            max_age=0,  # read the files again before every action
            environ=lambda: "true" if self.azure else "false",
        )
        return Outbox(
            gate=gate,
            evidence=self.evidence,
            email=self.transport,
            reply_to=self.household.contact_email,
            ledger=self.ledger,
            clock=lambda: self.now,
        )

    async def cycle(self):
        workflow = build_workflow(
            scout=ScoutAgent(FixtureSearcher(self.search_dir)),
            matcher=MatchAgent(None),
            requester=RequestAgent(),
            outbox=self.outbox(),
            evidence=self.evidence,
            ledger=self.ledger,
            letter_mode=self.mode(),
            clock=lambda: self.now,
        )
        request = CycleRequest(
            household=self.household,
            brokers=self.brokers,
            disabled_brokers=sorted(self.off_ids()),
        )
        report = await run_cycle(workflow, request)
        self.reports.append(report)
        return report

    async def letters(self):
        return await letters_pass(
            household=self.household,
            brokers_on=[b for b in self.brokers if b.id not in self.off_ids()],
            mode=self.mode(),
            ledger=self.ledger,
            outbox=self.outbox(),
            requester=RequestAgent(),
            now=self.now,
            evidence=self.evidence,
        )

    async def inbox(self):
        agent = InboxAgent(
            self.brokers,
            LinkOpener(sending_enabled=False, client=self.links),
            None,
            authserv_id=AUTHSERV,
        )
        run = await run_inbox(
            HID,
            self.mailbox_reader(),
            agent,
            self.evidence,
            InboxState(self.data, HID),
            self.ledger,
            clock=lambda: self.now,
        )
        assert run.complete and not run.ledger_failed
        return run

    def mailbox_reader(self):
        from dbr.mail.imap import DirectoryMailbox

        return DirectoryMailbox(self.mailbox)

    def mail(self, body: str, *, authenticated: bool = True) -> None:
        """A reply to our first letter, from the broker's own domain. Unauthenticated:
        the same From, but no Authentication-Results header from our server."""
        self._mails += 1
        subject = self.transport.sent[0]["subject"]
        auth = (
            f"Authentication-Results: {AUTHSERV}; dmarc=pass header.from={PF}\r\n"
            if authenticated
            else ""
        )
        raw = (
            f"{auth}From: Privacy <privacy@{PF}>\r\nTo: removals@example.test\r\n"
            f"Subject: Re: {subject}\r\nMessage-ID: <m{self._mails}@{PF}>\r\n"
            f"Date: {self.now:%a, %d %b %Y %H:%M:%S +0000}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n"
        )
        (self.mailbox / f"{self._mails:03d}.eml").write_bytes(raw.encode())

    async def day(self, n: int, mail: str | None = None, **kw):
        """Day ``n`` of the thread: mail arrives, the inbox is read, the daily pass runs."""
        self.now = T0 + n * DAY
        if mail is not None:
            self.mail(mail, **kw)
        await self.inbox()
        return await self.letters()

    # what happened
    def thread(self):
        threads = self.ledger.threads()
        assert len(threads) == 1
        return threads[0]

    def kinds(self) -> list[LetterKind]:
        return [m.kind for m in self.thread().messages]

    def reserved_lines(self) -> list[dict]:
        return [x for x in self.evidence.read() if x.get("step") == "outbox_reserved"]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# --- a whole life ------------------------------------------------------------------------


async def test_a_virginia_adult_goes_from_listing_to_unresolved(rig):
    rig.turn_on()
    law = STATE_LAWS["VA"]
    cited = law.name.lower()

    # Day 0: the search finds the listing, the letter goes in the same cycle.
    report = await rig.cycle()
    assert report.filed == 1 and report.waiting == 0
    assert [a.status for a in report.actions] == [ActionStatus.SENT]
    assert len(rig.transport.sent) == 1
    first = rig.transport.sent[0]
    assert first["to"] == f"privacy@{PF}"
    assert cited in first["body"].lower()
    thread = rig.thread()
    assert thread.state is ThreadState.SENT
    assert (thread.law_state, thread.response_days) == ("VA", law.response_days)
    assert thread.due_at == T0 + timedelta(days=law.response_days)

    # Nothing is due while the broker has time; the same page found again is not a new letter.
    await rig.day(10)
    assert len(rig.transport.sent) == 1
    again = await rig.cycle()
    assert len(rig.transport.sent) == 1
    assert [a.status for a in again.actions] == []  # the listing is already a thread
    assert len(rig.ledger.threads()) == 1

    # The reminder goes on the deadline, not the day before.
    await rig.day(law.response_days - 1)
    assert rig.kinds() == [LetterKind.LISTING]
    await rig.day(law.response_days)
    assert rig.kinds() == [LetterKind.LISTING, LetterKind.REMINDER]
    assert cited in rig.transport.sent[-1]["body"].lower()

    # A mail that only claims to be the broker changes nothing.
    result = await rig.day(46, ID_ASK, authenticated=False)
    assert result.actions == [] and len(rig.transport.sent) == 2
    assert rig.thread().pending_answer is None

    # The authenticated "send ID" reply is answered once, with the matching letter.
    await rig.day(47, ID_ASK)
    assert rig.kinds()[-1] is LetterKind.ANSWER_ID and len(rig.transport.sent) == 3
    await rig.day(48)
    assert len(rig.transport.sent) == 3  # the answer goes once

    # The broker refuses after our answer: a final notice citing the law, never twice.
    await rig.day(50, REFUSAL)
    assert rig.kinds()[-1] is LetterKind.FINAL_NOTICE and len(rig.transport.sent) == 4
    assert cited in rig.transport.sent[-1]["body"].lower()
    await rig.day(51)
    assert len(rig.transport.sent) == 4

    # Fourteen days without a closing reply: the thread ends unresolved, and stays quiet.
    await rig.day(63)
    assert rig.thread().state is ThreadState.SENT
    result = await rig.day(64)
    assert [c.state for c in result.closed] == [ThreadState.UNRESOLVED]
    assert rig.thread().state is ThreadState.UNRESOLVED
    await rig.day(120)
    assert len(rig.transport.sent) == 4
    assert rig.kinds() == [
        LetterKind.LISTING,
        LetterKind.REMINDER,
        LetterKind.ANSWER_ID,
        LetterKind.FINAL_NOTICE,
    ]
    assert rig.links.requested == []
    assert len(rig.reserved_lines()) == 4  # every message was written down before it went


async def test_a_north_carolina_adult_ends_without_a_law_or_a_final_notice(tmp_path):
    rig = Rig(tmp_path, state="NC")
    rig.turn_on()
    await rig.cycle()
    thread = rig.thread()
    assert (thread.law_state, thread.response_days) == (None, 30)
    assert not any(name in rig.transport.sent[0]["body"].lower() for name in LAW_NAMES)

    await rig.day(29)
    assert len(rig.transport.sent) == 1
    await rig.day(30)
    assert rig.kinds() == [LetterKind.LISTING, LetterKind.REMINDER]
    await rig.day(31, ID_ASK)
    assert rig.kinds()[-1] is LetterKind.ANSWER_ID
    result = await rig.day(35, REFUSAL)  # another ask after our answer: no law, so it ends
    assert [c.state for c in result.closed] == [ThreadState.REFUSED]
    assert rig.thread().state is ThreadState.REFUSED
    await rig.day(100)

    assert LetterKind.FINAL_NOTICE not in rig.kinds() and len(rig.transport.sent) == 3
    assert not any(name in m["body"].lower() for m in rig.transport.sent for name in LAW_NAMES)
    assert rig.thread().legal_basis == "voluntary"


async def test_a_north_carolina_silence_closes_no_answer_after_the_reminder(tmp_path):
    rig = Rig(tmp_path, state="NC")
    rig.turn_on()
    await rig.cycle()
    await rig.day(30)
    assert rig.kinds() == [LetterKind.LISTING, LetterKind.REMINDER]
    await rig.day(43)
    assert rig.thread().state is ThreadState.SENT
    result = await rig.day(44)
    assert [c.state for c in result.closed] == [ThreadState.NO_ANSWER]
    assert len(rig.transport.sent) == 2


# --- either key of the gate -----------------------------------------------------------------


def key_off(rig: Rig, key: str) -> None:
    if key == "azure":
        rig.azure = False
    else:
        rig.household_off()


def key_on(rig: Rig, key: str) -> None:
    if key == "azure":
        rig.azure = True
    else:
        rig.turn_on()


@pytest.mark.parametrize("key", ["azure", "household"])
async def test_with_either_key_off_a_cycle_and_the_daily_pass_send_nothing(rig, key):
    rig.turn_on()
    key_off(rig, key)
    report = await rig.cycle()
    assert [a.status for a in report.actions] == [ActionStatus.HELD]
    result = await rig.letters()
    assert result.actions == []
    await rig.day(1)
    assert rig.transport.sent == []
    assert rig.reserved_lines() == []
    assert [t.state for t in rig.ledger.threads()] == [ThreadState.QUEUED]  # kept for later
    # The same letter goes once the key is back: the gate alone held it.
    key_on(rig, key)
    await rig.day(2)
    assert len(rig.transport.sent) == 1


@pytest.mark.parametrize("key", ["azure", "household"])
async def test_with_either_key_off_no_follow_up_goes(rig, key):
    rig.turn_on()
    await rig.cycle()
    assert len(rig.transport.sent) == 1
    key_off(rig, key)
    # A reminder is due on day 45 and an ask arrived: neither goes, in any pass.
    await rig.day(45, ID_ASK)
    await rig.cycle()
    await rig.letters()
    assert len(rig.transport.sent) == 1
    assert rig.kinds() == [LetterKind.LISTING]
    assert len(rig.reserved_lines()) == 1
    key_on(rig, key)
    await rig.letters()
    assert rig.kinds() == [LetterKind.LISTING, LetterKind.ANSWER_ID]  # the held ask is answered


async def test_a_mode_change_on_the_web_holds_the_job_until_the_previews_are_read_again(
    rig, tmp_path
):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from dbr.config import Settings
    from dbr.web.app import create_app
    from dbr.web.settings import AuthMode, WebSettings

    web = WebSettings(
        auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({"owner-object-id"}), secret="s" * 40
    )
    settings = Settings(
        data_dir=rig.data,
        household_file=rig.household_file,
        sending_enabled=True,
        azure_openai_endpoint=None,
        azure_openai_deployment=None,
    )
    app = create_app(
        settings,
        web,
        catalog=rig.catalog_path,
        flows=FIXTURES / "search_flows.yaml",
        clock=lambda: T0,
    )
    client = TestClient(app, base_url="https://testserver")
    client.headers["X-MS-CLIENT-PRINCIPAL-ID"] = "owner-object-id"

    def hidden(html: str, action: str) -> dict[str, str]:
        form = re.search(
            rf'<form method="post" action="{re.escape(action)}">.*?</form>', html, re.S
        )
        assert form, action
        return dict(
            re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form.group(0))
        )

    def read_previews():
        fields = hidden(client.get("/sending").text, "/sending/on")
        return client.post("/sending/on", data={**fields, "read_previews": "yes"})

    assert read_previews().status_code == 200
    assert rig.stored().sending_requested is True
    assert rig.stored().letter_mode is LetterMode.MATCHED

    # The owner switches the letter mode: sending turns itself off again.
    fields = hidden(client.get("/settings/brokers").text, "/settings/brokers")
    posted = client.post(
        "/settings/brokers",
        data={**fields, f"broker_{BROKER}": "on", "letter_mode": "direct"},
        follow_redirects=False,
    )
    assert posted.status_code == 303 and posted.headers["location"].endswith("saved=off")
    assert rig.stored().letter_mode is LetterMode.DIRECT
    assert rig.stored().sending_requested is False

    # The job (a new process, reading the files) finds its letters held: the listing letter
    # for Avery and, in direct mode, a direct letter for Jordan (nothing found there).
    report = await rig.cycle()
    assert [a.status for a in report.actions] == [ActionStatus.HELD] * 2
    assert {a.letter for a in report.actions} == {LetterKind.LISTING, LetterKind.DIRECT}
    await rig.day(1)
    assert rig.transport.sent == []
    assert [t.state for t in rig.ledger.threads()] == [ThreadState.QUEUED] * 2

    # Reading the previews again turns it on for the new letters, and the letter goes.
    assert read_previews().status_code == 200
    assert rig.stored().sending_requested is True
    await rig.day(2)
    assert len(rig.transport.sent) == 2
    assert {t.state for t in rig.ledger.threads()} == {ThreadState.SENT}


async def test_letters_changed_since_the_switch_was_turned_on_hold_sending(rig):
    rig.turn_on()
    # The wording changes without the owner reading the previews again (the file is edited
    # by hand): the stored fingerprint no longer fits the letters.
    update_settings(
        rig.data, HID, lambda s: s.model_copy(update={"letter_intro": "Thank you for your help."})
    )
    stored = rig.stored()
    assert stored.sending_requested is True
    assert fingerprint_for(rig.household, rig.brokers, stored) != stored.sending_fingerprint
    report = await rig.cycle()
    assert [a.status for a in report.actions] == [ActionStatus.HELD]
    assert rig.transport.sent == []


# --- a crash between reserve and finish -------------------------------------------------------


def queue_first_letter(rig: Rig) -> None:
    key = Listing(household_id=HID, person_id="parent-1", broker_id=BROKER, url=URL, name="x").key
    rig.ledger.queue(LetterKind.LISTING, "parent-1", BROKER, key, URL, rig.now)


CRASH_POINTS = [
    # (id, where it dies, letters that really went, the thread's state afterwards)
    ("after-reserve-before-evidence", "evidence:outbox_reserved", 0, ThreadState.UNCERTAIN),
    ("before-the-transport-sends", "transport:before", 0, ThreadState.UNCERTAIN),
    ("sent-before-finish-is-written", "transport:after", 1, ThreadState.UNCERTAIN),
    ("finish-never-written", "ledger:finish", 1, ThreadState.UNCERTAIN),
    ("finished-before-the-outcome-line", "evidence:outbox", 1, ThreadState.SENT),
]


@pytest.mark.parametrize(
    ("where", "went", "state"),
    [p[1:] for p in CRASH_POINTS],
    ids=[p[0] for p in CRASH_POINTS],
)
async def test_a_crash_after_reserving_never_sends_a_second_time(rig, where, went, state):
    rig.turn_on()
    queue_first_letter(rig)
    kind, _, point = where.partition(":")
    if kind == "evidence":
        rig.evidence = CrashEvidence(rig.data, HID, point)
    elif kind == "transport":
        rig.transport.crash = point
    else:

        def dies(*args, **kwargs):
            raise Crash

        rig.ledger.finish = dies  # the message is on its way and the ledger never hears
    with pytest.raises(Crash):
        await rig.letters()
    assert len(rig.transport.sent) == went

    # The next process finds what the files say, in every pass, on this day and the next.
    rig.fresh_process()
    rig.transport.crash = None
    for n in (0, 1, 2):
        rig.now = T0 + n * DAY
        await rig.letters()
        await rig.cycle()  # the search finds the same page again: no new request
    assert len(rig.transport.sent) == went
    assert [t.state for t in rig.ledger.threads()] == [state]
    assert [m.kind for m in rig.thread().messages] == [LetterKind.LISTING]

    # Nor does silence bring a reminder for a letter that may or may not have gone.
    if state is ThreadState.UNCERTAIN:
        await rig.inbox()
        for n in (40, 60):
            rig.now = T0 + n * DAY
            await rig.inbox()
            await rig.letters()
        assert len(rig.transport.sent) == went


async def test_a_crash_while_a_reminder_goes_never_sends_a_second_reminder(rig):
    rig.turn_on()
    await rig.cycle()
    rig.now = T0 + 45 * DAY
    await rig.inbox()

    def dies(*args, **kwargs):
        raise Crash

    rig.ledger.finish = dies
    with pytest.raises(Crash):
        await rig.letters()
    assert len(rig.transport.sent) == 2  # the reminder went; the ledger never heard

    rig.fresh_process()
    for n in (45, 46, 50):
        await rig.day(n)
    assert len(rig.transport.sent) == 2
    assert rig.kinds() == [LetterKind.LISTING, LetterKind.REMINDER]


# --- direct mode on the bundled catalog ----------------------------------------------------------


async def test_direct_mode_sends_at_most_ten_a_day_to_the_two_tiers_and_never_for_the_minor(
    tmp_path,
):
    rig = Rig(tmp_path, state="NC", bundled=True, found=False)
    rig.turn_on(LetterMode.DIRECT)
    tiers = (BrokerTier.PEOPLE_SEARCH, BrokerTier.LARGEST)
    eligible = [
        b
        for b in rig.brokers
        if b.id not in rig.off_ids() and b.tier in tiers and channel_for(b)[0] is Channel.EMAIL
    ]
    adults = [m for m in rig.household.members if m.may_act]
    minors = [m for m in rig.household.members if not m.may_act]
    assert minors and len(adults) == 2 and len(eligible) > DAILY_LIMIT  # preconditions
    allowed = {b.privacy_email for b in eligible}
    wanted = len(adults) * len(eligible)

    report = await rig.cycle()
    assert len(rig.transport.sent) == DAILY_LIMIT
    assert report.waiting == wanted - DAILY_LIMIT
    assert len(rig.reserved_lines()) == DAILY_LIMIT

    # Each later day sends at most ten more, until every pair has its one letter.
    for n in range(1, 8):
        rig.now = T0 + n * DAY
        before = len(rig.transport.sent)
        await rig.letters()
        assert len(rig.transport.sent) - before <= DAILY_LIMIT
        assert rig.ledger.sent_today(rig.now) <= DAILY_LIMIT
    assert len(rig.transport.sent) == wanted

    sent = rig.transport.sent
    assert {m["to"] for m in sent} <= allowed
    threads = rig.ledger.threads()
    assert {t.person_id for t in threads} == {m.id for m in adults}
    assert len({(t.person_id, t.broker_id) for t in threads}) == wanted
    assert all(t.kind is LetterKind.DIRECT and t.state is ThreadState.SENT for t in threads)
    # No letter carries more than name, city and the reply address.
    text = "\n".join(m["body"] + m["subject"] for m in sent)
    for secret in ("Riley", "555-0100", "avery@example.test", "1980", "Jordan Example 1982"):
        assert secret not in text
    assert all(m["reply_to"] == rig.household.contact_email for m in sent)


async def test_direct_mode_sends_nothing_while_the_mode_is_matched(tmp_path):
    rig = Rig(tmp_path, state="NC", bundled=True, found=False)
    rig.turn_on(LetterMode.MATCHED)
    await rig.cycle()
    await rig.letters()
    assert rig.transport.sent == [] and rig.ledger.threads() == []
