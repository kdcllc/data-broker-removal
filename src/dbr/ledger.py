"""The request ledger: the durable record of every request thread (design.md § Thread).

It holds what was sent, what is due and what may never be sent again. File
``<data dir>/requests/<household id>.json`` (mode 0600, atomic replace, fsync), lock file
beside it (``dbr.locks.exclusive``). It holds ids, enums, dates, counts and the listing's
page address while a thread is open: never a name, email or phone. Time is always passed
in as ``now`` (timezone-aware). Nothing here sends anything or imports agent, mail or web
code.

Public interface (``L`` is a ``Ledger``; every change is one locked read-change-write;
``threads`` and ``thread`` and ``inbox_read_at`` take no lock and write nothing)::

    Ledger(data_dir: Path, household_id: str)
    L.threads() -> list[Thread]                    oldest first (insertion order)
    L.thread(key: str) -> Thread | None
    L.inbox_read_at() -> datetime | None
    L.queue(kind: LetterKind, person_id, broker_id, key: str,
            listing_url: str | None, now) -> QueueResult
    L.settle_queue(person_id, broker_id, outcome: SearchStatus,
                   filed_keys: Collection[str]) -> list[str]     dropped keys
    L.keep_queued(person_id, broker_id, now) -> int  refresh last_seen_at of queued threads
    L.drop_stale(now) -> list[str]                 queued threads unseen for 45 days
    L.reserve(action: RemovalAction, now, *, response_days: int = 30)
        -> Reservation | Refusal                   Refusal.reason: RefusalReason
    L.finish(reservation: Reservation, outcome: SendOutcome | str, now) -> Thread | None
    L.release(reservation: Reservation) -> None    transport never called
    L.recover(now) -> list[str]                    keys of threads turned uncertain
    L.pass_lock() -> ContextManager[None]          letters-pass lock (wait=0, keep_fresh)
    L.apply_reply(broker_id, ref, kind: ReplyKind, detail: ReplyDetail | None,
                  message_key: str, now, *, verified: bool, decided_by: str)
        -> ReplyEffect
    L.close(key, state: ThreadState, now) -> bool
    L.mark_inbox_read(now) -> None
    L.sent_today(now) -> int                       reserved messages in the UTC day
    L.remaining_today(now) -> int                  DAILY_LIMIT - sent_today, at least 0

``Thread`` (pydantic) fields: key, person_id, broker_id, kind (listing | direct), state
(``ThreadState``), listing_url, last_seen_at, legal_basis, law_state, response_days,
sent_at, due_at (fixed at send time), closed_at, epoch (bumped by each reopening),
reopened_at, rematch_url, rematch_at, pending_answer (a ``ReplyDetail`` to answer),
ask_at, second_ask_at (another ask after our answer), hold_at (the mark an unverified or
model-decided mail may leave: it can only hold letters back), last_reply_at, reply_keys
and messages (``Message``: id, kind, epoch, reserved_at, status, done_at, response_days).
Helpers: ``used(kind)`` (a follow-up kind, an answer kind counts any answer, is in
flight, sent, uncertain or failed three times in this epoch), ``letter_at(*kinds)`` (when
the latest used message of those kinds was done) and ``in_flight``.

Dropped threads: a queued thread removed by ``queue``, ``settle_queue``, ``drop_stale``,
``reserve`` or ``release`` keeps its messages in the file's ``dropped`` record (per key).
They still count in ``sent_today`` and come back, tries included, when the key is queued
again. Proof of sending: a verified reply of any kind except suspicious, unrelated or
unverified-completion (an auto-reply included) turns an ``uncertain`` or still ``sending``
thread into ``sent``, keeping an id/form/details/refused ask it carries; a later ``finish``
then changes nothing. An unverified reply proves nothing: only ``unverified_confirmed`` sets
``hold_at``, any other kind is only recorded, whatever the thread's state.
``close`` clears ``rematch_url`` and ``rematch_at``.

Rebuild: when the file is missing, every thread is rebuilt in memory from the evidence log
(``outbox_reserved``, ``outbox`` and ``inbox`` lines; an ``outbox`` line with no reserved
line still makes its thread, and a reserved line with no outcome is uncertain before the next
``inbox`` line is replayed; if its ``outbox`` line comes after all, the thread is put back as
it was in flight, with the replies since, and settled) and persisted by the next change. A
line that cannot be read raises ``LedgerError``; so does an unreadable file, one of
another household or of an unknown version (the message never holds a value).
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Collection
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from dbr.evidence import EvidenceLog
from dbr.locks import exclusive
from dbr.models import (
    FIRST_LETTERS,
    LegalBasis,
    LetterKind,
    RemovalAction,
    ReplyDetail,
    ReplyKind,
    SearchStatus,
)

VERSION = 1
DAILY_LIMIT = 10
MAX_TRIES = 3
STALE_DAYS = 45
RELISTED_GAP_DAYS = 45
DEFAULT_RESPONSE_DAYS = 30
MAX_REPLY_KEYS = 500

ANSWERS: frozenset[LetterKind] = frozenset(
    {
        LetterKind.ANSWER_ID,
        LetterKind.ANSWER_FORM,
        LetterKind.ANSWER_DETAILS,
        LetterKind.ANSWER_REFUSED,
    }
)
_HOLDS_WITHOUT_DETAIL = {
    ReplyKind.NEEDS_INFO,
    ReplyKind.REJECTED,
    ReplyKind.NEEDS_CONFIRMATION,
}
_ASKS = {
    ReplyDetail.ID,
    ReplyDetail.FORM,
    ReplyDetail.DETAILS,
    ReplyDetail.REFUSED,
}
# A reply of these kinds proves nothing about the request having gone.
_NO_PROOF = {
    ReplyKind.SUSPICIOUS,
    ReplyKind.UNRELATED,
    ReplyKind.UNVERIFIED_CONFIRMED,
}


class LedgerError(RuntimeError):
    """The ledger or the evidence it rebuilds from cannot be read. The message holds no
    value from the file. Nothing is sent while it stands."""


class ThreadState(StrEnum):
    QUEUED = "queued"
    SENDING = "sending"
    SENT = "sent"
    UNCERTAIN = "uncertain"
    FAILED = "failed"
    CONFIRMED = "confirmed"
    NO_RECORD = "no_record"
    NO_ANSWER = "no_answer"
    REFUSED = "refused"
    UNRESOLVED = "unresolved"


CLOSED_STATES: frozenset[ThreadState] = frozenset(
    {
        ThreadState.CONFIRMED,
        ThreadState.NO_RECORD,
        ThreadState.NO_ANSWER,
        ThreadState.REFUSED,
        ThreadState.UNRESOLVED,
    }
)
_WENT = CLOSED_STATES | {ThreadState.SENT, ThreadState.UNCERTAIN}


class MessageStatus(StrEnum):
    SENDING = "sending"
    SENT = "sent"
    UNCERTAIN = "uncertain"
    FAILED = "failed"  # a certain failure: one counted try


class SendOutcome(StrEnum):
    SENT = "sent"
    NOT_SENT = "not_sent"
    UNCERTAIN = "uncertain"


class RefusalReason(StrEnum):
    ALREADY_SENT = "already_sent"
    DAILY_LIMIT = "daily_limit"
    NOT_OPEN = "not_open"


class QueueResult(StrEnum):
    QUEUED = "queued"  # added or refreshed
    REMATCHED = "rematched"  # recorded as a re-match on a thread beyond queued
    IGNORED = "ignored"  # a queued direct letter the pair's listing thread makes moot


class ReplyEffect(StrEnum):
    IGNORED = "ignored"  # not a thread of ours that went
    REPLAYED = "replayed"  # this message was seen already
    RECORDED = "recorded"  # only that a reply came
    HELD = "held"  # only the hold mark
    CLOSED = "closed"
    ASKED = "asked"  # a pending answer, or a second ask


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Message(_Model):
    id: str
    kind: LetterKind
    epoch: int = 0
    reserved_at: AwareDatetime
    status: MessageStatus = MessageStatus.SENDING
    done_at: AwareDatetime | None = None
    response_days: int = DEFAULT_RESPONSE_DAYS


class Thread(_Model):
    key: str
    person_id: str
    broker_id: str
    kind: LetterKind
    state: ThreadState = ThreadState.QUEUED
    listing_url: str | None = None
    last_seen_at: AwareDatetime | None = None
    legal_basis: LegalBasis | None = None
    law_state: str | None = None
    response_days: int | None = None
    sent_at: AwareDatetime | None = None
    due_at: AwareDatetime | None = None
    closed_at: AwareDatetime | None = None
    epoch: int = 0
    reopened_at: AwareDatetime | None = None
    rematch_url: str | None = None
    rematch_at: AwareDatetime | None = None
    pending_answer: ReplyDetail | None = None
    ask_at: AwareDatetime | None = None
    second_ask_at: AwareDatetime | None = None
    hold_at: AwareDatetime | None = None
    last_reply_at: AwareDatetime | None = None
    reply_keys: list[str] = Field(default_factory=list)
    messages: list[Message] = Field(default_factory=list)

    @property
    def in_flight(self) -> bool:
        return any(m.status is MessageStatus.SENDING for m in self.messages)

    def _current(self, kind: LetterKind) -> list[Message]:
        kinds = ANSWERS if kind in ANSWERS else {kind}
        return [m for m in self.messages if m.epoch == self.epoch and m.kind in kinds]

    def tries(self, kind: LetterKind) -> int:
        """Certain failures of this kind (an answer kind counts any answer)."""
        return sum(1 for m in self._current(kind) if m.status is MessageStatus.FAILED)

    def used(self, kind: LetterKind) -> bool:
        cur = self._current(kind)
        if any(m.status is not MessageStatus.FAILED for m in cur):
            return True
        return self.tries(kind) >= MAX_TRIES

    def letter_at(self, *kinds: LetterKind) -> datetime | None:
        """When the latest used message of these kinds (this epoch) was done."""
        times = [
            m.done_at or m.reserved_at
            for m in self.messages
            if m.epoch == self.epoch
            and m.kind in kinds
            and (
                m.status in (MessageStatus.SENT, MessageStatus.UNCERTAIN)
                or (m.status is MessageStatus.FAILED and self.tries(m.kind) >= MAX_TRIES)
            )
        ]
        return max(times) if times else None


class _Doc(_Model):
    version: int
    household_id: str
    inbox_read_at: AwareDatetime | None = None
    threads: list[Thread] = Field(default_factory=list)
    # Messages of queued threads that were dropped: they still count against the day's
    # quota and the key's tries, and come back when the key is queued again.
    dropped: dict[str, list[Message]] = Field(default_factory=dict)


class _State:
    def __init__(self, household_id: str) -> None:
        self.household_id = household_id
        self.inbox_read_at: datetime | None = None
        self.threads: dict[str, Thread] = {}
        self.dropped: dict[str, list[Message]] = {}
        # Rebuild only: threads as they were before an unsettled message was taken for
        # uncertain, with the replies since. A late outbox line settles this copy.
        self.in_flight: dict[str, Thread] = {}

    def doc(self) -> _Doc:
        return _Doc(
            version=VERSION,
            household_id=self.household_id,
            inbox_read_at=self.inbox_read_at,
            threads=list(self.threads.values()),
            dropped=self.dropped,
        )

    def pair(self, person_id: str, broker_id: str, kind: LetterKind) -> list[Thread]:
        return [
            t
            for t in self.threads.values()
            if t.person_id == person_id and t.broker_id == broker_id and t.kind is kind
        ]


@dataclass(frozen=True)
class Reservation:
    key: str
    message_id: str
    person_id: str
    broker_id: str
    kind: LetterKind
    reserved_at: datetime
    response_days: int
    created: bool  # the thread did not exist before this reservation


@dataclass(frozen=True)
class Refusal:
    reason: RefusalReason


def _utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ValueError("time must be timezone-aware")
    return now.astimezone(UTC)


def _day_start(now: datetime) -> datetime:
    return _utc(now).replace(hour=0, minute=0, second=0, microsecond=0)


def _count_today(state: _State, now: datetime) -> int:
    # A timestamp in the future is never before today's start: it never frees quota.
    start = _day_start(now)
    msgs = [m for t in state.threads.values() for m in t.messages]
    msgs += [m for ms in state.dropped.values() for m in ms]
    return sum(1 for m in msgs if m.reserved_at >= start)


def _delete(state: _State, key: str) -> None:
    """Remove a queued thread; its messages stay on record (quota, tries)."""
    t = state.threads.pop(key)
    if t.messages:
        state.dropped[key] = list(t.messages)


def _new_thread(state: _State, **fields: Any) -> Thread:
    t = Thread(**fields)
    t.messages = state.dropped.pop(t.key, [])
    state.threads[t.key] = t
    return t


def _next_id(t: Thread) -> str:
    nums = [int(m.id[1:]) for m in t.messages if m.id[1:].isdigit()]
    return f"m{max(nums, default=0) + 1}"


def _open_message(t: Thread, kind: LetterKind, at: datetime, days: int) -> Message:
    msg = Message(id=_next_id(t), kind=kind, epoch=t.epoch, reserved_at=at, response_days=days)
    t.messages.append(msg)
    return msg


def _reopen(t: Thread, at: datetime, days: int) -> None:
    t.state = ThreadState.SENT
    t.sent_at = at
    t.response_days = days
    t.due_at = at + timedelta(days=days)
    t.epoch += 1
    t.reopened_at = at
    t.listing_url = t.rematch_url or t.listing_url
    t.rematch_url = None
    t.rematch_at = None
    t.closed_at = None
    t.pending_answer = None
    t.ask_at = None
    t.second_ask_at = None
    t.hold_at = None


def _close(t: Thread, state: ThreadState, now: datetime) -> None:
    t.state = state
    t.closed_at = now
    t.listing_url = None
    t.rematch_url = None
    t.rematch_at = None
    t.pending_answer = None


def _prove(t: Thread) -> None:
    """A thread that was uncertain or still sending, proven to have gone."""
    live = (MessageStatus.UNCERTAIN, MessageStatus.SENDING)
    first = [m for m in t.messages if m.kind in FIRST_LETTERS and m.status in live]
    relisted = [
        m
        for m in t.messages
        if m.kind is LetterKind.RELISTED and m.status is MessageStatus.UNCERTAIN
    ]
    msg = first[-1] if first else (relisted[-1] if relisted else None)
    if msg is None:
        t.state = ThreadState.SENT
        return
    msg.status = MessageStatus.SENT
    msg.done_at = msg.reserved_at
    if msg.kind is LetterKind.RELISTED:
        _reopen(t, msg.reserved_at, msg.response_days)
    else:
        t.state = ThreadState.SENT
        t.sent_at = msg.reserved_at
        t.due_at = msg.reserved_at + timedelta(days=msg.response_days)


def _finish(
    state: _State, key: str, message_id: str, outcome: SendOutcome, now: datetime
) -> Thread | None:
    t = state.threads.get(key)
    msg = next((m for m in t.messages if m.id == message_id), None) if t else None
    if t is None or msg is None or msg.status is not MessageStatus.SENDING:
        return t  # recovered or already settled: left as it is
    msg.done_at = now
    first = msg.kind in FIRST_LETTERS
    if outcome is SendOutcome.SENT:
        msg.status = MessageStatus.SENT
        if first:
            t.state = ThreadState.SENT
            t.sent_at = now
            t.due_at = now + timedelta(days=msg.response_days)
        elif msg.kind is LetterKind.RELISTED:
            _reopen(t, now, msg.response_days)
    elif outcome is SendOutcome.UNCERTAIN:
        msg.status = MessageStatus.UNCERTAIN
        if first or msg.kind is LetterKind.RELISTED:
            t.state = ThreadState.UNCERTAIN
    else:
        msg.status = MessageStatus.FAILED
        if first:
            t.state = ThreadState.FAILED if t.tries(msg.kind) >= MAX_TRIES else ThreadState.QUEUED
    if msg.kind in ANSWERS and t.used(msg.kind):
        t.pending_answer = None
    return t


def _release(state: _State, key: str, message_id: str, *, delete_thread: bool) -> None:
    t = state.threads.get(key)
    msg = next((m for m in t.messages if m.id == message_id), None) if t else None
    if t is None or msg is None or msg.status is not MessageStatus.SENDING:
        return
    t.messages.remove(msg)
    if msg.kind in FIRST_LETTERS:
        if delete_thread:
            _delete(state, key)
        else:
            t.state = ThreadState.QUEUED


def _recover(state: _State) -> list[str]:
    turned = []
    for t in state.threads.values():
        hit = False
        for m in t.messages:
            if m.status is MessageStatus.SENDING:
                m.status = MessageStatus.UNCERTAIN
                hit = True
                if m.kind in ANSWERS:
                    t.pending_answer = None
                if m.kind in FIRST_LETTERS or m.kind is LetterKind.RELISTED:
                    t.state = ThreadState.UNCERTAIN
        if hit or t.state is ThreadState.SENDING:
            if t.state is ThreadState.SENDING:
                t.state = ThreadState.UNCERTAIN
            turned.append(t.key)
    return turned


def _reply(
    state: _State,
    broker_id: str,
    ref: str | None,
    kind: ReplyKind,
    detail: ReplyDetail | None,
    message_key: str,
    now: datetime,
    *,
    verified: bool,
    decided_by: str,
) -> ReplyEffect:
    if not ref or not broker_id:
        return ReplyEffect.IGNORED
    ref = ref.lower()
    t = next(
        (
            x
            for x in state.threads.values()
            if x.broker_id == broker_id
            and x.key[:10].lower() == ref
            and x.state in _WENT | {ThreadState.SENDING}
        ),
        None,
    )
    if t is None:
        return ReplyEffect.IGNORED
    if message_key in t.reply_keys:
        return ReplyEffect.REPLAYED
    t.reply_keys.append(message_key)
    del t.reply_keys[:-MAX_REPLY_KEYS]
    t.last_reply_at = now
    if (
        verified
        and kind not in _NO_PROOF
        and t.state in (ThreadState.UNCERTAIN, ThreadState.SENDING)
    ):
        _prove(t)
    if kind is ReplyKind.UNVERIFIED_CONFIRMED:
        t.hold_at = now
        return ReplyEffect.HELD
    if not verified:
        return ReplyEffect.RECORDED
    if decided_by != "rules" or kind is ReplyKind.UNKNOWN:
        if kind is ReplyKind.AUTO_REPLY:
            return ReplyEffect.RECORDED
        t.hold_at = now
        return ReplyEffect.HELD
    if t.state is not ThreadState.SENT:
        return ReplyEffect.RECORDED
    if kind is ReplyKind.CONFIRMED:
        _close(t, ThreadState.CONFIRMED, now)
        return ReplyEffect.CLOSED
    if detail is ReplyDetail.NO_RECORD:
        _close(t, ThreadState.NO_RECORD, now)
        return ReplyEffect.CLOSED
    if detail in _ASKS:
        t.hold_at = None
        t.ask_at = now
        if any(t.used(k) for k in ANSWERS):
            t.second_ask_at = now
        else:
            t.pending_answer = detail
        return ReplyEffect.ASKED
    if detail is None and kind in _HOLDS_WITHOUT_DETAIL:
        t.hold_at = now
        return ReplyEffect.HELD
    return ReplyEffect.RECORDED


class Ledger:
    def __init__(self, data_dir: Path, household_id: str) -> None:
        self.household_id = household_id
        self.path = data_dir / "requests" / f"{household_id}.json"
        self._lock_path = self.path.with_suffix(".lock")
        self._pass_path = self.path.with_suffix(".pass.lock")
        self._evidence = EvidenceLog(data_dir, household_id)

    # reading

    def threads(self) -> list[Thread]:
        return list(self._load().threads.values())

    def thread(self, key: str) -> Thread | None:
        return self._load().threads.get(key)

    def inbox_read_at(self) -> datetime | None:
        return self._load().inbox_read_at

    def sent_today(self, now: datetime) -> int:
        return _count_today(self._load(), now)

    def remaining_today(self, now: datetime) -> int:
        return max(0, DAILY_LIMIT - self.sent_today(now))

    def pass_lock(self) -> AbstractContextManager[None]:
        return exclusive(self._pass_path, wait=0, keep_fresh=True)

    # changes

    def queue(
        self,
        kind: LetterKind,
        person_id: str,
        broker_id: str,
        key: str,
        listing_url: str | None,
        now: datetime,
    ) -> QueueResult:
        if kind not in FIRST_LETTERS:
            raise ValueError("only a first letter is queued")
        now = _utc(now)

        def go(st: _State) -> QueueResult:
            direct = st.pair(person_id, broker_id, LetterKind.DIRECT)
            listings = st.pair(person_id, broker_id, LetterKind.LISTING)
            if kind is LetterKind.LISTING:
                absorbing = next(
                    (t for t in direct if t.state not in (ThreadState.QUEUED, ThreadState.FAILED)),
                    None,
                )
                if absorbing is not None:
                    if listing_url:
                        absorbing.rematch_url = listing_url
                        absorbing.rematch_at = now
                    return QueueResult.REMATCHED
                for t in direct:
                    if t.state is ThreadState.QUEUED:
                        _delete(st, t.key)
            else:
                if any(t.state is not ThreadState.FAILED for t in listings):
                    for t in direct:
                        if t.state is ThreadState.QUEUED:
                            _delete(st, t.key)
                    return QueueResult.IGNORED
            t = st.threads.get(key)
            if t is None:
                _new_thread(
                    st,
                    key=key,
                    person_id=person_id,
                    broker_id=broker_id,
                    kind=kind,
                    listing_url=listing_url,
                    last_seen_at=now,
                )
                return QueueResult.QUEUED
            if t.state is ThreadState.QUEUED:
                t.listing_url = listing_url or t.listing_url
                t.last_seen_at = now
                return QueueResult.QUEUED
            if listing_url:
                t.rematch_url = listing_url
                t.rematch_at = now
            return QueueResult.REMATCHED

        return self._change(go)

    def settle_queue(
        self,
        person_id: str,
        broker_id: str,
        outcome: SearchStatus,
        filed_keys: Collection[str],
    ) -> list[str]:
        if outcome not in (SearchStatus.FOUND, SearchStatus.NONE):
            return []

        def go(st: _State) -> list[str]:
            gone = [
                t.key
                for t in st.threads.values()
                if t.person_id == person_id
                and t.broker_id == broker_id
                and t.state is ThreadState.QUEUED
                and (
                    (t.kind is LetterKind.LISTING and t.key not in filed_keys)
                    or (t.kind is LetterKind.DIRECT and outcome is SearchStatus.FOUND)
                )
            ]
            for key in gone:
                _delete(st, key)
            return gone

        return self._change(go)

    def keep_queued(self, person_id: str, broker_id: str, now: datetime) -> int:
        now = _utc(now)

        def go(st: _State) -> int:
            n = 0
            for t in st.threads.values():
                if (
                    t.person_id == person_id
                    and t.broker_id == broker_id
                    and t.state is ThreadState.QUEUED
                ):
                    t.last_seen_at = now
                    n += 1
            return n

        return self._change(go)

    def drop_stale(self, now: datetime) -> list[str]:
        now = _utc(now)
        limit = timedelta(days=STALE_DAYS)

        def go(st: _State) -> list[str]:
            gone = []
            for t in list(st.threads.values()):
                if t.state is not ThreadState.QUEUED:
                    continue
                if t.last_seen_at is None:  # rebuilt: its 45 days start now
                    t.last_seen_at = now
                elif now - t.last_seen_at >= limit:
                    gone.append(t.key)
                    _delete(st, t.key)
            return gone

        return self._change(go)

    def reserve(
        self, action: RemovalAction, now: datetime, *, response_days: int = DEFAULT_RESPONSE_DAYS
    ) -> Reservation | Refusal:
        now = _utc(now)
        kind = action.letter
        key = action.listing_key

        def go(st: _State) -> Reservation | Refusal:
            t = st.threads.get(key)
            created = False
            if kind in FIRST_LETTERS:
                if t is not None and t.state is not ThreadState.QUEUED:
                    return Refusal(RefusalReason.ALREADY_SENT)
                if kind is LetterKind.DIRECT:
                    listings = st.pair(action.person_id, action.broker_id, LetterKind.LISTING)
                    if any(x.state is not ThreadState.FAILED for x in listings):
                        if t is not None:
                            _delete(st, key)
                        return Refusal(RefusalReason.ALREADY_SENT)
                else:
                    direct = st.pair(action.person_id, action.broker_id, LetterKind.DIRECT)
                    if any(x.state not in (ThreadState.QUEUED, ThreadState.FAILED) for x in direct):
                        return Refusal(RefusalReason.ALREADY_SENT)
            else:
                if t is None or (t.person_id, t.broker_id) != (action.person_id, action.broker_id):
                    return Refusal(RefusalReason.NOT_OPEN)
                want = (
                    {ThreadState.CONFIRMED, ThreadState.NO_RECORD}
                    if kind is LetterKind.RELISTED
                    else {ThreadState.SENT}
                )
                if t.state not in want:
                    return Refusal(RefusalReason.NOT_OPEN)
                if t.in_flight or t.used(kind):
                    return Refusal(RefusalReason.ALREADY_SENT)
                if (
                    kind is LetterKind.RELISTED
                    and t.reopened_at is not None
                    and now - t.reopened_at < timedelta(days=RELISTED_GAP_DAYS)
                ):
                    return Refusal(RefusalReason.ALREADY_SENT)
            if _count_today(st, now) >= DAILY_LIMIT:
                return Refusal(RefusalReason.DAILY_LIMIT)
            if kind in FIRST_LETTERS:
                if t is None:
                    created = True
                    t = _new_thread(
                        st,
                        key=key,
                        person_id=action.person_id,
                        broker_id=action.broker_id,
                        kind=kind,
                        last_seen_at=now,
                    )
                if action.listing_url:
                    t.listing_url = action.listing_url
                t.state = ThreadState.SENDING
                t.legal_basis = action.legal_basis
                t.law_state = action.law_state
                t.response_days = response_days
            msg = _open_message(t, kind, now, response_days)
            return Reservation(
                key=key,
                message_id=msg.id,
                person_id=action.person_id,
                broker_id=action.broker_id,
                kind=kind,
                reserved_at=now,
                response_days=response_days,
                created=created,
            )

        return self._change(go)

    def finish(
        self, reservation: Reservation, outcome: SendOutcome | str, now: datetime
    ) -> Thread | None:
        result = SendOutcome(outcome)
        now = _utc(now)
        return self._change(
            lambda st: _finish(st, reservation.key, reservation.message_id, result, now)
        )

    def release(self, reservation: Reservation) -> None:
        self._change(
            lambda st: _release(
                st, reservation.key, reservation.message_id, delete_thread=reservation.created
            )
        )

    def recover(self, now: datetime) -> list[str]:
        _utc(now)
        return self._change(_recover)

    def apply_reply(
        self,
        broker_id: str,
        ref: str | None,
        kind: ReplyKind,
        detail: ReplyDetail | None,
        message_key: str,
        now: datetime,
        *,
        verified: bool,
        decided_by: str,
    ) -> ReplyEffect:
        now = _utc(now)
        return self._change(
            lambda st: _reply(
                st,
                broker_id,
                ref,
                kind,
                detail,
                message_key,
                now,
                verified=verified,
                decided_by=decided_by,
            )
        )

    def close(self, key: str, state: ThreadState, now: datetime) -> bool:
        if state not in CLOSED_STATES:
            raise ValueError("not a closed state")
        now = _utc(now)

        def go(st: _State) -> bool:
            t = st.threads.get(key)
            if t is None or t.state is not ThreadState.SENT:
                return False
            _close(t, state, now)
            return True

        return self._change(go)

    def mark_inbox_read(self, now: datetime) -> None:
        now = _utc(now)

        def go(st: _State) -> None:
            st.inbox_read_at = now

        self._change(go)

    # storage

    def _change(self, fn: Any) -> Any:
        with exclusive(self._lock_path):
            st = self._load()
            before = None if not self.path.exists() else st.doc().model_dump_json()
            result = fn(st)
            after = st.doc().model_dump_json()
            if before != after:
                self._save(st)
            return result

    def _load(self) -> _State:
        if not self.path.exists():
            return self._rebuild()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            doc = _Doc.model_validate(raw)
        except (OSError, ValueError, ValidationError):
            raise LedgerError("the request ledger cannot be read") from None
        if doc.version != VERSION:
            raise LedgerError("the request ledger has an unknown version")
        if doc.household_id != self.household_id:
            raise LedgerError("the request ledger belongs to another household")
        st = _State(self.household_id)
        st.inbox_read_at = doc.inbox_read_at
        st.threads = {t.key: t for t in doc.threads}
        st.dropped = doc.dropped
        return st

    def _save(self, st: _State) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = st.doc().model_dump_json()
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".requests-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        try:
            dfd = os.open(self.path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dfd)
        except OSError:
            pass
        finally:
            os.close(dfd)

    # rebuild from the evidence log

    def _rebuild(self) -> _State:
        st = _State(self.household_id)
        try:
            lines = self._evidence.read()
        except (OSError, ValueError):
            raise LedgerError("the evidence log cannot be read") from None
        for line in lines:
            try:
                self._replay(st, line)
            except LedgerError:
                raise
            except (KeyError, ValueError, TypeError, AttributeError, ValidationError):
                raise LedgerError("an evidence line cannot be read") from None
        _recover(st)
        return st

    def _replay(self, st: _State, line: Any) -> None:
        if not isinstance(line, dict):
            raise LedgerError("an evidence line cannot be read")
        step = line.get("step")
        if step not in ("outbox_reserved", "outbox", "inbox"):
            return
        if line.get("household_id") != self.household_id:
            raise LedgerError("an evidence line belongs to another household")
        at = datetime.fromisoformat(line["at"])
        if at.tzinfo is None:
            raise LedgerError("an evidence line cannot be read")
        at = at.astimezone(UTC)
        if step == "outbox_reserved":
            kind = LetterKind(line["letter"])
            key = str(line["listing_key"])
            days = int(line.get("response_days") or DEFAULT_RESPONSE_DAYS)
            t = st.threads.get(key)
            if kind in FIRST_LETTERS:
                if t is None:
                    t = Thread(
                        key=key,
                        person_id=str(line["person_id"]),
                        broker_id=str(line["broker_id"]),
                        kind=kind,
                    )
                    st.threads[key] = t
                t.state = ThreadState.SENDING
                t.legal_basis = LegalBasis(line["legal_basis"])
                law = line.get("law_state")
                t.law_state = str(law) if law else None
                t.response_days = days
            elif t is None:
                return
            st.in_flight.pop(key, None)  # an older message can no longer be settled
            _open_message(t, kind, at, days)
        elif step == "outbox":
            key = str(line.get("listing_key"))
            status = line.get("status")
            outcome = line.get("outcome")
            t = st.threads.get(key)
            msg = None
            if t is None:
                # a line with no reserved line before it: a sent letter is not forgotten
                kind = LetterKind(line.get("letter") or "listing")
                if status not in ("sent", "failed") or kind not in FIRST_LETTERS:
                    return
                t = Thread(
                    key=key,
                    person_id=str(line["person_id"]),
                    broker_id=str(line["broker_id"]),
                    kind=kind,
                    state=ThreadState.SENDING,
                    legal_basis=LegalBasis(line["legal_basis"])
                    if line.get("legal_basis")
                    else None,
                    law_state=str(line["law_state"]) if line.get("law_state") else None,
                    response_days=DEFAULT_RESPONSE_DAYS,
                )
                st.threads[key] = t
                msg = _open_message(t, kind, at, DEFAULT_RESPONSE_DAYS)
            else:
                settles = status in ("sent", "failed") or (
                    status == "held" and outcome == "released"
                )
                if settles and key in st.in_flight:  # it was in flight after all
                    t = st.threads[key] = st.in_flight.pop(key)
                msg = next(
                    (m for m in reversed(t.messages) if m.status is MessageStatus.SENDING), None
                )
            if msg is None:
                return
            if status == "sent":
                _finish(st, t.key, msg.id, SendOutcome.SENT, at)
            elif status == "failed":
                result = SendOutcome.NOT_SENT if outcome == "not_sent" else SendOutcome.UNCERTAIN
                _finish(st, t.key, msg.id, result, at)
            elif status == "held" and outcome == "released":
                _release(st, t.key, msg.id, delete_thread=len(t.messages) == 1)
        else:
            if not line.get("broker_id") or not line.get("ref"):
                return
            raw_detail = line.get("detail")
            kind = ReplyKind(line["kind"])
            if "verified" not in line and kind is ReplyKind.CONFIRMED:
                kind = ReplyKind.UNVERIFIED_CONFIRMED  # an old line: at least the hold mark
            for t in st.threads.values():
                if t.in_flight:
                    st.in_flight[t.key] = t.model_copy(deep=True)
            _recover(st)  # a reserved line with no outcome is uncertain by now
            before = _State(self.household_id)
            before.threads = st.in_flight
            for state in (st, before):
                _reply(
                    state,
                    str(line["broker_id"]),
                    str(line["ref"]),
                    kind,
                    ReplyDetail(raw_detail) if raw_detail else None,
                    str(line["message_key"]),
                    at,
                    verified=bool(line.get("verified", False)),
                    decided_by=str(line.get("decided_by", "rules")),
                )


__all__ = [
    "ANSWERS",
    "CLOSED_STATES",
    "DAILY_LIMIT",
    "Ledger",
    "LedgerError",
    "Message",
    "MessageStatus",
    "QueueResult",
    "RefusalReason",
    "Refusal",
    "ReplyEffect",
    "Reservation",
    "SendOutcome",
    "Thread",
    "ThreadState",
]
