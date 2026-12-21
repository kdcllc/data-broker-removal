import json
from datetime import UTC, datetime, timedelta

import pytest

from dbr.evidence import EvidenceLog
from dbr.mail import SendingLimit
from dbr.models import ActionStatus, Channel, LegalBasis, RemovalAction
from dbr.outbox import (
    ALREADY_SENT,
    DAILY_LIMIT,
    FAILING,
    PROVIDER_LIMIT,
    RESEND_DAYS,
    Outbox,
    RecordingTransport,
)


def action(channel=Channel.EMAIL, to="privacy@broker.example.test") -> RemovalAction:
    return RemovalAction(
        household_id="h",
        person_id="p",
        broker_id="b",
        listing_key="k",
        channel=channel,
        legal_basis=LegalBasis.VOLUNTARY,
        to=to,
        subject="s",
        body="b",
    )


async def test_gate_off_holds_and_never_calls_transport(tmp_path):
    t = RecordingTransport()
    out = Outbox(sending_enabled=False, evidence=EvidenceLog(tmp_path, "h"), email=t)
    res = await out.dispatch(action())
    assert res.status is ActionStatus.HELD and res.status_reason == "sending is off"
    assert t.sent == []


async def test_gate_on_sends_email_through_transport(tmp_path):
    t = RecordingTransport()
    out = Outbox(
        sending_enabled=True,
        evidence=EvidenceLog(tmp_path, "h"),
        email=t,
        reply_to="removals@example.test",
    )
    res = await out.dispatch(action())
    assert res.status is ActionStatus.SENT
    assert t.sent[0]["to"] == "privacy@broker.example.test"
    assert t.sent[0]["reply_to"] == "removals@example.test"


async def test_gate_on_without_transport_still_holds(tmp_path):
    out = Outbox(sending_enabled=True, evidence=EvidenceLog(tmp_path, "h"))
    assert (await out.dispatch(action())).status is ActionStatus.HELD


async def test_web_form_waits_for_browser_worker(tmp_path):
    out = Outbox(
        sending_enabled=True, evidence=EvidenceLog(tmp_path, "h"), email=RecordingTransport()
    )
    res = await out.dispatch(action(channel=Channel.WEB_FORM, to="https://x.test/form"))
    assert res.status is ActionStatus.HELD and "browser" in res.status_reason


async def test_transport_error_is_recorded_as_failed(tmp_path):
    class Broken:
        async def send(self, **_):
            raise ConnectionError("smtp down")

    out = Outbox(sending_enabled=True, evidence=EvidenceLog(tmp_path, "h"), email=Broken())
    res = await out.dispatch(action())
    assert res.status is ActionStatus.FAILED and res.status_reason == "ConnectionError"


def test_evidence_log_refuses_personal_fields(tmp_path):
    log = EvidenceLog(tmp_path, "h")
    with pytest.raises(ValueError):
        log.write("x", full_name="A B")
    log.write("x", person_id="p")
    assert log.read()[0]["household_id"] == "h"


# --- send safety: no repeats within 45 days, the daily limit, the provider's limit --------
NOW = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)


def letter(person="p", broker="b", key="k") -> RemovalAction:
    return action().model_copy(
        update={"person_id": person, "broker_id": broker, "listing_key": key}
    )


def _log_sent(tmp_path, at, person="p", broker="b", status="sent", reason="message x"):
    """An earlier outbox line, as an earlier run wrote it."""
    path = tmp_path / "evidence" / "h.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "at": at.isoformat(),
        "household_id": "h",
        "step": "outbox",
        "person_id": person,
        "broker_id": broker,
        "listing_key": "k",
        "status": status,
        "status_reason": reason,
    }
    with path.open("a") as fh:
        fh.write(json.dumps(line) + "\n")


def _outbox(tmp_path, transport, **kw):
    return Outbox(
        sending_enabled=True,
        evidence=EvidenceLog(tmp_path, "h"),
        email=transport,
        clock=lambda: NOW,
        **kw,
    )


async def test_a_request_sent_within_45_days_is_not_sent_again(tmp_path):
    _log_sent(tmp_path, NOW - timedelta(days=RESEND_DAYS - 1))
    t = RecordingTransport()
    res = await _outbox(tmp_path, t).dispatch(letter())
    assert res.status is ActionStatus.SKIPPED and res.status_reason == ALREADY_SENT
    assert t.sent == []
    # Another person at the same broker, or the same person elsewhere, still goes.
    out = _outbox(tmp_path, t)
    assert (await out.dispatch(letter(person="q"))).status is ActionStatus.SENT
    assert (await out.dispatch(letter(broker="c"))).status is ActionStatus.SENT


async def test_a_request_sent_45_days_ago_or_more_goes_again(tmp_path):
    _log_sent(tmp_path, NOW - timedelta(days=RESEND_DAYS))
    t = RecordingTransport()
    assert (await _outbox(tmp_path, t).dispatch(letter())).status is ActionStatus.SENT


async def test_held_or_failed_requests_do_not_count_as_sent(tmp_path):
    _log_sent(tmp_path, NOW - timedelta(days=1), status="held", reason="sending is off")
    _log_sent(tmp_path, NOW - timedelta(days=1), status="failed", reason="ConnectionError")
    t = RecordingTransport()
    assert (await _outbox(tmp_path, t).dispatch(letter())).status is ActionStatus.SENT


async def test_one_run_never_sends_the_same_broker_and_person_twice(tmp_path):
    t = RecordingTransport()
    out = _outbox(tmp_path, t)
    assert (await out.dispatch(letter(key="k1"))).status is ActionStatus.SENT
    second = await out.dispatch(letter(key="k2"))  # a second listing at the same broker
    assert second.status is ActionStatus.SKIPPED and len(t.sent) == 1
    # A new run reads the log the first one wrote.
    again = await _outbox(tmp_path, t).dispatch(letter(key="k1"))
    assert again.status is ActionStatus.SKIPPED and len(t.sent) == 1


async def test_the_daily_limit_holds_the_rest_back_for_a_later_day(tmp_path):
    t = RecordingTransport()
    out = _outbox(tmp_path, t, daily_limit=2)
    results = [await out.dispatch(letter(broker=f"b{n}")) for n in range(4)]
    assert [r.status for r in results] == [
        ActionStatus.SENT,
        ActionStatus.SENT,
        ActionStatus.DEFERRED,
        ActionStatus.DEFERRED,
    ]
    assert results[2].status_reason == DAILY_LIMIT and out.deferred == 2
    assert len(t.sent) == 2
    # Held-back letters are their own status in the log, ids only.
    lines = [x for x in EvidenceLog(tmp_path, "h").read() if x["status"] == "deferred"]
    assert [x["broker_id"] for x in lines] == ["b2", "b3"]
    assert all("to" not in x and "body" not in x for x in lines)


async def test_the_daily_limit_counts_today_only_from_the_log(tmp_path):
    _log_sent(tmp_path, NOW - timedelta(hours=2), broker="earlier-today")
    _log_sent(tmp_path, NOW - timedelta(days=1), broker="yesterday-1")
    _log_sent(tmp_path, NOW - timedelta(days=1), broker="yesterday-2")
    t = RecordingTransport()
    out = _outbox(tmp_path, t, daily_limit=2)
    assert (await out.dispatch(letter(broker="x"))).status is ActionStatus.SENT
    assert (await out.dispatch(letter(broker="y"))).status is ActionStatus.DEFERRED
    # The next UTC day starts again.
    later = Outbox(
        sending_enabled=True,
        evidence=EvidenceLog(tmp_path, "h"),
        email=t,
        daily_limit=2,
        clock=lambda: NOW + timedelta(days=1),
    )
    assert (await later.dispatch(letter(broker="y"))).status is ActionStatus.SENT


async def test_a_zero_limit_sends_nothing(tmp_path):
    t = RecordingTransport()
    res = await _outbox(tmp_path, t, daily_limit=0).dispatch(letter())
    assert res.status is ActionStatus.DEFERRED and t.sent == []


async def test_the_limit_applies_only_while_the_gate_is_on(tmp_path):
    out = Outbox(
        sending_enabled=False,
        evidence=EvidenceLog(tmp_path, "h"),
        email=RecordingTransport(),
        daily_limit=0,
    )
    res = await out.dispatch(letter())
    assert res.status is ActionStatus.HELD and res.status_reason == "sending is off"
    assert out.deferred == 0


class Limited:
    """A transport whose provider takes ``room`` emails, then reports its limit."""

    def __init__(self, room: int) -> None:
        self.room = room
        self.sent: list[str] = []

    async def send(self, *, to, subject, body, reply_to):
        if len(self.sent) >= self.room:
            raise SendingLimit("smtp provider sending limit")
        self.sent.append(to)
        return f"m{len(self.sent)}"


async def test_a_provider_limit_stops_the_rest_of_the_batch_for_the_day(tmp_path):
    t = Limited(room=1)
    out = _outbox(tmp_path, t)
    results = [await out.dispatch(letter(broker=f"b{n}")) for n in range(4)]
    assert [r.status for r in results] == [
        ActionStatus.SENT,
        ActionStatus.DEFERRED,
        ActionStatus.DEFERRED,
        ActionStatus.DEFERRED,
    ]
    assert all(r.status_reason == PROVIDER_LIMIT for r in results[1:])
    assert len(t.sent) == 1 and out.deferred == 3
    # Only one attempt hit the provider: the rest were not tried.
    t.room = 100
    same_day = _outbox(tmp_path, t)
    assert (await same_day.dispatch(letter(broker="b9"))).status is ActionStatus.DEFERRED
    assert len(t.sent) == 1
    next_day = Outbox(
        sending_enabled=True,
        evidence=EvidenceLog(tmp_path, "h"),
        email=t,
        clock=lambda: NOW + timedelta(days=1),
    )
    assert (await next_day.dispatch(letter(broker="b9"))).status is ActionStatus.SENT


async def test_repeated_failures_hold_the_rest_back(tmp_path):
    class Down:
        calls = 0

        async def send(self, **_):
            Down.calls += 1
            raise ConnectionError("down")

    out = _outbox(tmp_path, Down())
    results = [await out.dispatch(letter(broker=f"b{n}")) for n in range(5)]
    assert [r.status for r in results[:3]] == [ActionStatus.FAILED] * 3
    assert [r.status for r in results[3:]] == [ActionStatus.DEFERRED] * 2
    assert results[3].status_reason == FAILING and Down.calls == 3


def test_daily_send_limit_setting():
    from dbr.config import Settings

    assert Settings.from_env({}).daily_send_limit == 100
    assert Settings.from_env({"DBR_DAILY_SEND_LIMIT": " 25 "}).daily_send_limit == 25
    assert Settings.from_env({"DBR_DAILY_SEND_LIMIT": "0"}).daily_send_limit == 0
    for bad in ("-1", "ten", "1e3", "１０", "1000000"):
        with pytest.raises(ValueError, match="DBR_DAILY_SEND_LIMIT"):
            Settings.from_env({"DBR_DAILY_SEND_LIMIT": bad})
