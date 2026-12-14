import pytest

from dbr.evidence import EvidenceLog
from dbr.models import ActionStatus, Channel, LegalBasis, RemovalAction
from dbr.outbox import Outbox, RecordingTransport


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
