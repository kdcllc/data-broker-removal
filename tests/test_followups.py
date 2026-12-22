"""The follow-up table (design.md § When a follow-up is due) and the letters pass."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from dbr.agents.request import RequestAgent
from dbr.evidence import EvidenceLog
from dbr.followups import Closure, Planned, letters_pass, plan, plan_threads
from dbr.ledger import Ledger, SendOutcome, ThreadState
from dbr.models import (
    ActionStatus,
    Channel,
    Consent,
    Household,
    LegalBasis,
    LetterKind,
    LetterMode,
    Listing,
    RemovalAction,
    ReplyDetail,
    ReplyKind,
)
from dbr.outbox import Outbox, RecordingTransport

from .conftest import EXAMPLE, FIXTURES

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
KEY = "abcdef0123456789"
URL = "https://spokeo.example.test/p/1"
DAY = timedelta(days=1)


@pytest.fixture
def spokeo(brokers):
    return [b for b in brokers if b.id == "spokeo"]


def law_household(household: Household) -> Household:
    return household.model_copy(update={"residence_state": "VA"})


def action(kind=LetterKind.LISTING, key=KEY, law="VA", url=URL, person="parent-1"):
    return RemovalAction(
        household_id="example-family",
        person_id=person,
        broker_id="spokeo",
        listing_key=key,
        channel=Channel.EMAIL,
        legal_basis=LegalBasis.STATE_PRIVACY_LAW if law else LegalBasis.VOLUNTARY,
        to="privacy@spokeo.example.test",
        subject="s",
        body="b",
        letter=kind,
        listing_url=url,
        law_state=law,
    )


class World:
    """A ledger with one sent thread; helpers add the later events of its life."""

    def __init__(self, tmp_path, law="VA"):
        self.ledger = Ledger(tmp_path, "example-family")
        self.law = law
        self.ledger.queue(LetterKind.LISTING, "parent-1", "spokeo", KEY, URL, T0)
        self.send(LetterKind.LISTING, T0)

    def send(self, kind, at):
        r = self.ledger.reserve(action(kind, law=self.law), at)
        self.ledger.finish(r, SendOutcome.SENT, at)

    def reply(self, kind, detail, at, *, verified=True, decided_by="rules"):
        self._n = getattr(self, "_n", 0) + 1
        return self.ledger.apply_reply(
            "spokeo",
            KEY[:10],
            kind,
            detail,
            f"m{self._n}",
            at,
            verified=verified,
            decided_by=decided_by,
        )

    def read(self, at):
        self.ledger.mark_inbox_read(at)

    def due(self, household, brokers, now):
        return plan(household, brokers, LetterMode.MATCHED, self.ledger, now)

    def kinds(self, household, brokers, now):
        return [p.kind for p in self.due(household, brokers, now)]

    def closures(self, household, brokers, now):
        return plan_threads(
            self.ledger.threads(),
            self.ledger.inbox_read_at(),
            household,
            brokers,
            LetterMode.MATCHED,
            now,
        )[1]


def test_reminder_is_due_on_the_deadline_not_the_day_before(tmp_path, household, spokeo):
    w = World(tmp_path)
    for days, expect in [(29, []), (30, [LetterKind.REMINDER])]:
        now = T0 + days * DAY
        w.read(now - timedelta(hours=1))
        assert w.kinds(household, spokeo, now) == expect


def test_response_days_of_the_thread_fix_the_deadline(tmp_path, household, spokeo):
    w = World(tmp_path)
    t = w.ledger.thread(KEY)
    assert t.due_at == T0 + 30 * DAY
    now = T0 + 45 * DAY
    w.read(now)
    assert w.kinds(household, spokeo, now) == [LetterKind.REMINDER]


def test_a_stale_inbox_read_holds_reminder_and_final_notice(tmp_path, household, spokeo):
    w = World(tmp_path)
    now = T0 + 31 * DAY
    assert w.kinds(household, spokeo, now) == []  # never read
    w.read(now - timedelta(hours=49))
    assert w.kinds(household, spokeo, now) == []
    w.read(now - timedelta(hours=48))
    assert w.kinds(household, spokeo, now) == [LetterKind.REMINDER]


@pytest.mark.parametrize(
    ("detail", "kind"),
    [
        (ReplyDetail.ID, LetterKind.ANSWER_ID),
        (ReplyDetail.FORM, LetterKind.ANSWER_FORM),
        (ReplyDetail.DETAILS, LetterKind.ANSWER_DETAILS),
        (ReplyDetail.REFUSED, LetterKind.ANSWER_REFUSED),
    ],
)
def test_an_ask_gets_the_matching_answer_without_waiting(tmp_path, household, spokeo, detail, kind):
    w = World(tmp_path)
    now = T0 + 3 * DAY
    w.reply(ReplyKind.NEEDS_INFO, detail, now)
    assert w.kinds(household, spokeo, now) == [kind]  # no inbox read needed


def test_an_answer_goes_once(tmp_path, household, spokeo):
    w = World(tmp_path)
    w.reply(ReplyKind.NEEDS_INFO, ReplyDetail.ID, T0 + DAY)
    w.send(LetterKind.ANSWER_ID, T0 + 2 * DAY)
    assert w.kinds(household, spokeo, T0 + 3 * DAY) == []


def _reminded(w, at):
    w.send(LetterKind.REMINDER, at)


def test_final_notice_after_14_days_of_silence_when_a_law_applies(tmp_path, household, spokeo):
    h = law_household(household)
    w = World(tmp_path)
    _reminded(w, T0 + 30 * DAY)
    for days, expect in [(13, []), (14, [LetterKind.FINAL_NOTICE])]:
        now = T0 + (30 + days) * DAY
        w.read(now - timedelta(hours=1))
        assert w.kinds(h, spokeo, now) == expect


def test_no_law_means_silence_closes_no_answer_not_a_notice(tmp_path, household, spokeo):
    w = World(tmp_path, law=None)
    _reminded(w, T0 + 30 * DAY)
    now = T0 + 44 * DAY
    w.read(now)
    assert w.kinds(household, spokeo, now) == []
    assert w.closures(household, spokeo, now) == [Closure(KEY, ThreadState.NO_ANSWER)]
    assert w.closures(household, spokeo, now - DAY) == []


def test_another_ask_after_our_answer_is_a_final_notice_or_refused(tmp_path, household, spokeo):
    h = law_household(household)
    w = World(tmp_path)
    w.reply(ReplyKind.NEEDS_INFO, ReplyDetail.FORM, T0 + DAY)
    w.send(LetterKind.ANSWER_FORM, T0 + 2 * DAY)
    w.reply(ReplyKind.NEEDS_INFO, ReplyDetail.FORM, T0 + 5 * DAY)
    now = T0 + 6 * DAY
    assert w.kinds(h, spokeo, now) == []  # inbox read not yet complete
    w.read(now)
    assert w.kinds(h, spokeo, now) == [LetterKind.FINAL_NOTICE]
    assert w.closures(household, spokeo, now) == [Closure(KEY, ThreadState.REFUSED)]


def test_the_silence_after_our_answer_counts_from_the_answer(tmp_path, household, spokeo):
    h = law_household(household)
    w = World(tmp_path)
    _reminded(w, T0 + 30 * DAY)
    w.reply(ReplyKind.NEEDS_INFO, ReplyDetail.ID, T0 + 35 * DAY)
    w.send(LetterKind.ANSWER_ID, T0 + 36 * DAY)
    now = T0 + 49 * DAY  # 13 days after the answer, 19 after the reminder
    w.read(now)
    assert w.kinds(h, spokeo, now) == []
    now = T0 + 50 * DAY
    w.read(now)
    assert w.kinds(h, spokeo, now) == [LetterKind.FINAL_NOTICE]


def test_final_notice_is_never_repeated_and_ends_unresolved(tmp_path, household, spokeo):
    h = law_household(household)
    w = World(tmp_path)
    _reminded(w, T0 + 30 * DAY)
    w.send(LetterKind.FINAL_NOTICE, T0 + 44 * DAY)
    for days, expect in [(57, []), (58, [Closure(KEY, ThreadState.UNRESOLVED)])]:
        now = T0 + days * DAY
        w.read(now)
        assert w.kinds(h, spokeo, now) == []
        assert w.closures(h, spokeo, now) == expect


def test_a_verified_completion_closes_and_nothing_is_due(tmp_path, household, spokeo):
    w = World(tmp_path)
    w.reply(ReplyKind.CONFIRMED, None, T0 + DAY)
    now = T0 + 40 * DAY
    w.read(now)
    assert w.kinds(household, spokeo, now) == []


def test_an_unverified_completion_holds_reminder_and_final_notice(tmp_path, household, spokeo):
    h = law_household(household)
    w = World(tmp_path)
    w.reply(ReplyKind.UNVERIFIED_CONFIRMED, None, T0 + 10 * DAY, verified=False)
    now = T0 + 31 * DAY
    w.read(now)
    assert w.kinds(h, spokeo, now) == []
    _reminded(w, T0 + 5 * DAY)  # even a reminder sent before it does not free the notice
    now = T0 + 50 * DAY
    w.read(now)
    assert w.kinds(h, spokeo, now) == []
    assert w.closures(h, spokeo, now) == []


def test_the_hold_ends_in_no_answer_after_60_days(tmp_path, household, spokeo):
    w = World(tmp_path)
    w.reply(ReplyKind.UNVERIFIED_CONFIRMED, None, T0 + 2 * DAY, verified=False)
    assert w.closures(household, spokeo, T0 + 61 * DAY) == []
    assert w.closures(household, spokeo, T0 + 62 * DAY) == [Closure(KEY, ThreadState.NO_ANSWER)]


def test_a_verified_reply_the_rules_cannot_read_holds_the_reminder(tmp_path, household, spokeo):
    w = World(tmp_path)
    w.reply(ReplyKind.UNKNOWN, None, T0 + 10 * DAY)
    now = T0 + 31 * DAY
    w.read(now)
    assert w.kinds(household, spokeo, now) == []
    assert w.ledger.thread(KEY).hold_at is not None


def test_a_hold_older_than_the_current_send_is_ignored(tmp_path, household, spokeo):
    w = World(tmp_path)
    w.reply(ReplyKind.UNKNOWN, None, T0 + DAY)
    # the thread is sent again (a reopening): the old mark no longer counts
    t = w.ledger.thread(KEY)
    old = t.model_copy(update={"sent_at": T0 + 20 * DAY, "due_at": T0 + 50 * DAY})
    out = plan_threads([old], T0 + 60 * DAY, household, spokeo, LetterMode.MATCHED, T0 + 60 * DAY)
    assert [p.kind for p in out[0]] == [LetterKind.REMINDER]


def _closed(w, state, at):
    assert w.ledger.close(KEY, state, at)


@pytest.mark.parametrize("state", [ThreadState.CONFIRMED, ThreadState.NO_RECORD])
def test_relisted_needs_a_match_30_days_after_closing(tmp_path, household, spokeo, state):
    w = World(tmp_path)
    _closed(w, state, T0 + 10 * DAY)
    now = T0 + 100 * DAY
    w.ledger.queue(LetterKind.LISTING, "parent-1", "spokeo", KEY, URL, T0 + 39 * DAY)
    assert w.kinds(household, spokeo, now) == []  # 29 days after it closed
    w.ledger.queue(LetterKind.LISTING, "parent-1", "spokeo", KEY, URL, T0 + 40 * DAY)
    assert w.kinds(household, spokeo, now) == [LetterKind.RELISTED]


def test_relisted_goes_once_per_45_days(tmp_path, household, spokeo):
    w = World(tmp_path)
    _closed(w, ThreadState.CONFIRMED, T0 + 10 * DAY)
    w.ledger.queue(LetterKind.LISTING, "parent-1", "spokeo", KEY, URL, T0 + 50 * DAY)
    w.send(LetterKind.RELISTED, T0 + 51 * DAY)
    assert w.ledger.thread(KEY).state is ThreadState.SENT  # reopened
    assert w.kinds(household, spokeo, T0 + 52 * DAY) == []


def test_a_thread_waits_when_its_broker_lost_the_email_channel(tmp_path, household, brokers):
    w = World(tmp_path)
    w.reply(ReplyKind.NEEDS_INFO, ReplyDetail.ID, T0 + DAY)
    form_only = [
        b.model_copy(update={"privacy_email": None, "opt_out_url": "https://x.test/o"})
        for b in brokers
        if b.id == "spokeo"
    ]
    assert w.kinds(household, form_only, T0 + 2 * DAY) == []


def test_follow_ups_need_the_person_to_still_be_acted_for(tmp_path, household, spokeo):
    w = World(tmp_path)
    w.reply(ReplyKind.NEEDS_INFO, ReplyDetail.ID, T0 + DAY)
    members = [
        m.model_copy(update={"consent": Consent.NONE}) if m.id == "parent-1" else m
        for m in household.members
    ]
    out = household.model_copy(update={"members": members})
    assert w.kinds(out, spokeo, T0 + 2 * DAY) == []


def test_order_follow_ups_then_listing_then_direct(tmp_path, household, spokeo):
    w = World(tmp_path)
    key2 = Listing(
        household_id="example-family", person_id="parent-2", broker_id="spokeo", url=URL, name="x"
    ).key
    w.ledger.queue(LetterKind.LISTING, "parent-2", "spokeo", key2, URL, T0)
    w.ledger.queue(LetterKind.DIRECT, "parent-1", "spokeo", "d" * 16, None, T0)  # ignored: listing
    w.reply(ReplyKind.NEEDS_INFO, ReplyDetail.ID, T0 + DAY)
    got = w.due(household, spokeo, T0 + 2 * DAY)
    assert [(p.kind, p.person_id) for p in got] == [
        (LetterKind.ANSWER_ID, "parent-1"),
        (LetterKind.LISTING, "parent-2"),
    ]


def test_a_queued_listing_is_not_planned_without_its_page_or_when_the_key_differs(
    tmp_path, household, spokeo
):
    ledger = Ledger(tmp_path, "example-family")
    ledger.queue(LetterKind.LISTING, "parent-1", "spokeo", KEY, URL, T0)  # key does not match
    assert plan(household, spokeo, LetterMode.MATCHED, ledger, T0) == []


# --- the pass ----------------------------------------------------------------------------


def _pass_world(tmp_path, household, spokeo, *, n=1, mode=LetterMode.MATCHED, on=True):
    ledger = Ledger(tmp_path, household.id)
    transport = RecordingTransport()
    outbox = Outbox(
        sending_enabled=on,
        evidence=EvidenceLog(tmp_path, household.id),
        email=transport,
        ledger=ledger,
        clock=lambda: T0,
    )
    for i in range(n):
        url = f"https://spokeo.example.test/p/{i}"
        key = Listing(
            household_id=household.id, person_id="parent-1", broker_id="spokeo", url=url, name="x"
        ).key
        ledger.queue(LetterKind.LISTING, "parent-1", "spokeo", key, url, T0)
    return ledger, outbox, transport


async def _run_pass(ledger, outbox, household, spokeo, now=T0, mode=LetterMode.MATCHED):
    return await letters_pass(
        household=household,
        brokers_on=spokeo,
        mode=mode,
        ledger=ledger,
        outbox=outbox,
        requester=RequestAgent(),
        now=now,
    )


async def test_the_pass_sends_the_daily_limit_and_counts_the_rest(tmp_path, household, spokeo):
    ledger, outbox, transport = _pass_world(tmp_path, household, spokeo, n=12)
    result = await _run_pass(ledger, outbox, household, spokeo)
    assert len(transport.sent) == 10
    assert result.waiting == 2 and any("daily limit" in n for n in result.notes)
    outbox.clock = lambda: T0 + DAY
    again = await _run_pass(ledger, outbox, household, spokeo, now=T0 + DAY)
    assert again.waiting == 0 and len(transport.sent) == 12
    assert [a.status for a in again.actions] == [ActionStatus.SENT] * 2


async def test_the_pass_does_nothing_with_the_gate_off(tmp_path, household, spokeo):
    ledger, outbox, transport = _pass_world(tmp_path, household, spokeo, on=False)
    result = await _run_pass(ledger, outbox, household, spokeo)
    assert result.actions == [] and transport.sent == []
    assert not (tmp_path / "evidence").exists() or not EvidenceLog(tmp_path, household.id).read()


async def test_a_held_pass_lock_leaves_the_letters_queued(tmp_path, household, spokeo):
    ledger, outbox, transport = _pass_world(tmp_path, household, spokeo)
    with ledger.pass_lock():
        result = await _run_pass(ledger, outbox, household, spokeo)
    assert result.busy and transport.sent == []
    assert ledger.threads()[0].state is ThreadState.QUEUED


async def test_the_pass_ends_when_the_mailbox_is_unavailable(tmp_path, household, spokeo):
    from dbr.mail import MailboxUnavailable

    ledger, outbox, transport = _pass_world(tmp_path, household, spokeo, n=3)

    async def down(**kw):
        raise MailboxUnavailable("down")

    transport.send = down
    result = await _run_pass(ledger, outbox, household, spokeo)
    assert len(result.actions) == 1 and any("mailbox" in n for n in result.notes)
    assert all(t.state is ThreadState.QUEUED for t in ledger.threads())  # released


async def test_the_pass_ends_and_fails_when_evidence_cannot_be_written(tmp_path, household, spokeo):
    ledger, outbox, transport = _pass_world(tmp_path, household, spokeo, n=3)

    class Broken:
        def write(self, *a, **k):
            raise OSError("full")

    outbox.evidence = Broken()
    result = await _run_pass(ledger, outbox, household, spokeo)
    assert result.failed and transport.sent == [] and len(result.actions) == 1


@pytest.mark.parametrize("case", ["consent", "broker_off", "mode", "channel"])
async def test_each_recheck_stops_a_queued_letter(tmp_path, household, spokeo, case):
    mode = LetterMode.MATCHED
    ledger, outbox, transport = _pass_world(tmp_path, household, spokeo)
    brokers = spokeo
    hh = household
    if case == "consent":
        members = [
            m.model_copy(update={"consent": Consent.NONE}) if m.id == "parent-1" else m
            for m in household.members
        ]
        hh = household.model_copy(update={"members": members})
    elif case == "broker_off":
        brokers = []
    elif case == "channel":
        brokers = [spokeo[0].model_copy(update={"privacy_email": None})]
    else:
        # a direct letter queued, then the mode switched back to matched
        ledger = Ledger(tmp_path / "d", household.id)
        outbox.ledger = ledger
        ledger.queue(LetterKind.DIRECT, "parent-1", "spokeo", "d" * 16, None, T0)
    result = await letters_pass(
        household=hh,
        brokers_on=brokers,
        mode=mode,
        ledger=ledger,
        outbox=outbox,
        requester=RequestAgent(),
        now=T0,
    )
    assert result.actions == [] and transport.sent == []


async def test_a_direct_letter_goes_only_in_mode_direct(tmp_path, household, spokeo):
    ledger = Ledger(tmp_path, household.id)
    transport = RecordingTransport()
    outbox = Outbox(
        sending_enabled=True,
        evidence=EvidenceLog(tmp_path, household.id),
        email=transport,
        ledger=ledger,
        clock=lambda: T0,
    )
    ledger.queue(LetterKind.DIRECT, "parent-1", "spokeo", "d" * 16, None, T0)
    off = await _run_pass(ledger, outbox, household, spokeo, mode=LetterMode.MATCHED)
    assert off.actions == []
    on = await _run_pass(ledger, outbox, household, spokeo, mode=LetterMode.DIRECT)
    assert [a.letter for a in on.actions] == [LetterKind.DIRECT] and len(transport.sent) == 1


async def test_the_pass_closes_threads_that_are_over(tmp_path, household, spokeo):
    w = World(tmp_path, law=None)
    _reminded(w, T0 + 30 * DAY)
    now = T0 + 45 * DAY
    w.read(now)
    outbox = Outbox(
        sending_enabled=True,
        evidence=EvidenceLog(tmp_path, household.id),
        email=RecordingTransport(),
        ledger=w.ledger,
        clock=lambda: now,
    )
    result = await _run_pass(w.ledger, outbox, household, spokeo, now=now)
    assert result.closed == [Closure(KEY, ThreadState.NO_ANSWER)]
    assert w.ledger.thread(KEY).state is ThreadState.NO_ANSWER


def test_planned_is_plain_data():
    p = Planned(LetterKind.REMINDER, KEY, "parent-1", "spokeo")
    assert p.listing_url is None
    assert EXAMPLE.exists() and FIXTURES.exists()


async def test_25_letters_take_three_days_and_a_due_reminder_goes_first(
    tmp_path, household, spokeo
):
    w = World(tmp_path)
    for i in range(25):
        url = f"https://spokeo.example.test/q/{i}"
        key = Listing(
            household_id=household.id, person_id="parent-2", broker_id="spokeo", url=url, name="x"
        ).key
        w.ledger.queue(LetterKind.LISTING, "parent-2", "spokeo", key, url, T0 + 30 * DAY)
    now = T0 + 30 * DAY
    w.read(now)
    transport = RecordingTransport()
    outbox = Outbox(
        sending_enabled=True,
        evidence=EvidenceLog(tmp_path, household.id),
        email=transport,
        ledger=w.ledger,
        clock=lambda: now,
    )
    first = await _run_pass(w.ledger, outbox, household, spokeo, now=now)
    assert first.actions[0].letter is LetterKind.REMINDER  # before every first letter
    sent = [len(transport.sent)]
    for day in (1, 2):
        outbox.clock = lambda d=day: now + d * DAY
        await _run_pass(w.ledger, outbox, household, spokeo, now=now + day * DAY)
        sent.append(len(transport.sent))
    assert sent == [10, 20, 26]  # 1 reminder + 25 letters over three days
