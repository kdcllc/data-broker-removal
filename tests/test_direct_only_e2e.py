"""A direct-only household end to end: the cycle and the letters pass with the send gate
closed and then open, an older ledger and settings file (listing threads, ``letter_mode``)
running through a cycle, and outcome tests for the follow-up, ledger and gate paths this
goal changed. Every outside service is a fake (a recording transport); fictional ``.test``
data only; every file is written under ``tmp_path``."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from dbr.agents.request import RequestAgent
from dbr.catalog import load_catalog
from dbr.evidence import EvidenceLog
from dbr.followups import DEFAULT_RESPONSE_DAYS, letters_pass
from dbr.gate import LiveGate, fingerprint_for, read_settings
from dbr.household_settings import settings_path, update_settings
from dbr.ledger import DAILY_LIMIT, Ledger, ThreadState
from dbr.models import ActionStatus, CycleRequest, LetterKind, direct_key
from dbr.outbox import Outbox, RecordingTransport
from dbr.profiles import load_household
from dbr.workflow import build_workflow, run_cycle

from .conftest import household_switch_on

HID = "direct-family"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)

CATALOG = """\
brokers:
  - {id: finder, name: Finder, domain: finder.test, kind: people_search, privacy_email: privacy@finder.test}
  - {id: bigdata, name: BigData, domain: bigdata.test, kind: registered_broker, tier: largest, privacy_email: privacy@bigdata.test}
  - {id: smallco, name: SmallCo, domain: smallco.test, kind: registered_broker, tier: other, privacy_email: privacy@smallco.test}
  - {id: optedin, name: OptedIn, domain: optedin.test, kind: registered_broker, tier: other, default_off: true, privacy_email: privacy@optedin.test}
  - {id: notopted, name: NotOpted, domain: notopted.test, kind: registered_broker, tier: other, default_off: true, privacy_email: privacy@notopted.test}
  - {id: turnedoff, name: TurnedOff, domain: turnedoff.test, kind: registered_broker, tier: other, privacy_email: privacy@turnedoff.test}
"""  # noqa: E501
HOUSEHOLD = """\
id: direct-family
residence_state: VA
contact_email: removals@direct-family.test
members:
  - {id: owner, full_name: Avery Direct, birth_year: 1980, addresses: [{city: Riverton, state: VA}], phones: ["555-0101"], emails: [avery@direct-family.test], consent: self}
  - {id: spouse, full_name: Jordan Direct, birth_year: 1982, addresses: [{city: Riverton, state: VA}], consent: agreed}
  - {id: kid, full_name: Riley Direct, birth_year: 2012, addresses: [{city: Riverton, state: VA}], consent: guardian}
  - {id: elder, full_name: Morgan Direct, birth_year: 1955, addresses: [{city: Riverton, state: VA}], consent: none}
"""  # noqa: E501
ENABLED = {"finder", "bigdata", "smallco", "optedin"}  # what gets a letter


class Rig:
    def __init__(self, tmp_path) -> None:
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.household_file = tmp_path / "household.yaml"
        self.household_file.write_text(HOUSEHOLD)
        self.catalog_path = tmp_path / "catalog.yaml"
        self.catalog_path.write_text(CATALOG)
        self.brokers = load_catalog(self.catalog_path)
        self.household = load_household(self.household_file)
        self.now = T0
        self.azure = True
        self.transport = RecordingTransport()
        self.evidence = EvidenceLog(self.data, HID)
        self.ledger = Ledger(self.data, HID)
        update_settings(
            self.data,
            HID,
            lambda s: s.model_copy(
                update={"disabled_brokers": ["turnedoff"], "enabled_brokers": ["optedin"]}
            ),
        )

    def turn_on(self) -> None:
        household_switch_on(
            self.data, HID, catalog=self.catalog_path, household_file=self.household_file
        )

    def stored(self):
        return read_settings(self.data, HID)[0]

    def off_ids(self) -> set[str]:
        return self.stored().brokers_off(self.brokers)

    def outbox(self) -> Outbox:
        gate = LiveGate(
            azure=True,
            data_dir=self.data,
            household_id=HID,
            fingerprint=fingerprint_for(self.household, self.brokers, self.stored()),
            max_age=0,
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
            requester=RequestAgent(),
            outbox=self.outbox(),
            evidence=self.evidence,
            ledger=self.ledger,
            clock=lambda: self.now,
        )
        request = CycleRequest(
            household=self.household,
            brokers=self.brokers,
            disabled_brokers=sorted(self.off_ids()),
        )
        return await run_cycle(workflow, request)

    async def letters(self):
        return await letters_pass(
            household=self.household,
            brokers_on=[b for b in self.brokers if b.id not in self.off_ids()],
            ledger=self.ledger,
            outbox=self.outbox(),
            requester=RequestAgent(),
            now=self.now,
            evidence=self.evidence,
        )

    def pairs(self) -> set[tuple[str, str]]:
        return {(t.person_id, t.broker_id) for t in self.ledger.threads()}

    def sent_to(self) -> list[str]:
        return [m["to"] for m in self.transport.sent]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


async def test_gate_closed_cycle_queues_every_direct_letter_and_sends_nothing(rig):
    rig.turn_on()
    rig.azure = False  # the household's key alone sends nothing
    report = await rig.cycle()
    assert report.sending_enabled is False
    assert report.queued == 3 * len(ENABLED)  # three acting people x four brokers on
    assert rig.transport.sent == []
    assert all(a.status is not ActionStatus.SENT for a in report.actions)
    threads = rig.ledger.threads()
    assert {t.state for t in threads} == {ThreadState.QUEUED}
    assert {t.kind for t in threads} == {LetterKind.DIRECT}
    assert {b for _, b in rig.pairs()} == ENABLED
    assert {p for p, _ in rig.pairs()} == {"owner", "spouse", "kid"}  # consent none: nobody
    assert rig.ledger.sent_today(rig.now) == 0


async def test_household_key_off_with_azure_on_sends_nothing(rig):
    report = await rig.cycle()  # the household never turned sending on
    assert report.sending_enabled is False
    assert rig.transport.sent == []
    assert report.queued == 3 * len(ENABLED)


async def test_gate_open_sends_up_to_the_daily_cap_to_catalog_addresses(rig):
    rig.turn_on()
    report = await rig.cycle()
    assert report.sending_enabled is True
    assert len(rig.transport.sent) == DAILY_LIMIT  # twelve are queued, ten go today
    assert report.waiting == 3 * len(ENABLED) - DAILY_LIMIT
    allowed = {f"privacy@{b}.test" for b in ENABLED}
    assert set(rig.sent_to()) <= allowed
    for mail in rig.transport.sent:
        assert mail["reply_to"] == "removals@direct-family.test"
        assert "Morgan Direct" not in mail["body"]  # consent none: never named
    # no letter to a broker that is off, opted out of by default, or not opted into
    assert not {"turnedoff", "notopted"} & {b for _, b in rig.pairs()}
    sent_threads = [t for t in rig.ledger.threads() if t.state is ThreadState.SENT]
    assert len(sent_threads) == DAILY_LIMIT

    # the next day the rest goes, and nothing goes twice
    rig.now = T0 + DAY
    await rig.cycle()
    assert len(rig.transport.sent) == 3 * len(ENABLED)
    assert {t.state for t in rig.ledger.threads()} == {ThreadState.SENT}
    assert len(set(rig.sent_to())) == len(ENABLED)
    await rig.cycle()
    assert len(rig.transport.sent) == 3 * len(ENABLED)


async def test_each_letter_is_signed_by_the_right_person_and_cites_the_right_law(rig):
    rig.turn_on()
    await rig.cycle()
    rig.now = T0 + DAY
    await rig.cycle()
    by_person: dict[str, list[dict]] = {"owner": [], "spouse": [], "kid": []}
    for t in rig.ledger.threads():
        ref = f"[ref {t.key[:10]}]"
        mail = next(m for m in rig.transport.sent if ref in m["subject"])
        by_person[t.person_id].append(mail)
    assert all(len(v) == len(ENABLED) for v in by_person.values())
    for mail in by_person["kid"]:  # a minor: the owner signs, as a parent, no law cited
        assert "parent or guardian of Riley Direct" in mail["body"]
        assert mail["body"].rstrip().endswith("Avery Direct")
        assert "Virginia" not in mail["body"]
    for mail in by_person["spouse"]:  # an agreed adult signs for themselves
        assert mail["body"].rstrip().endswith("Jordan Direct")
        assert "guardian" not in mail["body"]
    for mail in by_person["owner"]:
        assert mail["body"].rstrip().endswith("Avery Direct")
    kid = [t for t in rig.ledger.threads() if t.person_id == "kid"]
    assert {t.law_state for t in kid} == {None}
    assert {t.law_state for t in rig.ledger.threads() if t.person_id == "owner"} == {"VA"}


async def test_an_unanswered_thread_plans_a_reminder_and_a_minors_thread_closes_after(rig):
    rig.turn_on()
    await rig.cycle()
    rig.now = T0 + DAY
    await rig.cycle()  # all twelve are out
    sent = len(rig.transport.sent)
    # Before the deadline nothing is due.
    rig.now = T0 + DAY + timedelta(days=DEFAULT_RESPONSE_DAYS - 2)
    rig.ledger.mark_inbox_read(rig.now)
    assert (await rig.letters()).actions == []
    assert len(rig.transport.sent) == sent
    # After it, the inbox read and fresh, every unanswered thread gets its reminder.
    rig.now = T0 + 90 * DAY
    rig.ledger.mark_inbox_read(rig.now)
    result = await rig.letters()
    reminders = [a for a in result.actions if a.letter is LetterKind.REMINDER]
    assert reminders  # the daily cap holds some back; the rest follow the next day
    assert {a.status for a in reminders} == {ActionStatus.SENT}
    assert all(r.letter is LetterKind.REMINDER for r in result.actions)
    assert len(rig.transport.sent) == sent + len(result.actions)
    while True:
        rig.now += DAY
        rig.ledger.mark_inbox_read(rig.now)
        more = await rig.letters()
        if not more.actions:
            break
    kinds = {
        t.person_id: [m.kind for m in t.messages]
        for t in rig.ledger.threads()
        if t.broker_id == "finder"
    }
    assert kinds["kid"] == [LetterKind.DIRECT, LetterKind.REMINDER]


# --- an older ledger and settings file -----------------------------------------------------


def old_listing(key, person, broker, kind, state, *, sent=True):
    at = (T0 - 5 * DAY).isoformat()
    message = {"id": "m1", "kind": kind, "reserved_at": at, "status": "sent", "done_at": at}
    return {
        "key": key,
        "person_id": person,
        "broker_id": broker,
        "kind": kind,
        "state": state,
        "listing_url": "https://finder.test/profile/1",
        "last_seen_at": at,
        "sent_at": at if sent else None,
        "due_at": (T0 + 25 * DAY).isoformat() if sent else None,
        "messages": [message] if sent else [],
    }


def write_old_files(rig: Rig) -> dict[str, str]:
    keys = {"sent": "a" * 16, "queued": "b" * 16, "relisted": "c" * 16}
    threads = [
        old_listing(keys["sent"], "owner", "finder", "listing", "sent"),
        old_listing(keys["queued"], "spouse", "bigdata", "listing", "queued", sent=False),
        old_listing(keys["relisted"], "kid", "smallco", "relisted", "queued", sent=False),
    ]
    path = rig.data / "requests" / f"{HID}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "household_id": HID, "threads": threads}))
    rig.ledger = Ledger(rig.data, HID)
    sp = settings_path(rig.data, HID)
    raw = yaml.safe_load(sp.read_text())
    raw["letter_mode"] = "matched"
    sp.write_text(yaml.safe_dump(raw))
    return keys


async def test_an_old_ledger_and_a_letter_mode_setting_run_through_a_cycle(rig):
    keys = write_old_files(rig)
    rig.turn_on()  # a retired key must not hold or change the gate
    stored = rig.stored()
    assert stored.sending_requested and stored.notes == []
    assert "letter_mode" not in yaml.safe_load(settings_path(rig.data, HID).read_text())

    report = await rig.cycle()
    assert report.sending_enabled is True
    assert 0 < len(rig.transport.sent) <= DAILY_LIMIT
    # nothing went for an old listing or relisted thread
    sent_keys = {t.key for t in rig.ledger.threads() if t.state is ThreadState.SENT}
    assert keys["queued"] not in sent_keys and keys["relisted"] not in sent_keys
    for key in (keys["queued"], keys["relisted"]):
        t = rig.ledger.thread(key)
        assert t.state is ThreadState.QUEUED and t.messages == []
    assert not any(keys[k][:10] in m["subject"] for k in keys for m in rig.transport.sent)
    # the old sent listing thread blocks a direct letter for its pair
    assert rig.ledger.thread(direct_key(HID, "owner", "finder")) is None
    assert rig.ledger.thread(keys["sent"]).state is ThreadState.SENT
    assert len(rig.transport.sent) == len(sent_keys) - 1  # every sent thread but the old one
    # a second day sends what is left without error, and never an old listing letter
    rig.now = T0 + DAY
    await rig.cycle()
    assert direct_key(HID, "owner", "finder") not in {t.key for t in rig.ledger.threads()}
    assert rig.ledger.thread(keys["queued"]).messages == []
    assert rig.ledger.thread(keys["relisted"]).messages == []


async def test_an_old_sent_listing_thread_still_gets_its_reminder(rig):
    keys = write_old_files(rig)
    rig.turn_on()
    rig.now = T0 + 40 * DAY  # past the old thread's due date
    rig.ledger.mark_inbox_read(rig.now)
    result = await rig.letters()
    reminders = [a for a in result.actions if a.letter is LetterKind.REMINDER]
    assert [(a.person_id, a.broker_id) for a in reminders] == [("owner", "finder")]
    assert reminders[0].status is ActionStatus.SENT
    assert [m.kind for m in rig.ledger.thread(keys["sent"]).messages][-1] is LetterKind.REMINDER


async def test_after_a_silent_reminder_a_law_thread_gets_a_final_notice_and_a_minors_closes(rig):
    rig.turn_on()
    await rig.cycle()
    rig.now = T0 + DAY
    await rig.cycle()
    rig.now = T0 + 90 * DAY
    for _ in range(3):  # the daily cap spreads the reminders over days
        rig.ledger.mark_inbox_read(rig.now)
        await rig.letters()
        rig.now += DAY
    assert all(LetterKind.REMINDER in [m.kind for m in t.messages] for t in rig.ledger.threads())
    rig.now += timedelta(days=60)  # the reminders went unanswered for a long time
    for _ in range(4):
        rig.ledger.mark_inbox_read(rig.now)
        await rig.letters()
        rig.now += DAY
    by = {(t.person_id, t.broker_id): t for t in rig.ledger.threads()}
    owner = by[("owner", "finder")]
    assert LetterKind.FINAL_NOTICE in [m.kind for m in owner.messages]
    kid = by[("kid", "finder")]
    assert LetterKind.FINAL_NOTICE not in [m.kind for m in kid.messages]
    assert kid.state is ThreadState.NO_ANSWER
    assert not any(
        "final" in m["subject"].lower() and "Riley" in m["body"] for m in rig.transport.sent
    )
