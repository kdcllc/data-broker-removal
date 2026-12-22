# ruff: noqa: B023 - the random walk closures run inside the iteration that defines them
"""The request ledger: transitions, duplicates, the daily limit, crash recovery, reply
rules and the rebuild from the evidence log. Fictional ids only; no network."""

from __future__ import annotations

import json
import stat
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dbr.ledger import (
    DAILY_LIMIT,
    Ledger,
    LedgerError,
    QueueResult,
    Refusal,
    RefusalReason,
    ReplyEffect,
    Reservation,
    SendOutcome,
    ThreadState,
)
from dbr.locks import LockHeld
from dbr.models import (
    Channel,
    LegalBasis,
    LetterKind,
    RemovalAction,
    ReplyDetail,
    ReplyKind,
    SearchStatus,
    direct_key,
)

HID = "example-family"
T0 = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
KEY = "aaaaaaaaaaaaaaaa"
URL = "https://broker.test/page/1"


def ledger(tmp_path: Path, hid: str = HID) -> Ledger:
    return Ledger(tmp_path, hid)


def action(
    letter: LetterKind = LetterKind.LISTING,
    key: str = KEY,
    person: str = "avery",
    broker: str = "acme",
    url: str | None = URL,
    law: str | None = "CA",
) -> RemovalAction:
    return RemovalAction(
        household_id=HID,
        person_id=person,
        broker_id=broker,
        listing_key=key,
        channel=Channel.EMAIL,
        legal_basis=LegalBasis.CCPA if law else LegalBasis.VOLUNTARY,
        to="privacy@acme.test",
        subject="s",
        body="b",
        letter=letter,
        listing_url=url,
        law_state=law,
    )


def reserve(led: Ledger, act: RemovalAction, now: datetime = T0, **kw) -> Reservation:
    res = led.reserve(act, now, **kw)
    assert isinstance(res, Reservation), res
    return res


def send_first(led: Ledger, key: str = KEY, now: datetime = T0, **kw) -> Reservation:
    led.queue(LetterKind.LISTING, "avery", "acme", key, URL, now)
    res = reserve(led, action(key=key, **kw), now)
    led.finish(res, "sent", now)
    return res


def reply(led: Ledger, kind, detail=None, mk="m1", now=T0, verified=True, by="rules", key=KEY):
    return led.apply_reply(
        "acme", key[:10], kind, detail, mk, now, verified=verified, decided_by=by
    )


# ---- Thread transitions -------------------------------------------------------------


def test_first_letter_sent_fixes_due_date_and_legal_basis(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    assert led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0) is QueueResult.QUEUED
    assert led.thread(KEY).state is ThreadState.QUEUED
    res = reserve(led, action(), T0, response_days=45)
    mid = led.thread(KEY)
    assert mid.state is ThreadState.SENDING and mid.messages[0].status == "sending"
    led.finish(res, SendOutcome.SENT, T0 + timedelta(hours=1))
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT
    assert t.sent_at == T0 + timedelta(hours=1)
    assert t.due_at == T0 + timedelta(hours=1, days=45)
    assert (t.legal_basis, t.law_state) == (LegalBasis.CCPA, "CA")


def test_certain_failure_returns_to_queue_three_tries_then_failed(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0)
    for n in range(2):
        led.finish(reserve(led, action(), T0 + n * DAY), "not_sent", T0 + n * DAY)
        assert led.thread(KEY).state is ThreadState.QUEUED
    led.finish(reserve(led, action(), T0 + 2 * DAY), "not_sent", T0 + 2 * DAY)
    assert led.thread(KEY).state is ThreadState.FAILED
    assert led.reserve(action(), T0 + 3 * DAY) == Refusal(RefusalReason.ALREADY_SENT)


def test_uncertain_is_never_sent_again(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.finish(reserve(led, action()), "uncertain", T0)
    assert led.thread(KEY).state is ThreadState.UNCERTAIN
    assert led.reserve(action(), T0 + DAY) == Refusal(RefusalReason.ALREADY_SENT)
    assert led.reserve(action(LetterKind.REMINDER), T0 + 40 * DAY) == Refusal(
        RefusalReason.NOT_OPEN
    )


def test_crash_after_reserve_becomes_uncertain_on_recover(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    reserve(led, action())  # the process dies here: no finish
    assert led.thread(KEY).state is ThreadState.SENDING
    other = ledger(tmp_path)  # a later process
    with other.pass_lock():
        assert other.recover(T0 + DAY) == [KEY]
    t = other.thread(KEY)
    assert t.state is ThreadState.UNCERTAIN and t.messages[0].status == "uncertain"
    assert other.reserve(action(), T0 + 2 * DAY) == Refusal(RefusalReason.ALREADY_SENT)
    assert other.recover(T0 + 2 * DAY) == []


def test_late_finish_after_recover_does_not_undo_uncertain(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    res = reserve(led, action())
    led.recover(T0)
    led.finish(res, "sent", T0)
    assert led.thread(KEY).state is ThreadState.UNCERTAIN


def test_pass_lock_is_exclusive_without_waiting(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    with led.pass_lock(), pytest.raises(LockHeld), ledger(tmp_path).pass_lock():
        pass
    with led.pass_lock():
        pass


def test_follow_up_kinds_need_a_sent_thread_and_are_once_each(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    assert led.reserve(action(LetterKind.REMINDER), T0) == Refusal(RefusalReason.NOT_OPEN)
    send_first(led)
    rem = reserve(led, action(LetterKind.REMINDER), T0 + 31 * DAY)
    assert led.reserve(action(LetterKind.FINAL_NOTICE), T0 + 31 * DAY) == Refusal(
        RefusalReason.ALREADY_SENT
    )  # one message in flight
    led.finish(rem, "sent", T0 + 31 * DAY)
    assert led.thread(KEY).state is ThreadState.SENT  # keeps its state
    assert led.reserve(action(LetterKind.REMINDER), T0 + 32 * DAY) == Refusal(
        RefusalReason.ALREADY_SENT
    )
    ans = reserve(led, action(LetterKind.ANSWER_ID), T0 + 33 * DAY)
    led.finish(ans, "sent", T0 + 33 * DAY)
    assert led.reserve(action(LetterKind.ANSWER_FORM), T0 + 34 * DAY) == Refusal(
        RefusalReason.ALREADY_SENT
    )  # one answer per thread, whatever its kind
    t = led.thread(KEY)
    assert t.letter_at(LetterKind.REMINDER) == T0 + 31 * DAY


def test_follow_up_failures_retry_three_times_then_count_as_used(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    for n in range(3):
        res = reserve(led, action(LetterKind.REMINDER), T0 + (31 + n) * DAY)
        led.finish(res, "not_sent", T0 + (31 + n) * DAY)
    assert led.thread(KEY).used(LetterKind.REMINDER)
    assert led.reserve(action(LetterKind.REMINDER), T0 + 40 * DAY) == Refusal(
        RefusalReason.ALREADY_SENT
    )


def test_follow_up_left_sending_becomes_uncertain_message_and_is_used(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    reserve(led, action(LetterKind.REMINDER), T0 + 31 * DAY)
    led.recover(T0 + 32 * DAY)
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT
    assert t.messages[-1].status == "uncertain"
    assert led.reserve(action(LetterKind.REMINDER), T0 + 33 * DAY) == Refusal(
        RefusalReason.ALREADY_SENT
    )


def test_close_only_a_sent_thread(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    assert led.close(KEY, ThreadState.NO_ANSWER, T0) is False
    send_first(led)
    assert led.close(KEY, ThreadState.NO_ANSWER, T0 + 60 * DAY) is True
    t = led.thread(KEY)
    assert t.state is ThreadState.NO_ANSWER and t.closed_at == T0 + 60 * DAY
    assert t.listing_url is None
    assert led.close(KEY, ThreadState.REFUSED, T0 + 61 * DAY) is False
    with pytest.raises(ValueError):
        led.close(KEY, ThreadState.SENT, T0)


def test_mark_inbox_read(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    assert led.inbox_read_at() is None
    led.mark_inbox_read(T0)
    assert led.inbox_read_at() == T0


# ---- Duplicates and the daily limit -------------------------------------------------


def test_two_threads_reserving_one_first_letter_get_one_reservation(tmp_path: Path) -> None:
    results: list[object] = []
    barrier = threading.Barrier(2)

    def worker() -> None:
        barrier.wait()
        results.append(ledger(tmp_path).reserve(action(), T0))

    pool = [threading.Thread(target=worker) for _ in range(2)]
    for p in pool:
        p.start()
    for p in pool:
        p.join()
    got = [r for r in results if isinstance(r, Reservation)]
    assert len(got) == 1
    assert [r for r in results if isinstance(r, Refusal)] == [Refusal(RefusalReason.ALREADY_SENT)]


def test_eleven_different_letters_in_a_day_allow_ten(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    results = [led.reserve(action(key=f"{n:016x}"), T0) for n in range(DAILY_LIMIT + 1)]
    assert sum(isinstance(r, Reservation) for r in results) == DAILY_LIMIT == 10
    assert results[-1] == Refusal(RefusalReason.DAILY_LIMIT)
    assert led.sent_today(T0) == 10 and led.remaining_today(T0) == 0
    # the next UTC day starts fresh
    assert led.remaining_today(T0 + DAY) == 10


def test_daily_limit_counts_every_outcome_and_all_kinds(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    outcomes = ["sent", "not_sent", "uncertain"]
    for n in range(9):
        res = reserve(led, action(key=f"{n:016x}"))
        led.finish(res, outcomes[n % 3], T0)
    send_first(led, key="f" * 16)  # tenth
    assert led.remaining_today(T0) == 0
    assert led.reserve(action(LetterKind.REMINDER, key="f" * 16), T0) == Refusal(
        RefusalReason.DAILY_LIMIT
    )


def test_daily_limit_boundary_midnight(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    late = datetime(2026, 3, 2, 23, 59, 59, tzinfo=UTC)
    for n in range(DAILY_LIMIT):
        reserve(led, action(key=f"{n:016x}"), late)
    assert led.reserve(action(key="e" * 16), late) == Refusal(RefusalReason.DAILY_LIMIT)
    assert isinstance(led.reserve(action(key="e" * 16), late + timedelta(seconds=1)), Reservation)


def test_future_timestamp_never_frees_quota(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    for n in range(DAILY_LIMIT):
        reserve(led, action(key=f"{n:016x}"), T0 + 3 * DAY)  # clock was ahead
    assert led.sent_today(T0) == DAILY_LIMIT
    assert led.reserve(action(key="e" * 16), T0) == Refusal(RefusalReason.DAILY_LIMIT)


def test_release_frees_quota_and_counts_no_try(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0)
    for _ in range(5):  # more than three: a release is never a try
        led.release(reserve(led, action()))
    t = led.thread(KEY)
    assert t.state is ThreadState.QUEUED and t.messages == []
    assert led.sent_today(T0) == 0
    led.finish(reserve(led, action()), "sent", T0)
    assert led.thread(KEY).state is ThreadState.SENT


def test_release_of_a_thread_the_reserve_created_removes_it(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.release(reserve(led, action()))
    assert led.thread(KEY) is None


def test_release_of_a_follow_up_removes_only_the_message(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    led.release(reserve(led, action(LetterKind.REMINDER), T0 + 31 * DAY))
    t = led.thread(KEY)
    assert [m.kind for m in t.messages] == [LetterKind.LISTING]
    assert not t.used(LetterKind.REMINDER)


def test_direct_refused_when_pair_has_a_listing_thread(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    dkey = direct_key(HID, "avery", "acme")
    led.queue(LetterKind.DIRECT, "avery", "acme", dkey, None, T0)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0)
    # the queued listing thread removed the queued direct one
    assert led.thread(dkey) is None
    assert led.queue(LetterKind.DIRECT, "avery", "acme", dkey, None, T0) is QueueResult.IGNORED
    assert led.thread(dkey) is None
    assert led.reserve(action(LetterKind.DIRECT, key=dkey, url=None), T0) == Refusal(
        RefusalReason.ALREADY_SENT
    )
    # beyond queued too
    send_first(led)
    assert led.reserve(action(LetterKind.DIRECT, key=dkey, url=None), T0) == Refusal(
        RefusalReason.ALREADY_SENT
    )
    # another person's or broker's thread does not matter
    other = action(LetterKind.DIRECT, key="d" * 16, person="riley", url=None)
    assert isinstance(led.reserve(other, T0), Reservation)


def test_failed_listing_thread_does_not_block_a_direct_letter(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0)
    for n in range(3):
        led.finish(reserve(led, action(), T0 + n * DAY), "not_sent", T0 + n * DAY)
    assert led.thread(KEY).state is ThreadState.FAILED
    dkey = direct_key(HID, "avery", "acme")
    assert isinstance(
        led.reserve(action(LetterKind.DIRECT, key=dkey, url=None), T0 + 4 * DAY), Reservation
    )


def test_listing_refused_after_direct_sent_and_records_the_rematch(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    dkey = direct_key(HID, "avery", "acme")
    res = reserve(led, action(LetterKind.DIRECT, key=dkey, url=None, law=None))
    led.finish(res, "sent", T0)
    assert led.reserve(action(), T0 + DAY) == Refusal(RefusalReason.ALREADY_SENT)
    assert (
        led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0 + DAY) is QueueResult.REMATCHED
    )
    assert led.thread(KEY) is None
    t = led.thread(dkey)
    assert (t.rematch_url, t.rematch_at) == (URL, T0 + DAY)
    assert t.state is ThreadState.SENT


def test_failed_direct_thread_does_not_absorb_a_listing(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    dkey = direct_key(HID, "avery", "acme")
    led.queue(LetterKind.DIRECT, "avery", "acme", dkey, None, T0)
    for _ in range(3):
        led.finish(reserve(led, action(LetterKind.DIRECT, key=dkey, url=None), T0), "not_sent", T0)
    assert led.thread(dkey).state is ThreadState.FAILED
    assert led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0 + DAY) is QueueResult.QUEUED
    assert isinstance(led.reserve(action(), T0 + DAY), Reservation)


def test_queue_on_a_thread_beyond_queued_changes_only_the_rematch(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    before = led.thread(KEY)
    r = led.queue(LetterKind.LISTING, "avery", "acme", KEY, "https://broker.test/new", T0 + DAY)
    assert r is QueueResult.REMATCHED
    after = led.thread(KEY)
    assert after.rematch_url == "https://broker.test/new" and after.rematch_at == T0 + DAY
    assert after.model_copy(update={"rematch_url": None, "rematch_at": None}) == before


def test_queue_refreshes_a_queued_thread_and_drop_stale(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, "https://broker.test/2", T0 + 10 * DAY)
    t = led.thread(KEY)
    assert t.listing_url == "https://broker.test/2" and t.last_seen_at == T0 + 10 * DAY
    assert led.drop_stale(T0 + 10 * DAY + 45 * DAY - timedelta(seconds=1)) == []
    assert led.drop_stale(T0 + 55 * DAY) == [KEY]  # exactly 45 days unseen
    assert led.thread(KEY) is None


def test_drop_stale_leaves_sent_threads(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    assert led.drop_stale(T0 + 400 * DAY) == []


def test_queue_rejects_a_follow_up_kind(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ledger(tmp_path).queue(LetterKind.REMINDER, "avery", "acme", KEY, None, T0)


def test_settle_queue(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    k2, k3, dkey = "b" * 16, "c" * 16, "d" * 16
    for k in (KEY, k2):
        led.queue(LetterKind.LISTING, "avery", "acme", k, URL, T0)
    led.queue(LetterKind.LISTING, "riley", "acme", k3, URL, T0)
    # other outcomes leave the queue alone
    assert led.settle_queue("avery", "acme", SearchStatus.ERROR, []) == []
    assert led.settle_queue("avery", "acme", SearchStatus.BLOCKED, []) == []
    assert led.settle_queue("avery", "acme", SearchStatus.FOUND, [KEY]) == [k2]
    assert {t.key for t in led.threads()} == {KEY, k3}
    assert led.settle_queue("avery", "acme", SearchStatus.NONE, []) == [KEY]
    # found drops the queued direct thread; none does not
    led.queue(LetterKind.DIRECT, "avery", "beta", dkey, None, T0)
    assert led.settle_queue("avery", "beta", SearchStatus.NONE, []) == []
    assert led.settle_queue("avery", "beta", SearchStatus.FOUND, []) == [dkey]


def test_settle_queue_keeps_threads_beyond_queued(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    assert led.settle_queue("avery", "acme", SearchStatus.NONE, []) == []
    assert led.thread(KEY) is not None


# ---- Replies -----------------------------------------------------------------------


def test_reply_for_unknown_ref_or_unsent_thread_changes_nothing(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    assert reply(led, ReplyKind.CONFIRMED) is ReplyEffect.IGNORED
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0)
    assert reply(led, ReplyKind.CONFIRMED) is ReplyEffect.IGNORED  # only queued
    reserve(led, action())
    assert reply(led, ReplyKind.CONFIRMED, key="9" * 16) is ReplyEffect.IGNORED
    led.recover(T0)
    send_first(led, key="b" * 16)
    snap = [t.model_dump() for t in led.threads()]
    wrong_broker = led.apply_reply(
        "beta", "b" * 10, ReplyKind.CONFIRMED, None, "x", T0, verified=True, decided_by="rules"
    )
    assert wrong_broker is ReplyEffect.IGNORED
    assert reply(led, ReplyKind.CONFIRMED, key="9" * 16) is ReplyEffect.IGNORED
    assert [t.model_dump() for t in led.threads()] == snap


def test_confirmed_reply_closes_and_is_idempotent(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    assert reply(led, ReplyKind.CONFIRMED, mk="k1", now=T0 + 3 * DAY) is ReplyEffect.CLOSED
    t = led.thread(KEY)
    assert t.state is ThreadState.CONFIRMED and t.closed_at == T0 + 3 * DAY
    assert t.listing_url is None
    snap = t.model_dump()
    assert reply(led, ReplyKind.CONFIRMED, mk="k1", now=T0 + 9 * DAY) is ReplyEffect.REPLAYED
    assert led.thread(KEY).model_dump() == snap
    # a later reply is recorded, the thread stays closed
    assert (
        reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.ID, "k2", T0 + 9 * DAY) is ReplyEffect.RECORDED
    )
    assert led.thread(KEY).state is ThreadState.CONFIRMED


def test_no_record_detail_closes_no_record(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    assert reply(led, ReplyKind.REJECTED, ReplyDetail.NO_RECORD) is ReplyEffect.CLOSED
    assert led.thread(KEY).state is ThreadState.NO_RECORD


@pytest.mark.parametrize(
    "detail", [ReplyDetail.ID, ReplyDetail.FORM, ReplyDetail.DETAILS, ReplyDetail.REFUSED]
)
def test_ask_sets_pending_answer_then_a_second_ask(tmp_path: Path, detail: ReplyDetail) -> None:
    led = ledger(tmp_path)
    send_first(led)
    assert reply(led, ReplyKind.NEEDS_INFO, detail, "k1", T0 + DAY) is ReplyEffect.ASKED
    t = led.thread(KEY)
    assert (t.pending_answer, t.ask_at, t.second_ask_at) == (detail, T0 + DAY, None)
    assert t.state is ThreadState.SENT
    ans = reserve(led, action(LetterKind.ANSWER_ID), T0 + 2 * DAY)
    led.finish(ans, "sent", T0 + 2 * DAY)
    assert led.thread(KEY).pending_answer is None
    assert reply(led, ReplyKind.NEEDS_INFO, detail, "k2", T0 + 5 * DAY) is ReplyEffect.ASKED
    t = led.thread(KEY)
    assert t.pending_answer is None and t.second_ask_at == T0 + 5 * DAY


def test_unverified_completion_sets_only_the_hold_mark(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    before = led.thread(KEY)
    eff = reply(led, ReplyKind.UNVERIFIED_CONFIRMED, None, "k1", T0 + DAY, verified=False)
    assert eff is ReplyEffect.HELD
    after = led.thread(KEY)
    assert after.hold_at == T0 + DAY and after.state is ThreadState.SENT
    changed = {"hold_at": None, "last_reply_at": None, "reply_keys": []}
    assert after.model_copy(update=changed) == before


@pytest.mark.parametrize(
    ("kind", "by", "verified"),
    [
        (ReplyKind.UNKNOWN, "rules", True),
        (ReplyKind.CONFIRMED, "model", True),
        (ReplyKind.NEEDS_INFO, "model", True),
        (ReplyKind.REJECTED, "model", True),
    ],
)
def test_unknown_or_model_decided_reply_sets_only_hold(tmp_path: Path, kind, by, verified) -> None:
    led = ledger(tmp_path)
    send_first(led)
    eff = reply(led, kind, ReplyDetail.NO_RECORD, "k1", T0 + DAY, verified=verified, by=by)
    assert eff is ReplyEffect.HELD
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT and t.hold_at == T0 + DAY
    assert t.pending_answer is None and t.closed_at is None


def test_model_auto_reply_and_unverified_other_kinds_record_only(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    assert reply(led, ReplyKind.AUTO_REPLY, None, "k1", by="model") is ReplyEffect.RECORDED
    assert reply(led, ReplyKind.AUTO_REPLY, None, "k2") is ReplyEffect.RECORDED
    assert reply(led, ReplyKind.UNKNOWN, None, "k3", verified=False) is ReplyEffect.RECORDED
    assert reply(led, ReplyKind.CONFIRMED, None, "k4", verified=False) is ReplyEffect.RECORDED
    assert (
        reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.ID, "k5", verified=False)
        is ReplyEffect.RECORDED
    )
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT and t.hold_at is None and t.pending_answer is None
    assert t.last_reply_at == T0 and len(t.reply_keys) == 5


def test_later_trusted_ask_clears_the_hold_mark(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    reply(led, ReplyKind.UNVERIFIED_CONFIRMED, None, "k1", T0 + DAY, verified=False)
    reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.FORM, "k2", T0 + 2 * DAY)
    assert led.thread(KEY).hold_at is None


def test_authenticated_reply_proves_an_uncertain_thread_went(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.finish(reserve(led, action()), "uncertain", T0)
    assert reply(led, ReplyKind.SUSPICIOUS, None, "k0") is ReplyEffect.RECORDED
    assert led.thread(KEY).state is ThreadState.UNCERTAIN
    assert (
        reply(led, ReplyKind.UNVERIFIED_CONFIRMED, None, "k1", verified=False) is ReplyEffect.HELD
    )
    assert led.thread(KEY).state is ThreadState.UNCERTAIN
    assert reply(led, ReplyKind.UNKNOWN, None, "k2", T0 + DAY) is ReplyEffect.HELD
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT and t.sent_at == T0
    assert t.due_at == T0 + timedelta(days=30)


def test_confirmed_reply_on_an_uncertain_thread_proves_then_closes(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.finish(reserve(led, action()), "uncertain", T0)
    assert reply(led, ReplyKind.CONFIRMED, None, "k1", T0 + DAY) is ReplyEffect.CLOSED
    assert led.thread(KEY).state is ThreadState.CONFIRMED


# ---- relisted ----------------------------------------------------------------------


def test_relisted_sent_reopens_the_thread_and_clears_marks(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.ID, "k0", T0 + DAY)
    led.finish(reserve(led, action(LetterKind.ANSWER_ID), T0 + 2 * DAY), "sent", T0 + 2 * DAY)
    led.finish(reserve(led, action(LetterKind.REMINDER), T0 + 31 * DAY), "sent", T0 + 31 * DAY)
    reply(led, ReplyKind.CONFIRMED, None, "k1", T0 + 33 * DAY)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, "https://broker.test/again", T0 + 70 * DAY)
    assert led.thread(KEY).state is ThreadState.CONFIRMED  # closed until the message is sent
    res = reserve(led, action(LetterKind.RELISTED), T0 + 71 * DAY, response_days=45)
    assert led.thread(KEY).state is ThreadState.CONFIRMED
    led.finish(res, "sent", T0 + 71 * DAY)
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT
    assert t.sent_at == T0 + 71 * DAY and t.due_at == T0 + 116 * DAY
    assert t.listing_url == "https://broker.test/again"
    assert t.rematch_url is None and t.closed_at is None
    for kind in (LetterKind.REMINDER, LetterKind.ANSWER_ID, LetterKind.FINAL_NOTICE):
        assert not t.used(kind)
    assert t.pending_answer is None and t.second_ask_at is None
    # at most once per 45 days
    reply(led, ReplyKind.CONFIRMED, None, "k2", T0 + 72 * DAY)
    assert led.reserve(action(LetterKind.RELISTED), T0 + 115 * DAY) == Refusal(
        RefusalReason.ALREADY_SENT
    )
    assert isinstance(led.reserve(action(LetterKind.RELISTED), T0 + 116 * DAY), Reservation)


def test_relisted_needs_a_closed_confirmed_or_no_record_thread(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    assert led.reserve(action(LetterKind.RELISTED), T0 + 40 * DAY) == Refusal(
        RefusalReason.NOT_OPEN
    )
    led.close(KEY, ThreadState.NO_ANSWER, T0 + 60 * DAY)
    assert led.reserve(action(LetterKind.RELISTED), T0 + 90 * DAY) == Refusal(
        RefusalReason.NOT_OPEN
    )


def test_relisted_certain_failure_stays_closed_and_retries_three_times(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    reply(led, ReplyKind.REJECTED, ReplyDetail.NO_RECORD, "k1", T0 + DAY)
    for n in range(3):
        res = reserve(led, action(LetterKind.RELISTED), T0 + (50 + n) * DAY)
        led.finish(res, "not_sent", T0 + (50 + n) * DAY)
        assert led.thread(KEY).state is ThreadState.NO_RECORD
    assert led.reserve(action(LetterKind.RELISTED), T0 + 60 * DAY) == Refusal(
        RefusalReason.ALREADY_SENT
    )


def test_relisted_uncertain_makes_the_thread_uncertain_and_a_reply_reopens_it(
    tmp_path: Path,
) -> None:
    led = ledger(tmp_path)
    send_first(led)
    reply(led, ReplyKind.CONFIRMED, None, "k1", T0 + DAY)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, "https://broker.test/again", T0 + 50 * DAY)
    res = reserve(led, action(LetterKind.RELISTED), T0 + 51 * DAY)
    led.finish(res, "uncertain", T0 + 51 * DAY)
    assert led.thread(KEY).state is ThreadState.UNCERTAIN
    assert led.reserve(action(LetterKind.RELISTED), T0 + 99 * DAY) == Refusal(
        RefusalReason.NOT_OPEN
    )
    reply(led, ReplyKind.UNKNOWN, None, "k2", T0 + 52 * DAY)
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT and t.sent_at == T0 + 51 * DAY
    assert t.listing_url == "https://broker.test/again"


def test_relisted_crash_before_finish_is_uncertain_after_recover(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    reply(led, ReplyKind.CONFIRMED, None, "k1", T0 + DAY)
    reserve(led, action(LetterKind.RELISTED), T0 + 51 * DAY)
    led.recover(T0 + 52 * DAY)
    assert led.thread(KEY).state is ThreadState.UNCERTAIN


def test_relisted_daily_limit_or_crash_before_reserve_keeps_the_rematch(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    reply(led, ReplyKind.CONFIRMED, None, "k1", T0 + DAY)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, "https://broker.test/again", T0 + 50 * DAY)
    day = T0 + 51 * DAY
    for n in range(DAILY_LIMIT):
        reserve(led, action(key=f"{n + 1:016x}"), day)
    assert led.reserve(action(LetterKind.RELISTED), day) == Refusal(RefusalReason.DAILY_LIMIT)
    t = led.thread(KEY)
    assert t.state is ThreadState.CONFIRMED and t.rematch_url == "https://broker.test/again"
    # a new process still sees it, and the next day the letter goes
    assert isinstance(ledger(tmp_path).reserve(action(LetterKind.RELISTED), day + DAY), Reservation)


# ---- Rebuild from the evidence log -------------------------------------------------


def write_evidence(tmp_path: Path, lines: list[dict]) -> None:
    path = tmp_path / "evidence" / f"{HID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps({"household_id": HID, **line}) + "\n")


def reserved_line(
    at: datetime, key: str = KEY, letter: str = "listing", days: int = 30, law="CA"
) -> dict:
    return {
        "step": "outbox_reserved",
        "at": at.isoformat(),
        "person_id": "avery",
        "broker_id": "acme",
        "listing_key": key,
        "letter": letter,
        "legal_basis": "ccpa" if law else "voluntary",
        "law_state": law,
        "response_days": days,
    }


def outbox_line(at: datetime, status: str, outcome: str | None = None, key: str = KEY) -> dict:
    line = {
        "step": "outbox",
        "at": at.isoformat(),
        "person_id": "avery",
        "broker_id": "acme",
        "listing_key": key,
        "status": status,
    }
    if outcome:
        line["outcome"] = outcome
    return line


def inbox_line(at: datetime, kind: str, mk: str, detail=None, verified=True, by="rules") -> dict:
    return {
        "step": "inbox",
        "at": at.isoformat(),
        "broker_id": "acme",
        "ref": KEY[:10],
        "message_key": mk,
        "kind": kind,
        "detail": detail,
        "verified": verified,
        "decided_by": by,
    }


def comparable(led: Ledger) -> list[dict]:
    skip = {"listing_url", "rematch_url", "rematch_at", "last_seen_at"}
    return [{k: v for k, v in t.model_dump().items() if k not in skip} for t in led.threads()]


def lose_file(tmp_path: Path) -> Ledger:
    (tmp_path / "requests" / f"{HID}.json").unlink()
    return ledger(tmp_path)


def test_rebuild_sent_uncertain_reserved_failure_reminder_and_closing_reply(tmp_path: Path) -> None:
    keys = {n: f"{n}" * 16 for n in "bcdef"}
    led = ledger(tmp_path)
    ev: list[dict] = []

    def go(key: str, act_time: datetime, outcome: str) -> Reservation:
        res = reserve(led, action(key=key), act_time)
        ev.append(reserved_line(act_time, key))
        return res

    # a sent letter, with a used reminder and a closing reply
    res = go(KEY, T0, "sent")
    led.finish(res, "sent", T0 + timedelta(minutes=1))
    ev.append(outbox_line(T0 + timedelta(minutes=1), "sent"))
    rem_at = T0 + 31 * DAY
    res = reserve(led, action(LetterKind.REMINDER), rem_at)
    ev.append(reserved_line(rem_at, KEY, "reminder"))
    led.finish(res, "sent", rem_at)
    ev.append(outbox_line(rem_at, "sent"))
    reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.FORM, "k1", T0 + 33 * DAY)
    ev.append(inbox_line(T0 + 33 * DAY, "needs_info", "k1", "form"))
    reply(led, ReplyKind.UNVERIFIED_CONFIRMED, None, "k2", T0 + 34 * DAY, verified=False)
    ev.append(inbox_line(T0 + 34 * DAY, "unverified_confirmed", "k2", verified=False))
    reply(led, ReplyKind.CONFIRMED, None, "k3", T0 + 35 * DAY)
    ev.append(inbox_line(T0 + 35 * DAY, "confirmed", "k3"))
    # an uncertain outcome
    res = go(keys["b"], T0, "")
    led.finish(res, "uncertain", T0)
    ev.append(outbox_line(T0, "failed", "uncertain", keys["b"]))
    # a reserved line with no outcome
    go(keys["c"], T0, "")
    led.recover(T0)
    # a certain failure (one counted try, back in the queue)
    res = go(keys["d"], T0, "")
    led.finish(res, "not_sent", T0)
    ev.append(outbox_line(T0, "failed", "not_sent", keys["d"]))
    # a released reservation leaves nothing
    res = go(keys["e"], T0, "")
    led.release(res)
    ev.append(outbox_line(T0, "held", "released", keys["e"]))
    write_evidence(tmp_path, ev)

    rebuilt = lose_file(tmp_path)
    assert comparable(rebuilt) == comparable(led)
    states = {t.key: t.state for t in rebuilt.threads()}
    assert states[KEY] is ThreadState.CONFIRMED
    assert states[keys["b"]] is states[keys["c"]] is ThreadState.UNCERTAIN
    assert states[keys["d"]] is ThreadState.QUEUED and keys["e"] not in states
    t = rebuilt.thread(KEY)
    assert t.used(LetterKind.REMINDER) and t.listing_url is None
    # the rebuilt thread has no page address; the lost file is untouched until a change
    assert rebuilt.thread(keys["d"]).listing_url is None
    assert not (tmp_path / "requests" / f"{HID}.json").exists()
    rebuilt.mark_inbox_read(T0)
    assert (tmp_path / "requests" / f"{HID}.json").exists()


def test_rebuild_counts_failures_toward_three_tries(tmp_path: Path) -> None:
    ev = []
    for n in range(3):
        at = T0 + n * DAY
        ev += [reserved_line(at), outbox_line(at, "failed", "not_sent")]
    write_evidence(tmp_path, ev)
    led = ledger(tmp_path)
    assert led.thread(KEY).state is ThreadState.FAILED


def test_rebuild_counts_todays_reserved_lines_against_quota(tmp_path: Path) -> None:
    write_evidence(tmp_path, [reserved_line(T0, f"{n:016x}") for n in range(DAILY_LIMIT)])
    led = ledger(tmp_path)
    assert led.remaining_today(T0 + timedelta(hours=1)) == 0
    assert led.reserve(action(key="e" * 16), T0) == Refusal(RefusalReason.DAILY_LIMIT)
    assert led.remaining_today(T0 + DAY) == DAILY_LIMIT


def test_rebuild_relisted_and_second_ask(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    ev = []
    send_first(led)
    ev += [reserved_line(T0), outbox_line(T0, "sent")]
    reply(led, ReplyKind.CONFIRMED, None, "k1", T0 + DAY)
    ev.append(inbox_line(T0 + DAY, "confirmed", "k1"))
    res = reserve(led, action(LetterKind.RELISTED), T0 + 60 * DAY)
    ev.append(reserved_line(T0 + 60 * DAY, KEY, "relisted", 30))
    led.finish(res, "sent", T0 + 60 * DAY)
    ev.append(outbox_line(T0 + 60 * DAY, "sent"))
    reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.ID, "k2", T0 + 61 * DAY)
    ev.append(inbox_line(T0 + 61 * DAY, "needs_info", "k2", "id"))
    write_evidence(tmp_path, ev)
    rebuilt = lose_file(tmp_path)
    assert comparable(rebuilt) == comparable(led)
    t = rebuilt.thread(KEY)
    assert t.state is ThreadState.SENT and t.epoch == 1 and t.pending_answer is ReplyDetail.ID


def test_rebuild_replays_a_confirmed_reply_only_once(tmp_path: Path) -> None:
    write_evidence(
        tmp_path,
        [
            reserved_line(T0),
            outbox_line(T0, "sent"),
            inbox_line(T0 + DAY, "confirmed", "k1"),
            inbox_line(T0 + 2 * DAY, "confirmed", "k1"),
        ],
    )
    t = ledger(tmp_path).thread(KEY)
    assert t.state is ThreadState.CONFIRMED and t.closed_at == T0 + DAY


def test_no_evidence_means_an_empty_ledger(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    assert led.threads() == [] and led.remaining_today(T0) == DAILY_LIMIT
    assert not (tmp_path / "requests").exists()  # reads write nothing


def test_unparseable_evidence_line_raises(tmp_path: Path) -> None:
    write_evidence(tmp_path, [reserved_line(T0)])
    path = tmp_path / "evidence" / f"{HID}.jsonl"
    with path.open("a") as fh:
        fh.write("{not json\n")
    with pytest.raises(LedgerError):
        ledger(tmp_path).threads()
    with pytest.raises(LedgerError):
        ledger(tmp_path).reserve(action(), T0)


def test_evidence_line_missing_a_field_or_of_another_household_raises(tmp_path: Path) -> None:
    bad = reserved_line(T0)
    del bad["listing_key"]
    write_evidence(tmp_path, [bad])
    with pytest.raises(LedgerError):
        ledger(tmp_path).threads()
    (tmp_path / "evidence" / f"{HID}.jsonl").unlink()
    write_evidence(tmp_path, [{**reserved_line(T0), "household_id": "other"}])
    with pytest.raises(LedgerError):
        ledger(tmp_path).threads()


def test_corrupt_file_wrong_household_and_unknown_version(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    path = tmp_path / "requests" / f"{HID}.json"
    good = path.read_text()
    secret = "super-secret-value"
    path.write_text("{" + secret)
    with pytest.raises(LedgerError) as exc:
        led.threads()
    assert secret not in str(exc.value)
    with pytest.raises(LedgerError):
        led.reserve(action(key="b" * 16), T0)
    data = json.loads(good)
    path.write_text(json.dumps({**data, "household_id": "someone-else"}))
    with pytest.raises(LedgerError) as exc:
        led.thread(KEY)
    assert "someone-else" not in str(exc.value)
    path.write_text(json.dumps({**data, "version": 99}))
    with pytest.raises(LedgerError):
        led.thread(KEY)
    path.write_text(json.dumps({**data, "unexpected": 1}))
    with pytest.raises(LedgerError):
        led.thread(KEY)
    path.write_text(good)
    assert led.thread(KEY).state is ThreadState.SENT


# ---- Storage -----------------------------------------------------------------------


def test_file_mode_and_content_hold_ids_only(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    path = tmp_path / "requests" / f"{HID}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = json.loads(path.read_text())
    assert data["household_id"] == HID and data["version"] == 1
    assert set(data["threads"][0]) >= {"key", "person_id", "broker_id", "state", "messages"}
    assert not list(path.parent.glob(".requests-*"))  # no temp file left


def test_reads_take_no_lock_and_write_nothing(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    path = tmp_path / "requests" / f"{HID}.json"
    before = path.read_bytes()
    mtime = path.stat().st_mtime_ns
    lock = path.with_suffix(".lock")
    lock.write_text("held by someone")  # a held lock must not block a read
    assert led.thread(KEY).state is ThreadState.SENT
    assert len(led.threads()) == 1
    assert led.sent_today(T0) == 1 and led.remaining_today(T0) == 9
    assert led.inbox_read_at() is None
    assert path.read_bytes() == before and path.stat().st_mtime_ns == mtime


def test_naive_time_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ledger(tmp_path).reserve(action(), datetime(2026, 3, 2, 12, 0))


def test_a_refused_reserve_writes_nothing_new(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    path = tmp_path / "requests" / f"{HID}.json"
    before = path.read_bytes()
    assert isinstance(led.reserve(action(), T0), Refusal)
    assert path.read_bytes() == before


# ---- Fix cycle 1 -------------------------------------------------------------------


def test_auto_reply_proves_an_uncertain_thread_went(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.finish(reserve(led, action()), "uncertain", T0)
    assert reply(led, ReplyKind.AUTO_REPLY, None, "k0", T0 + DAY) is ReplyEffect.RECORDED
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT and t.sent_at == T0


def test_ask_in_a_reply_to_an_uncertain_thread_is_kept(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    led.finish(reserve(led, action()), "uncertain", T0)
    assert reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.ID, "k1", T0 + DAY) is ReplyEffect.ASKED
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT and t.pending_answer is ReplyDetail.ID


@pytest.mark.parametrize("late", ["sent", "not_sent", "uncertain"])
def test_verified_reply_to_a_sending_thread_proves_it_and_finish_is_a_no_op(
    tmp_path: Path, late: str
) -> None:
    led = ledger(tmp_path)
    res = reserve(led, action())
    assert led.thread(KEY).state is ThreadState.SENDING
    assert reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.FORM, "k1", T0 + DAY) is ReplyEffect.ASKED
    proven = led.thread(KEY)
    assert proven.state is ThreadState.SENT and proven.pending_answer is ReplyDetail.FORM
    assert proven.sent_at == T0
    led.finish(res, late, T0 + 2 * DAY)
    assert led.thread(KEY) == proven


def test_unverified_reply_to_a_sending_thread_only_holds(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    reserve(led, action())
    eff = reply(led, ReplyKind.UNVERIFIED_CONFIRMED, None, "k1", T0 + DAY, verified=False)
    assert eff is ReplyEffect.HELD
    t = led.thread(KEY)
    assert t.state is ThreadState.SENDING and t.hold_at == T0 + DAY
    assert t.pending_answer is None


def test_other_unverified_reply_to_a_sending_thread_is_only_recorded(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    reserve(led, action())
    eff = reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.ID, "k1", T0 + DAY, verified=False)
    assert eff is ReplyEffect.RECORDED
    t = led.thread(KEY)
    assert t.state is ThreadState.SENDING and t.last_reply_at == T0 + DAY
    assert t.hold_at is None and t.pending_answer is None


def test_crashed_answer_clears_the_pending_answer(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    reply(led, ReplyKind.NEEDS_INFO, ReplyDetail.ID, "k1", T0 + DAY)
    assert led.thread(KEY).pending_answer is ReplyDetail.ID
    reserve(led, action(LetterKind.ANSWER_ID), T0 + 2 * DAY)
    led.recover(T0 + 3 * DAY)
    t = led.thread(KEY)
    assert t.used(LetterKind.ANSWER_ID) and t.pending_answer is None


def test_letter_at_after_three_certain_failures(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    for n in range(2):
        res = reserve(led, action(LetterKind.REMINDER), T0 + (31 + n) * DAY)
        led.finish(res, "not_sent", T0 + (31 + n) * DAY)
        assert led.thread(KEY).letter_at(LetterKind.REMINDER) is None
    res = reserve(led, action(LetterKind.REMINDER), T0 + 33 * DAY)
    led.finish(res, "not_sent", T0 + 34 * DAY)
    t = led.thread(KEY)
    assert t.used(LetterKind.REMINDER) and t.letter_at(LetterKind.REMINDER) == T0 + 34 * DAY


def test_close_clears_a_rematch_recorded_before_it(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    send_first(led)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, "https://broker.test/x", T0 + DAY)
    assert led.thread(KEY).rematch_url
    reply(led, ReplyKind.CONFIRMED, None, "k1", T0 + 2 * DAY)
    t = led.thread(KEY)
    assert t.state is ThreadState.CONFIRMED and t.rematch_url is None and t.rematch_at is None
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, "https://broker.test/y", T0 + 40 * DAY)
    assert led.thread(KEY).rematch_url == "https://broker.test/y"  # one after the close stays


# a dropped queued thread keeps its messages: quota and tries


def failed_try(led: Ledger, key: str, now: datetime) -> None:
    led.queue(LetterKind.LISTING, "avery", "acme", key, URL, now)
    led.finish(reserve(led, action(key=key), now), "not_sent", now)


def drop_by_settle(led: Ledger) -> None:
    assert led.settle_queue("avery", "acme", SearchStatus.NONE, []) == [KEY]


def drop_by_stale(led: Ledger) -> None:
    assert led.drop_stale(T0 + 45 * DAY) == [KEY]


@pytest.mark.parametrize("drop", [drop_by_settle, drop_by_stale])
def test_dropping_a_queued_thread_keeps_quota_and_tries(tmp_path: Path, drop) -> None:
    led = ledger(tmp_path)
    failed_try(led, KEY, T0)
    failed_try(led, KEY, T0)
    drop(led)
    assert led.thread(KEY) is None
    assert led.sent_today(T0) == 2  # still on record
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0 + 46 * DAY)
    assert len(led.thread(KEY).messages) == 2
    led.finish(reserve(led, action(), T0 + 46 * DAY), "not_sent", T0 + 46 * DAY)
    assert led.thread(KEY).state is ThreadState.FAILED  # the third try, not the first


def test_dropping_cannot_beat_the_daily_limit(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    for n in range(DAILY_LIMIT):
        failed_try(led, f"{n:016x}", T0)
    led.settle_queue("avery", "acme", SearchStatus.NONE, [])
    assert led.threads() == [] and led.sent_today(T0) == DAILY_LIMIT
    assert led.reserve(action(key="e" * 16), T0) == Refusal(RefusalReason.DAILY_LIMIT)


def test_a_listing_thread_removing_a_queued_direct_thread_keeps_its_messages(
    tmp_path: Path,
) -> None:
    led = ledger(tmp_path)
    dkey = direct_key(HID, "avery", "acme")
    led.queue(LetterKind.DIRECT, "avery", "acme", dkey, None, T0)
    led.finish(reserve(led, action(LetterKind.DIRECT, key=dkey, url=None), T0), "not_sent", T0)
    led.queue(LetterKind.LISTING, "avery", "acme", KEY, URL, T0)
    assert led.thread(dkey) is None and led.sent_today(T0) == 1


def test_ignored_direct_queue_keeps_the_messages_of_its_dropped_thread(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    dkey = direct_key(HID, "avery", "acme")
    led.queue(LetterKind.DIRECT, "avery", "acme", dkey, None, T0)
    led.finish(reserve(led, action(LetterKind.DIRECT, key=dkey, url=None), T0), "not_sent", T0)
    path = tmp_path / "requests" / f"{HID}.json"
    data = json.loads(path.read_text())
    data["threads"].append({**data["threads"][0], "key": KEY, "kind": "listing", "messages": []})
    path.write_text(json.dumps(data))  # the pair has a listing thread the queue never saw
    assert led.queue(LetterKind.DIRECT, "avery", "acme", dkey, None, T0) is QueueResult.IGNORED
    assert led.thread(dkey) is None and led.sent_today(T0) == 1


def test_reserve_refusing_direct_keeps_the_messages_of_its_dropped_thread(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    dkey = direct_key(HID, "avery", "acme")
    led.queue(LetterKind.DIRECT, "avery", "acme", dkey, None, T0)
    led.finish(reserve(led, action(LetterKind.DIRECT, key=dkey, url=None), T0), "not_sent", T0)
    path = tmp_path / "requests" / f"{HID}.json"
    data = json.loads(path.read_text())
    data["threads"].append({**data["threads"][0], "key": KEY, "kind": "listing", "messages": []})
    path.write_text(json.dumps(data))
    assert led.reserve(action(LetterKind.DIRECT, key=dkey, url=None), T0) == Refusal(
        RefusalReason.ALREADY_SENT
    )
    assert led.thread(dkey) is None and led.sent_today(T0) == 1


def test_release_of_a_created_thread_keeps_the_restored_messages(tmp_path: Path) -> None:
    led = ledger(tmp_path)
    failed_try(led, KEY, T0)
    drop_by_settle(led)
    res = reserve(led, action(), T0)  # the thread comes back with its one try
    assert res.created and led.sent_today(T0) == 2
    led.release(res)
    assert led.thread(KEY) is None and led.sent_today(T0) == 1


# rebuild: lines with no reserved line, replies to a reserved line with no outcome


def test_rebuild_keeps_a_sent_letter_whose_reserved_line_is_missing(tmp_path: Path) -> None:
    write_evidence(tmp_path, [outbox_line(T0, "sent")])
    led = ledger(tmp_path)
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT and t.sent_at == T0 and t.kind is LetterKind.LISTING
    assert led.reserve(action(), T0 + DAY) == Refusal(RefusalReason.ALREADY_SENT)
    assert led.sent_today(T0) == 1


def test_rebuild_outbox_line_without_reserved_line_failed_and_held(tmp_path: Path) -> None:
    write_evidence(
        tmp_path,
        [
            outbox_line(T0, "failed", None, "b" * 16),
            outbox_line(T0, "held", None, "c" * 16),
            outbox_line(T0, "held", "released", "d" * 16),
            {**outbox_line(T0, "sent", None, "e" * 16), "letter": "direct"},
        ],
    )
    led = ledger(tmp_path)
    assert led.thread("b" * 16).state is ThreadState.UNCERTAIN
    assert led.thread("c" * 16) is None and led.thread("d" * 16) is None
    assert led.thread("e" * 16).kind is LetterKind.DIRECT


def test_rebuild_old_confirmed_inbox_line_sets_the_hold_mark(tmp_path: Path) -> None:
    old = inbox_line(T0 + DAY, "confirmed", "k1")
    del old["verified"], old["decided_by"], old["detail"]
    write_evidence(tmp_path, [reserved_line(T0), outbox_line(T0, "sent"), old])
    t = ledger(tmp_path).thread(KEY)
    assert t.state is ThreadState.SENT and t.hold_at == T0 + DAY


def test_rebuild_reply_after_a_reserved_line_with_no_outcome_proves_it(tmp_path: Path) -> None:
    write_evidence(
        tmp_path,
        [
            reserved_line(T0),
            inbox_line(T0 + DAY, "needs_info", "k1", "id"),
            outbox_line(T0 + DAY + timedelta(minutes=1), "failed", "uncertain"),
        ],
    )
    t = ledger(tmp_path).thread(KEY)
    assert t.state is ThreadState.SENT and t.pending_answer is ReplyDetail.ID
    assert t.sent_at == T0  # the late outbox line changed nothing


def test_rebuild_late_outbox_line_still_settles_an_unproven_recovered_message(
    tmp_path: Path,
) -> None:
    write_evidence(
        tmp_path,
        [
            reserved_line(T0),
            inbox_line(T0 + DAY, "needs_info", "k1", "id", verified=False),  # proves nothing
            outbox_line(T0 + 2 * DAY, "failed", "not_sent"),
        ],
    )
    t = ledger(tmp_path).thread(KEY)
    assert t.state is ThreadState.QUEUED and t.messages[0].status == "failed"


MAILS = {
    "unrelated": (ReplyKind.UNRELATED, None, False, "f" * 16),
    "unverified": (ReplyKind.NEEDS_INFO, ReplyDetail.FORM, False, KEY),
    "verified": (ReplyKind.NEEDS_INFO, ReplyDetail.FORM, True, KEY),
    "closing": (ReplyKind.CONFIRMED, None, True, KEY),
}


@pytest.mark.parametrize("mail", MAILS)
@pytest.mark.parametrize("outcome", ["sent", "not_sent", "uncertain"])
@pytest.mark.parametrize("letter", [LetterKind.RELISTED, LetterKind.ANSWER_ID])
def test_rebuild_settles_a_follow_up_after_mail_that_came_in_flight(
    tmp_path: Path, letter: LetterKind, outcome: str, mail: str
) -> None:
    led = ledger(tmp_path)
    send_first(led)
    if letter is LetterKind.RELISTED:
        before = (ReplyKind.CONFIRMED, None)
    else:
        before = (ReplyKind.NEEDS_INFO, ReplyDetail.ID)
    reply(led, *before, "k1", T0 + DAY)
    at = T0 + 60 * DAY
    res = reserve(led, action(letter), at)
    kind, detail, verified, key = MAILS[mail]
    mail_at, done = at + timedelta(minutes=1), at + timedelta(minutes=2)
    reply(led, kind, detail, "k2", mail_at, verified=verified, key=key)
    led.finish(res, outcome, done)
    ended = outbox_line(done, "sent") if outcome == "sent" else outbox_line(done, "failed", outcome)
    in_flight = inbox_line(mail_at, str(kind), "k2", detail, verified=verified)
    write_evidence(
        tmp_path,
        [
            reserved_line(T0),
            outbox_line(T0, "sent"),
            inbox_line(T0 + DAY, str(before[0]), "k1", before[1]),
            reserved_line(at, KEY, str(letter)),
            {**in_flight, "ref": key[:10]},
            ended,
        ],
    )
    live = comparable(led)
    t = led.thread(KEY)
    if letter is LetterKind.RELISTED:
        want = {"sent": "sent", "not_sent": "confirmed", "uncertain": "uncertain"}[outcome]
        assert t.state == want and t.epoch == (1 if outcome == "sent" else 0)
    elif mail != "closing":
        assert t.pending_answer is (ReplyDetail.ID if outcome == "not_sent" else None)
    assert comparable(lose_file(tmp_path)) == live


def test_rebuild_plain_held_line_does_not_undo_a_proven_crashed_letter(tmp_path: Path) -> None:
    write_evidence(
        tmp_path,
        [
            reserved_line(T0),
            outbox_line(T0, "sent"),
            inbox_line(T0 + DAY, "confirmed", "k1"),
            reserved_line(T0 + 60 * DAY, KEY, "relisted"),  # crashed: no outcome
            inbox_line(T0 + 61 * DAY, "needs_info", "k2", "id"),
            outbox_line(T0 + 62 * DAY, "held"),
        ],
    )
    t = ledger(tmp_path).thread(KEY)
    assert t.state is ThreadState.SENT and t.epoch == 1 and t.pending_answer is ReplyDetail.ID


# a seeded random walk


def _norm(st, unsent_mail: set[str]) -> tuple[dict, dict]:
    """``unsent_mail``: keys that got mail during a try that did not go. Dropping a queued
    thread is not in the evidence, so their reply marks may differ; nothing else may."""
    marks = {"hold_at", "last_reply_at", "reply_keys"}
    skip = {"listing_url", "rematch_url", "rematch_at", "last_seen_at"}
    full = {
        k: {
            f: v
            for f, v in t.model_dump().items()
            if f not in skip and not (k in unsent_mail and f in marks)
        }
        for k, t in st.threads.items()
        if t.state is not ThreadState.QUEUED
    }
    queued = {
        k: [m.status for m in t.messages]
        for k, t in st.threads.items()
        if t.state is ThreadState.QUEUED and t.messages
    }
    queued.update({k: [m.status for m in ms] for k, ms in st.dropped.items()})
    return full, queued


def test_random_walk_keeps_the_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import random

    monkeypatch.setattr("dbr.ledger.os.fsync", lambda fd: None)
    pairs = [("avery", "acme"), ("avery", "beta"), ("riley", "acme")]
    follow = [
        LetterKind.REMINDER,
        LetterKind.ANSWER_ID,
        LetterKind.ANSWER_FORM,
        LetterKind.FINAL_NOTICE,
        LetterKind.RELISTED,
    ]
    replies = [
        (ReplyKind.CONFIRMED, None),
        (ReplyKind.NEEDS_INFO, ReplyDetail.ID),
        (ReplyKind.NEEDS_INFO, ReplyDetail.FORM),
        (ReplyKind.REJECTED, ReplyDetail.NO_RECORD),
        (ReplyKind.UNKNOWN, None),
        (ReplyKind.AUTO_REPLY, None),
        (ReplyKind.UNVERIFIED_CONFIRMED, None),
    ]
    seen: set[tuple] = set()  # (letter, related, verified, outcome) of mail in flight
    for seed in range(300):
        rnd = random.Random(seed)
        root = tmp_path / f"run{seed}"
        led = ledger(root)
        now = T0
        went: dict[tuple, int] = {}
        unsent_mail: set[str] = set()
        mails = 0
        per_day: dict[object, int] = {}
        ev_path = root / "evidence" / f"{HID}.jsonl"
        ev_path.parent.mkdir(parents=True)

        def log(step: str, at: datetime, **fields: object) -> None:
            line = {"household_id": HID, "step": step, "at": at.isoformat(), **fields}
            with ev_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(line) + "\n")

        def receive(broker_id: str, ref: str | None, rk, detail, mk: str, verified, by) -> None:
            led.apply_reply(broker_id, ref, rk, detail, mk, now, verified=verified, decided_by=by)
            log(
                "inbox",
                now,
                broker_id=broker_id,
                ref=ref,
                message_key=mk,
                kind=str(rk),
                detail=str(detail) if detail else None,
                verified=verified,
                decided_by=by,
            )

        def mail_in_flight(act: RemovalAction, how: str) -> None:
            nonlocal now, mails
            for _ in range(rnd.choice([0, 1, 1, 2])):
                mails += 1
                now += timedelta(seconds=1)
                rk, detail = rnd.choice(replies)
                verified = rk is not ReplyKind.UNVERIFIED_CONFIRMED and rnd.random() < 0.5
                others = [t for t in led.threads() if t.key != act.listing_key]
                related = rnd.random() < 0.6
                if related:
                    broker_id, ref = act.broker_id, act.listing_key[:10]
                    if how in ("not_sent", "release"):
                        unsent_mail.add(act.listing_key)
                elif others and rnd.random() < 0.5:
                    other = rnd.choice(others)
                    broker_id, ref = other.broker_id, other.key[:10]
                else:
                    broker_id, ref = act.broker_id, rnd.choice([None, "f" * 10])
                by = rnd.choice(["rules", "rules", "model"])
                receive(broker_id, ref, rk, detail, f"w{mails}", verified, by)
                seen.add((act.letter, related, verified, how))
            now += timedelta(seconds=1)

        def settle(res: Reservation, act: RemovalAction, how: str, group: tuple) -> None:
            nonlocal crashed
            reserved_on = now.date()
            mail_in_flight(act, how)
            msgs = led.thread(act.listing_key).messages
            proven = next(m for m in msgs if m.id == res.message_id).status == "sent"
            base = {
                "person_id": act.person_id,
                "broker_id": act.broker_id,
                "listing_key": act.listing_key,
            }
            if how == "crash":
                crashed = True
            elif how == "release":
                led.release(res)
                if proven:  # a reply proved it went: nothing is released
                    went[group] = went.get(group, 0) + 1
                else:
                    per_day[reserved_on] -= 1
                log("outbox", now, status="held", outcome="released", **base)
                return
            else:
                led.finish(res, how, now)
                if how == "sent":
                    log("outbox", now, status="sent", **base)
                else:
                    log("outbox", now, status="failed", outcome=how, **base)
            if how != "not_sent" or proven:
                went[group] = went.get(group, 0) + 1

        def reserved(act: RemovalAction) -> Reservation | None:
            res = led.reserve(act, now)
            if not isinstance(res, Reservation):
                return None
            per_day[now.date()] = per_day.get(now.date(), 0) + 1
            log(
                "outbox_reserved",
                now,
                person_id=act.person_id,
                broker_id=act.broker_id,
                listing_key=act.listing_key,
                letter=str(act.letter),
                legal_basis="ccpa",
                law_state="CA",
                response_days=30,
            )
            return res

        crashed = False
        for _step in range(25):
            if crashed:
                led.recover(now)
                crashed = False
                continue
            op = rnd.random()
            person, broker = rnd.choice(pairs)
            n = rnd.randint(0, 2)
            direct = n == 0
            kind = LetterKind.DIRECT if direct else LetterKind.LISTING
            key = (
                direct_key(HID, person, broker)
                if direct
                else f"{seed:04x}{n:04x}{person[0]}{broker[0]}".ljust(16, "0")
            )
            url = None if direct else URL
            if op < 0.10:
                now += timedelta(
                    days=rnd.choice([-3, -1, 0, 1, 2, 30, 50]), hours=rnd.randint(0, 23)
                )
            elif op < 0.30:
                led.queue(kind, person, broker, key, url, now)
            elif op < 0.60:
                act = action(kind, key=key, person=person, broker=broker, url=url)
                res = reserved(act)
                if res is not None:
                    how = rnd.choice(["sent", "not_sent", "uncertain", "crash", "release"])
                    settle(res, act, how, (key, "first"))
            elif op < 0.72:
                open_ = [
                    t
                    for t in led.threads()
                    if t.state not in (ThreadState.QUEUED, ThreadState.FAILED)
                ]
                if open_:
                    t = rnd.choice(open_)
                    closed = t.state in (ThreadState.CONFIRMED, ThreadState.NO_RECORD)
                    fk = LetterKind.RELISTED if closed else rnd.choice(follow)
                    act = action(fk, key=t.key, person=t.person_id, broker=t.broker_id)
                    epoch = t.epoch
                    res = reserved(act)
                    if res is not None:
                        group = "answer" if fk.value.startswith("answer") else fk.value
                        settle(
                            res,
                            act,
                            rnd.choice(["sent", "not_sent", "uncertain"]),
                            (t.key, group, epoch),
                        )
            elif op < 0.88:
                heard = [
                    t
                    for t in led.threads()
                    if t.state not in (ThreadState.QUEUED, ThreadState.FAILED)
                ]
                if heard:
                    t = rnd.choice(heard)
                    rk, detail = rnd.choice(replies)
                    verified = rk is not ReplyKind.UNVERIFIED_CONFIRMED and rnd.random() < 0.8
                    by = rnd.choice(["rules", "rules", "model"])
                    mk = f"m{rnd.randint(0, 6)}"
                    receive(t.broker_id, t.key[:10], rk, detail, mk, verified, by)
            elif op < 0.93:
                led.drop_stale(now)
            elif op < 0.97:
                led.settle_queue(
                    person,
                    broker,
                    rnd.choice([SearchStatus.NONE, SearchStatus.FOUND, SearchStatus.ERROR]),
                    [key],
                )
            else:  # the file is lost: a later process rebuilds from the evidence log
                led.recover(now)
                before = _norm(led._load(), unsent_mail)  # noqa: SLF001
                (root / "requests" / f"{HID}.json").unlink(missing_ok=True)
                assert _norm(ledger(root)._load(), unsent_mail) == before, seed  # noqa: SLF001
        led.recover(now)
        assert all(v <= 1 for v in went.values()), (seed, went)
        assert all(c <= DAILY_LIMIT for c in per_day.values()), (seed, per_day)
        live = led._load()  # noqa: SLF001
        (root / "requests" / f"{HID}.json").unlink(missing_ok=True)
        assert _norm(ledger(root)._load(), unsent_mail) == _norm(live, unsent_mail), seed  # noqa: SLF001
    for how in ("sent", "not_sent", "uncertain"):  # the walk reached the cases it is for
        for related, verified in ((True, True), (True, False), (False, True), (False, False)):
            assert (LetterKind.LISTING, related, verified, how) in seen
            assert (LetterKind.RELISTED, related, verified, how) in seen


@pytest.mark.parametrize(
    "kind", [ReplyKind.NEEDS_INFO, ReplyKind.REJECTED, ReplyKind.NEEDS_CONFIRMATION]
)
def test_verified_reply_without_a_detail_holds_and_rebuilds_the_same(tmp_path: Path, kind) -> None:
    led = ledger(tmp_path)
    send_first(led)
    assert reply(led, kind, None, "k1", T0 + DAY) is ReplyEffect.HELD
    t = led.thread(KEY)
    assert t.state is ThreadState.SENT and t.hold_at == T0 + DAY and t.pending_answer is None
    assert ledger(tmp_path).thread(KEY) == t
    # with a detail it behaves as before: an ask is asked, not held
    led2 = ledger(tmp_path / "b")
    send_first(led2)
    eff = reply(led2, ReplyKind.NEEDS_INFO, ReplyDetail.ID, "k1", T0 + DAY)
    assert eff is ReplyEffect.ASKED and led2.thread(KEY).hold_at is None
