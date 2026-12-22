import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from dbr.evidence import EvidenceLog
from dbr.ledger import DAILY_LIMIT, Ledger, LedgerError, MessageStatus, ThreadState
from dbr.locks import LockHeld
from dbr.mail import MailboxUnavailable, MailError, NotSent
from dbr.models import ActionStatus, Channel, LegalBasis, LetterKind, RemovalAction
from dbr.outbox import Outbox, RecordingTransport

NOW = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
SECRET = "server said: bad login hunter2 for alias@example.test"


def action(
    channel=Channel.EMAIL,
    to="privacy@broker.example.test",
    key="k",
    letter=LetterKind.LISTING,
    broker="b",
) -> RemovalAction:
    return RemovalAction(
        household_id="h",
        person_id="p",
        broker_id=broker,
        listing_key=key,
        channel=channel,
        legal_basis=LegalBasis.VOLUNTARY,
        to=to,
        subject="s",
        body="b",
        letter=letter,
    )


class Failing:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    async def send(self, **_):
        self.calls += 1
        raise self.exc


class Hanging:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def send(self, **_):
        self.started.set()
        await asyncio.Event().wait()


class Flip:
    """A gate that answers from a list, then keeps the last answer."""

    def __init__(self, *answers: bool) -> None:
        self.answers = list(answers)

    def on(self) -> bool:
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def make(tmp_path, transport=None, *, gate=None, ledger=True, enabled=True, clock=None):
    led = Ledger(tmp_path, "h") if ledger else None
    kw = {"gate": gate} if gate is not None else {"sending_enabled": enabled}
    out = Outbox(
        evidence=EvidenceLog(tmp_path, "h"),
        email=transport,
        reply_to="removals@example.test",
        ledger=led,
        clock=clock or (lambda: NOW),
        **kw,
    )
    return out, led


def steps(tmp_path):
    return [x["step"] for x in EvidenceLog(tmp_path, "h").read()]


async def test_gate_off_holds_and_never_calls_transport(tmp_path):
    t = RecordingTransport()
    out, led = make(tmp_path, t, enabled=False)
    res = await out.dispatch(action())
    assert res.status is ActionStatus.HELD and res.status_reason == "sending is off"
    assert t.sent == []
    assert not led.path.exists() and not led.path.parent.exists()  # nothing created
    assert steps(tmp_path) == ["outbox"]


async def test_gate_on_sends_email_through_transport(tmp_path):
    t = RecordingTransport()
    out, led = make(tmp_path, t)
    res = await out.dispatch(action())
    assert res.status is ActionStatus.SENT
    assert t.sent[0]["to"] == "privacy@broker.example.test"
    assert t.sent[0]["reply_to"] == "removals@example.test"
    thread = led.thread("k")
    assert thread.state is ThreadState.SENT and thread.sent_at == NOW
    assert thread.messages[0].status is MessageStatus.SENT


async def test_order_gate_reserve_reserved_line_transport_finish_line(tmp_path):
    seen = {}

    class Spy:
        async def send(self, **_):
            seen["state"] = led.thread("k").state
            seen["steps"] = steps(tmp_path)
            return "id1"

    out, led = make(tmp_path, Spy())
    await out.dispatch(action(), response_days=45)
    assert seen["state"] is ThreadState.SENDING  # reserved before the transport
    assert seen["steps"] == ["outbox_reserved"]  # and its line written before it
    assert steps(tmp_path) == ["outbox_reserved", "outbox"]
    assert led.thread("k").response_days == 45
    reserved, final = EvidenceLog(tmp_path, "h").read()
    for field in ("person_id", "broker_id", "listing_key", "letter", "legal_basis"):
        assert field in reserved
    assert reserved["response_days"] == 45 and "law_state" in reserved
    assert final["status"] == "sent" and final["letter"] == "listing"


async def test_gate_on_without_transport_still_holds(tmp_path):
    out, led = make(tmp_path, None)
    assert (await out.dispatch(action())).status is ActionStatus.HELD
    assert not led.path.exists()


async def test_no_ledger_holds_and_sends_nothing(tmp_path):
    t = RecordingTransport()
    out, _ = make(tmp_path, t, ledger=False)
    res = await out.dispatch(action())
    assert res.status is ActionStatus.HELD and res.status_reason == "no request ledger"
    assert t.sent == [] and steps(tmp_path) == ["outbox"]


async def test_web_form_waits_for_browser_worker(tmp_path):
    out, led = make(tmp_path, RecordingTransport())
    res = await out.dispatch(action(channel=Channel.WEB_FORM, to="https://x.test/form"))
    assert res.status is ActionStatus.HELD and "browser" in res.status_reason
    assert not led.path.exists()


async def test_reserve_errors_hold_and_send_nothing(tmp_path, monkeypatch):
    t = RecordingTransport()
    out, led = make(tmp_path, t)
    for exc, reason in ((LedgerError("x"), "unreadable"), (LockHeld("x"), "busy")):

        def boom(*a, _exc=exc, **k):
            raise _exc

        monkeypatch.setattr(led, "reserve", boom)
        res = await out.dispatch(action())
        assert res.status is ActionStatus.HELD and reason in res.status_reason
    assert t.sent == [] and "outbox_reserved" not in steps(tmp_path)


async def test_full_disk_at_reserve_holds_and_sends_nothing(tmp_path, monkeypatch):
    t = RecordingTransport()
    out, led = make(tmp_path, t)

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(led, "reserve", full)
    for _ in range(2):  # the disk stays full
        res = await out.dispatch(action())
        assert res.status is ActionStatus.HELD
        assert res.status_reason == "request ledger unavailable"
    assert t.sent == []


async def test_full_disk_for_evidence_never_raises_and_keeps_true_status(tmp_path, monkeypatch):
    t = RecordingTransport()
    out, led = make(tmp_path, t)

    def full(step, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(out.evidence, "write", full)
    # the reserved line cannot be written: nothing is sent, the reservation is undone
    res = await out.dispatch(action())
    assert res.status is ActionStatus.HELD and t.sent == [] and led.thread("k") is None
    assert out.evidence_failed is True
    # gate off: the held action is returned, not an exception
    off, _ = make(tmp_path / "off", t, enabled=False)
    monkeypatch.setattr(off.evidence, "write", full)
    assert (await off.dispatch(action())).status is ActionStatus.HELD
    assert off.evidence_failed is True


async def test_evidence_failure_after_send_keeps_sent_status(tmp_path, monkeypatch):
    t = RecordingTransport()
    out, led = make(tmp_path, t)
    real = out.evidence.write

    def full_after_reserved(step, **kw):
        if step == "outbox_reserved":
            return real(step, **kw)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(out.evidence, "write", full_after_reserved)
    res = await out.dispatch(action())
    assert res.status is ActionStatus.SENT and len(t.sent) == 1
    assert out.evidence_failed is True
    assert led.thread("k").state is ThreadState.SENT
    dup = await out.dispatch(action())  # the duplicate line fails too: still no raise
    assert dup.status is ActionStatus.SKIPPED and len(t.sent) == 1


async def test_unreadable_ledger_file_sends_nothing(tmp_path):
    t = RecordingTransport()
    out, led = make(tmp_path, t)
    led.path.parent.mkdir(parents=True)
    led.path.write_text("{not json")
    res = await out.dispatch(action())
    assert res.status is ActionStatus.HELD and t.sent == []


async def test_gate_off_after_reserve_releases_and_writes_no_reserved_line(tmp_path):
    t = RecordingTransport()
    out, led = make(tmp_path, t, gate=Flip(True, False))
    res = await out.dispatch(action())
    assert res.status is ActionStatus.HELD and res.status_reason == "sending is off"
    assert t.sent == [] and led.thread("k") is None and led.sent_today(NOW) == 0
    assert steps(tmp_path) == ["outbox"]
    assert "outcome" not in EvidenceLog(tmp_path, "h").read()[0]


async def test_reserved_line_failure_releases_and_sends_nothing(tmp_path, monkeypatch):
    t = RecordingTransport()
    out, led = make(tmp_path, t)

    def no_write(step, **kw):
        if step == "outbox_reserved":
            raise OSError("disk full")

    monkeypatch.setattr(out.evidence, "write", no_write)
    res = await out.dispatch(action())
    assert res.status is ActionStatus.HELD and t.sent == []
    assert led.thread("k") is None and led.sent_today(NOW) == 0


async def test_duplicate_is_skipped_with_its_own_step(tmp_path):
    t = RecordingTransport()
    out, led = make(tmp_path, t)
    await out.dispatch(action())
    res = await out.dispatch(action())
    assert res.status is ActionStatus.SKIPPED and res.status_reason == "already requested"
    assert len(t.sent) == 1
    assert steps(tmp_path) == ["outbox_reserved", "outbox", "outbox_duplicate"]
    assert led.thread("k").state is ThreadState.SENT  # state untouched
    # a follow-up with nothing open is a duplicate-style refusal too
    res = await out.dispatch(action(key="zz", letter=LetterKind.REMINDER))
    assert res.status is ActionStatus.SKIPPED and len(t.sent) == 1


async def test_daily_limit_holds_without_evidence_line(tmp_path):
    t = RecordingTransport()
    out, led = make(tmp_path, t)
    for i in range(DAILY_LIMIT):
        assert (await out.dispatch(action(key=f"k{i}", broker=f"b{i}"))).status is (
            ActionStatus.SENT
        )
    before = steps(tmp_path)
    res = await out.dispatch(action(key="extra", broker="bx"))
    assert res.status is ActionStatus.HELD and res.status_reason == "daily limit reached"
    assert steps(tmp_path) == before and len(t.sent) == DAILY_LIMIT


async def test_mailbox_unavailable_releases_and_ends_the_pass(tmp_path):
    out, led = make(tmp_path, Failing(MailboxUnavailable(SECRET)))
    res = await out.dispatch(action())
    assert res.status is ActionStatus.HELD and res.status_reason == "mailbox unavailable"
    assert out.unavailable is True
    assert led.thread("k") is None and led.sent_today(NOW) == 0  # no try counted
    final = EvidenceLog(tmp_path, "h").read()[-1]
    assert final["status"] == "held" and final["outcome"] == "released"


async def test_not_sent_is_a_counted_try(tmp_path):
    out, led = make(tmp_path, Failing(NotSent(SECRET)))
    res = await out.dispatch(action())
    assert res.status is ActionStatus.FAILED and out.unavailable is False
    th = led.thread("k")
    assert th.state is ThreadState.QUEUED and th.messages[0].status is MessageStatus.FAILED
    assert EvidenceLog(tmp_path, "h").read()[-1]["outcome"] == "not_sent"


async def test_other_error_is_uncertain_and_never_sent_again(tmp_path):
    t = Failing(MailError(SECRET))
    out, led = make(tmp_path, t)
    res = await out.dispatch(action())
    assert res.status is ActionStatus.FAILED
    assert res.status_reason == "uncertain: not sent again"
    assert led.thread("k").state is ThreadState.UNCERTAIN
    assert EvidenceLog(tmp_path, "h").read()[-1]["outcome"] == "uncertain"
    again = await out.dispatch(action())
    assert again.status is ActionStatus.SKIPPED and t.calls == 1
    # a plain exception is uncertain too
    out2, led2 = make(tmp_path / "2", Failing(ConnectionError(SECRET)))
    res = await out2.dispatch(action())
    assert res.status_reason == "uncertain: not sent again"


async def test_no_server_text_in_reasons_or_evidence(tmp_path):
    for i, exc in enumerate((MailboxUnavailable(SECRET), NotSent(SECRET), MailError(SECRET))):
        out, _ = make(tmp_path / str(i), Failing(exc))
        res = await out.dispatch(action())
        assert "hunter2" not in res.status_reason and "@" not in res.status_reason
        text = (tmp_path / str(i) / "evidence" / "h.jsonl").read_text()
        assert "hunter2" not in text and "alias@" not in text


async def test_failed_finish_after_send_is_not_reported_as_not_sent(tmp_path, monkeypatch):
    t = RecordingTransport()
    out, led = make(tmp_path, t)

    def boom(*a, **k):
        raise LockHeld("x")

    monkeypatch.setattr(led, "finish", boom)
    res = await out.dispatch(action())
    assert res.status is ActionStatus.SENT and len(t.sent) == 1
    assert led.thread("k").state is ThreadState.SENDING
    assert led.recover(NOW) == ["k"] and led.thread("k").state is ThreadState.UNCERTAIN


async def test_cancellation_leaves_the_reservation_sending(tmp_path):
    t = Hanging()
    out, led = make(tmp_path, t)
    task = asyncio.create_task(out.dispatch(action()))
    await asyncio.wait_for(t.started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    th = led.thread("k")
    assert th.state is ThreadState.SENDING and th.messages[0].status is MessageStatus.SENDING
    assert steps(tmp_path) == ["outbox_reserved"]


async def test_response_days_reach_reserve_and_default_is_30(tmp_path):
    out, led = make(tmp_path, RecordingTransport())
    await out.dispatch(action(key="a", broker="ba"))
    await out.dispatch(action(key="b2", broker="bb"), response_days=45)
    assert led.thread("a").due_at == NOW + timedelta(days=30)
    assert led.thread("b2").due_at == NOW + timedelta(days=45)


async def test_released_try_leaves_no_line_to_free_a_crashed_reminder(tmp_path):
    """A crashed reminder, then a try that is released, then a lost ledger: the rebuilt
    ledger still holds the reminder as used."""
    t = RecordingTransport()
    out, led = make(tmp_path, t)
    await out.dispatch(action())
    hang = Hanging()
    crashed, _ = make(tmp_path, hang)
    task = asyncio.create_task(crashed.dispatch(action(letter=LetterKind.REMINDER)))
    await asyncio.wait_for(hang.started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    led.recover(NOW)  # the next process
    # a later try is released because the gate turns off right after reserve
    flip, _ = make(tmp_path, t, gate=Flip(True, False))
    res = await flip.dispatch(action(letter=LetterKind.ANSWER_ID))
    assert res.status is ActionStatus.HELD and res.status_reason == "sending is off"
    lines = EvidenceLog(tmp_path, "h").read()
    assert not any(x.get("outcome") == "released" for x in lines)
    led.path.unlink()  # the ledger is lost
    fresh, led2 = make(tmp_path, t)
    again = await fresh.dispatch(action(letter=LetterKind.REMINDER))
    assert again.status is ActionStatus.SKIPPED and len(t.sent) == 1
    assert led2.thread("k").used(LetterKind.REMINDER)


async def test_released_mailbox_line_replays_as_released(tmp_path):
    out, led = make(tmp_path, Failing(MailboxUnavailable("x")))
    await out.dispatch(action())
    led.path.unlink(missing_ok=True)
    assert Ledger(tmp_path, "h").thread("k") is None  # rebuilt: nothing was ever reserved


async def test_gate_off_never_touches_an_existing_ledger(tmp_path):
    out, led = make(tmp_path, RecordingTransport())
    await out.dispatch(action())
    data = led.path.read_bytes()
    off, _ = make(tmp_path, RecordingTransport(), enabled=False)
    await off.dispatch(action(key="other", broker="bo"))
    assert led.path.read_bytes() == data


def test_evidence_log_refuses_personal_fields(tmp_path):
    log = EvidenceLog(tmp_path, "h")
    with pytest.raises(ValueError):
        log.write("x", full_name="A B")
    log.write("x", person_id="p")
    assert log.read()[0]["household_id"] == "h"
