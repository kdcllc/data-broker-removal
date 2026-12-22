"""Follow-ups and the letters pass (design.md § When a follow-up is due, § Order of work).

``plan`` is a pure function of the ledger's threads, the household and the time: it says
which letters are due, in the order they are sent (due follow-ups, then queued listing
letters, then queued direct letters, each oldest first). ``closures`` says which threads
are over. ``letters_pass`` holds the pass lock, recovers, closes what is over, then
dispatches through the ``Outbox`` until the daily limit, the gate turning off, an
unavailable mailbox, an evidence line that cannot be written or a ledger problem.

Nothing here writes a letter's words: every letter comes from ``dbr.letters``. Output and
evidence hold ids, dates and counts only.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from dbr.evidence import EvidenceLog
from dbr.ledger import (
    ANSWERS,
    Ledger,
    Thread,
    ThreadState,
)
from dbr.letters import ThreadFacts, channel_for, followup_law
from dbr.locks import LockHeld
from dbr.models import (
    ActionStatus,
    Broker,
    BrokerTier,
    Channel,
    Consent,
    Decision,
    Household,
    LetterKind,
    LetterMode,
    Listing,
    MatchResult,
    PersonProfile,
    RemovalAction,
    ReplyDetail,
)

INBOX_MAX_AGE = timedelta(hours=48)
NOTICE_WAIT = timedelta(days=14)
HOLD_CLOSE = timedelta(days=60)
RELISTED_AFTER = timedelta(days=30)
DEFAULT_RESPONSE_DAYS = 30

_ANSWER_FOR = {
    ReplyDetail.ID: LetterKind.ANSWER_ID,
    ReplyDetail.FORM: LetterKind.ANSWER_FORM,
    ReplyDetail.DETAILS: LetterKind.ANSWER_DETAILS,
    ReplyDetail.REFUSED: LetterKind.ANSWER_REFUSED,
}
_DIRECT_TIERS = {BrokerTier.PEOPLE_SEARCH, BrokerTier.LARGEST}


@dataclass(frozen=True)
class Planned:
    """One letter that is due: the thread's key, who and where, and what to send."""

    kind: LetterKind
    key: str
    person_id: str
    broker_id: str
    listing_url: str | None = None


@dataclass(frozen=True)
class Closure:
    key: str
    state: ThreadState


def _effective_hold(t: Thread) -> datetime | None:
    """A hold mark counts only if it is not older than the thread's current send."""
    if t.hold_at is None:
        return None
    if t.sent_at is not None and t.hold_at < t.sent_at:
        return None
    return t.hold_at


def _facts(t: Thread, url: str | None) -> ThreadFacts:
    return ThreadFacts(
        person_id=t.person_id,
        key=t.key,
        first_sent_at=t.sent_at or t.last_seen_at or datetime.min,
        law_state=t.law_state,
        listing_url=url,
    )


def _decide(
    t: Thread,
    household: Household,
    inbox_read_at: datetime | None,
    now: datetime,
) -> Planned | Closure | None:
    """What a thread beyond its first letter is due for now (table in design.md)."""
    if t.in_flight:
        return None
    if t.state in (ThreadState.CONFIRMED, ThreadState.NO_RECORD):
        return _relisted(t, now)
    if t.state is not ThreadState.SENT:
        return None
    fresh = inbox_read_at is not None and now - inbox_read_at <= INBOX_MAX_AGE
    hold = _effective_hold(t)
    ids = (t.person_id, t.broker_id)

    # Our answer to an ask that came.
    if t.pending_answer is not None:
        kind = _ANSWER_FOR[t.pending_answer]
        if t.used(kind):
            return None
        return Planned(kind, t.key, *ids)

    if hold is not None:
        last = max(hold, t.last_reply_at or hold)
        if now - last >= HOLD_CLOSE:
            return Closure(t.key, ThreadState.NO_ANSWER)
        return None

    reminded = t.letter_at(LetterKind.REMINDER)
    answered = t.letter_at(*ANSWERS)
    noticed = t.letter_at(LetterKind.FINAL_NOTICE)
    due = t.due_at or (
        t.sent_at + timedelta(days=t.response_days or DEFAULT_RESPONSE_DAYS) if t.sent_at else None
    )

    if noticed is not None:
        if fresh and now - noticed >= NOTICE_WAIT:
            return Closure(t.key, ThreadState.UNRESOLVED)
        return None

    base = max((x for x in (reminded, answered) if x is not None), default=None)
    second = answered is not None and t.second_ask_at is not None and t.second_ask_at >= answered
    silent = (
        reminded is not None
        and base is not None
        and now - base >= NOTICE_WAIT
        and not (t.ask_at is not None and t.ask_at >= base)
    )
    if (second or silent) and fresh:
        person = _person(household, t.person_id)
        if person is not None and followup_law(household, person, _facts(t, None)) is not None:
            if not t.used(LetterKind.FINAL_NOTICE):
                return Planned(LetterKind.FINAL_NOTICE, t.key, *ids)
            return None
        return Closure(t.key, ThreadState.REFUSED if second else ThreadState.NO_ANSWER)
    if (second or silent) and not fresh:
        return None

    if due is not None and now >= due and fresh and not t.used(LetterKind.REMINDER):
        return Planned(LetterKind.REMINDER, t.key, *ids, listing_url=t.listing_url)
    return None


def _relisted(t: Thread, now: datetime) -> Planned | None:
    if t.rematch_at is None or t.rematch_url is None or t.closed_at is None:
        return None
    if t.rematch_at - t.closed_at < RELISTED_AFTER:
        return None
    if t.used(LetterKind.RELISTED):
        return None
    if t.reopened_at is not None and now - t.reopened_at < timedelta(days=45):
        return None
    return Planned(LetterKind.RELISTED, t.key, t.person_id, t.broker_id, listing_url=t.rematch_url)


def _person(household: Household, person_id: str) -> PersonProfile | None:
    for m in household.members:
        if m.id == person_id:
            return m
    return None


def _may_send(
    t: Thread,
    household: Household,
    brokers: dict[str, Broker],
    mode: LetterMode,
) -> bool:
    """The rechecks before any letter: the person is still in the household and may be
    acted for, the broker is in the catalog, on and has an email channel."""
    person = _person(household, t.person_id)
    broker = brokers.get(t.broker_id)
    if person is None or not person.may_act or broker is None:
        return False
    if channel_for(broker)[0] is not Channel.EMAIL:
        return False
    if t.kind is LetterKind.DIRECT:
        if mode is not LetterMode.DIRECT:
            return False
        if person.consent not in (Consent.SELF, Consent.AGREED):
            return False
        if broker.tier not in _DIRECT_TIERS:
            return False
    return True


def _evaluate(
    threads: Sequence[Thread],
    inbox_read_at: datetime | None,
    household: Household,
    brokers_on: Collection[Broker],
    mode: LetterMode,
    now: datetime,
) -> tuple[list[Planned], list[Closure]]:
    brokers = {b.id: b for b in brokers_on}
    follow: list[Planned] = []
    closures: list[Closure] = []
    listing: list[Planned] = []
    direct: list[Planned] = []
    for t in threads:
        if t.state is ThreadState.QUEUED:
            if not _may_send(t, household, brokers, mode):
                continue
            if t.kind is LetterKind.LISTING:
                if t.listing_url and _listing_key(household, t) == t.key:
                    listing.append(
                        Planned(LetterKind.LISTING, t.key, t.person_id, t.broker_id, t.listing_url)
                    )
            elif t.kind is LetterKind.DIRECT:
                direct.append(Planned(LetterKind.DIRECT, t.key, t.person_id, t.broker_id))
            continue
        decided = _decide(t, household, inbox_read_at, now)
        if isinstance(decided, Closure):
            closures.append(decided)  # a closure needs no letter, so no channel
        elif decided is not None and _may_send(t, household, brokers, mode):
            follow.append(decided)
    return follow + listing + direct, closures


def _listing_key(household: Household, t: Thread) -> str:
    return Listing(
        household_id=household.id,
        person_id=t.person_id,
        broker_id=t.broker_id,
        url=t.listing_url or "",
        name="x",
    ).key


def plan(
    household: Household,
    brokers_on: Collection[Broker],
    mode: LetterMode,
    ledger: Ledger,
    now: datetime,
) -> list[Planned]:
    """The letters due now, in the order they are sent. Reads the ledger, writes nothing."""
    letters, _ = _evaluate(
        ledger.threads(), ledger.inbox_read_at(), household, brokers_on, mode, now
    )
    return letters


def plan_threads(
    threads: Sequence[Thread],
    inbox_read_at: datetime | None,
    household: Household,
    brokers_on: Collection[Broker],
    mode: LetterMode,
    now: datetime,
) -> tuple[list[Planned], list[Closure]]:
    """The pure core of ``plan``, with the threads given: letters due and threads over."""
    return _evaluate(threads, inbox_read_at, household, brokers_on, mode, now)


@dataclass
class PassResult:
    actions: list[RemovalAction] = field(default_factory=list)
    closed: list[Closure] = field(default_factory=list)
    waiting: int = 0  # due letters left for a later day
    notes: list[str] = field(default_factory=list)  # one line each, ids and counts only
    busy: bool = False  # another letters pass held the lock
    failed: bool = False  # an evidence line could not be written: exit code non-zero


def _action(
    planned: Planned,
    household: Household,
    broker: Broker,
    t: Thread,
    requester,
    now: datetime,
) -> RemovalAction:
    if planned.kind is LetterKind.LISTING:
        person = household.member(planned.person_id)
        listing = Listing(
            household_id=household.id,
            person_id=person.id,
            broker_id=broker.id,
            url=planned.listing_url or "",
            name=person.full_name,
        )
        match = MatchResult(
            household_id=household.id,
            person_id=person.id,
            listing=listing,
            score=1.0,
            decision=Decision.FILE,
            decided_by="rules",
        )
        return requester.compose(household, broker, match)
    if planned.kind is LetterKind.DIRECT:
        return requester.compose_direct(household, broker, planned.person_id)
    first = t.sent_at or t.last_seen_at or now
    facts = ThreadFacts(
        person_id=t.person_id,
        key=t.key,
        first_sent_at=first,
        law_state=t.law_state,
        listing_url=planned.listing_url,
    )
    return requester.compose_followup(planned.kind, household, broker, facts, now)


def _response_days(action: RemovalAction, household: Household) -> int:
    if action.law_state is None or action.letter not in (LetterKind.LISTING, LetterKind.DIRECT):
        return DEFAULT_RESPONSE_DAYS
    from dbr.legal import state_law

    law = state_law(household.residence_state, household.member(action.person_id))
    return law.response_days if law else DEFAULT_RESPONSE_DAYS


async def letters_pass(
    *,
    household: Household,
    brokers_on: Collection[Broker],
    mode: LetterMode,
    ledger: Ledger,
    outbox,
    requester,
    now: datetime,
    evidence: EvidenceLog | None = None,
) -> PassResult:
    """One letters pass. Gate off: nothing happens (no lock, no evidence). Raises
    ``LedgerError`` when the ledger cannot be read: nothing is sent then."""
    result = PassResult()
    if not outbox.gate.on():
        return result
    try:
        with ledger.pass_lock():
            await _pass(
                result, household, brokers_on, mode, ledger, outbox, requester, now, evidence
            )
    except LockHeld:
        result.busy = True
        result.notes.append("letters: another letters pass is running; the letters stay queued")
    return result


async def _pass(
    result: PassResult,
    household: Household,
    brokers_on: Collection[Broker],
    mode: LetterMode,
    ledger: Ledger,
    outbox,
    requester,
    now: datetime,
    evidence: EvidenceLog | None,
) -> None:
    ledger.recover(now)
    ledger.drop_stale(now)
    threads = ledger.threads()
    letters, closures = _evaluate(threads, ledger.inbox_read_at(), household, brokers_on, mode, now)
    for c in closures:
        if ledger.close(c.key, c.state, now):
            result.closed.append(c)
            t = next((x for x in threads if x.key == c.key), None)
            if evidence is not None and t is not None:
                try:
                    evidence.write(
                        "thread_closed",
                        person_id=t.person_id,
                        broker_id=t.broker_id,
                        listing_key=c.key,
                        state=str(c.state),
                    )
                except OSError:
                    result.failed = True
    by_key = {t.key: t for t in threads}
    brokers = {b.id: b for b in brokers_on}
    for i, planned in enumerate(letters):
        left = len(letters) - i
        if ledger.remaining_today(now) <= 0:
            result.waiting = left
            result.notes.append(f"letters: daily limit reached; {left} wait for a later day")
            return
        t = by_key[planned.key]
        try:
            action = _action(planned, household, brokers[planned.broker_id], t, requester, now)
        except ValueError:
            continue  # e.g. a final notice whose law no longer applies: not sent
        if action.status is not ActionStatus.HELD or action.channel is not Channel.EMAIL:
            continue
        if action.law_state is None and planned.kind is LetterKind.FINAL_NOTICE:
            continue
        done = await outbox.dispatch(action, response_days=_response_days(action, household))
        result.actions.append(done)
        reason = done.status_reason
        if outbox.evidence_failed:
            result.failed = True
            result.notes.append("letters: an evidence line could not be written; pass ended")
            return
        if outbox.unavailable:
            result.notes.append("letters: the mailbox could not be reached; pass ended")
            return
        if reason.startswith("request ledger"):
            result.notes.append(f"letters: {reason}; pass ended")
            return
        if reason == "daily limit reached":
            result.waiting = left
            result.notes.append(f"letters: daily limit reached; {left} wait for a later day")
            return
        if done.status is ActionStatus.HELD and reason == "sending is off":
            result.notes.append("letters: sending is off; pass ended")
            return
    return
