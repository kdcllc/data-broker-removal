import json
from datetime import UTC, datetime

import pytest
from agent_framework import FileCheckpointStorage

from dbr.agents.request import RequestAgent
from dbr.evidence import EvidenceLog
from dbr.ledger import Ledger, LedgerError
from dbr.models import ActionStatus, BrokerTier, Consent, CycleRequest
from dbr.outbox import Outbox, RecordingTransport
from dbr.workflow import CHECKPOINT_TYPES, build_workflow, run_cycle

from .conftest import NAMES


def build(tmp_path, household, sending=False, transport=None, **kw):
    evidence = EvidenceLog(tmp_path, household.id)
    ledger = Ledger(tmp_path, household.id)
    wf = build_workflow(
        requester=RequestAgent(),
        outbox=Outbox(sending_enabled=sending, evidence=evidence, email=transport, ledger=ledger),
        evidence=evidence,
        checkpoint_dir=tmp_path / "checkpoints",
        ledger=ledger,
        **kw,
    )
    return wf, evidence


def email_brokers(brokers):
    """The fixture catalog with each broker given an email channel."""
    return [b.model_copy(update={"privacy_email": f"privacy@{b.id}.example.test"}) for b in brokers]


async def test_cycle_queues_one_direct_letter_per_consenting_member_and_email_broker(
    tmp_path, household, brokers
):
    other = brokers[0].model_copy(
        update={
            "id": "other-tier",
            "tier": BrokerTier.OTHER,
            "privacy_email": "p@other.example.test",
        }
    )
    off = brokers[0].model_copy(update={"id": "turned-off", "privacy_email": "p@off.example.test"})
    quiet = brokers[0].model_copy(
        update={"id": "quiet", "default_off": True, "privacy_email": "p@quiet.example.test"}
    )
    opted = brokers[0].model_copy(
        update={"id": "opted-in", "default_off": True, "privacy_email": "p@opted.example.test"}
    )
    catalog = [*brokers, other, off, quiet, opted]
    # The owner turned one broker off; the default-off ones are off unless opted in.
    disabled = ["turned-off", "quiet"]
    wf, evidence = build(tmp_path, household)
    report = await run_cycle(
        wf, CycleRequest(household=household, brokers=catalog, disabled_brokers=disabled)
    )
    pairs = {(a.person_id, a.broker_id) for a in report.actions}
    # Email brokers: spokeo, the other-tier one and the opted-in one; whitepages is a form
    # and radaris has no channel.
    assert pairs == {
        (p, b) for p in ("parent-1", "parent-2") for b in ("spokeo", "other-tier", "opted-in")
    }
    assert all(a.status is ActionStatus.HELD for a in report.actions)
    assert report.members == 3 and report.brokers_enabled == len(catalog) - 2
    assert report.queued == 6 and report.skipped_people == ["child-1"]
    assert report.household_id == household.id
    assert len(Ledger(tmp_path, household.id).threads()) == 6

    lines = evidence.read()
    assert lines and all(x["household_id"] == household.id for x in lines)
    steps = {x["step"] for x in lines}
    assert not steps & {"search", "scout", "match"}
    assert {"brokers", "consent", "cycle", "outbox"} <= steps
    cycle = [x for x in lines if x["step"] == "cycle"]
    assert len(cycle) == 1 and cycle[0]["members"] == 3 and cycle[0]["brokers"] == 5
    assert [x["broker_ids"] for x in lines if x["step"] == "brokers"] == [["turned-off"]]
    assert [x["default_off"] for x in lines if x["step"] == "brokers"] == [1]
    consent = [x for x in lines if x["step"] == "consent"]
    assert [x["person_id"] for x in consent] == ["child-1"]
    assert not any(x.get("person_id") == "child-1" and x["step"] != "consent" for x in lines)
    text = evidence.path.read_text()
    assert not any(n in text for n in NAMES)


async def test_a_guardian_member_gets_a_direct_letter_signed_by_the_owner(
    tmp_path, household, brokers
):
    guardian = [
        m.model_copy(update={"consent": Consent.GUARDIAN}) if m.id == "child-1" else m
        for m in household.members
    ]
    h = household.model_copy(update={"members": guardian})
    wf, _ = build(tmp_path, h)
    report = await run_cycle(wf, CycleRequest(household=h, brokers=email_brokers(brokers)))
    assert {a.person_id for a in report.actions} == {"parent-1", "parent-2", "child-1"}
    child = next(a for a in report.actions if a.person_id == "child-1")
    assert child.body.rstrip().endswith("Avery Example") and "parent or guardian" in child.body


async def test_checkpoints_are_written_and_load_back(tmp_path, household, brokers):
    wf, _ = build(tmp_path, household)
    await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    files = list((tmp_path / "checkpoints").glob("*.json"))
    assert len(files) >= 2
    storage = FileCheckpointStorage(
        tmp_path / "checkpoints", allowed_checkpoint_types=CHECKPOINT_TYPES
    )
    restored = await storage.list_checkpoints(workflow_name="removal-cycle")
    assert len(restored) == len(files)  # a blocked type would be skipped


async def test_sending_on_with_transport_sends_only_email(tmp_path, household, brokers):
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert {(a.person_id, a.broker_id): a.status for a in report.actions} == {
        ("parent-1", "spokeo"): ActionStatus.SENT,
        ("parent-2", "spokeo"): ActionStatus.SENT,
    }
    assert len(t.sent) == 2 and all("Name:" in m["body"] for m in t.sent)


async def test_report_summary_has_ids_and_counts_not_names(tmp_path, household, brokers):
    wf, _ = build(tmp_path, household)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    out = "\n".join(report.summary_lines())
    assert "parent-1" in out and not any(n in out for n in NAMES)
    assert "members 3 · brokers enabled 3" in out and "letters queued 2" in out
    assert "listings" not in out and "searches" not in out


async def test_brokers_turned_off_are_skipped_with_one_ids_only_line(tmp_path, household, brokers):
    wf, evidence = build(tmp_path, household)
    request = CycleRequest(
        household=household, brokers=brokers, disabled_brokers=["spokeo", "not-in-catalog"]
    )
    report = await run_cycle(wf, request)
    assert report.actions == []
    lines = evidence.read()
    skipped = [x for x in lines if x["step"] == "brokers"]
    assert len(skipped) == 1
    assert skipped[0]["broker_ids"] == ["spokeo"]  # only catalog ids, sorted
    assert skipped[0]["status"] == "skipped: turned off for this household"
    assert not any(x.get("broker_id") == "spokeo" for x in lines)
    text = (tmp_path / "evidence" / f"{household.id}.jsonl").read_text()
    assert not any(n in text for n in NAMES)


async def test_two_identical_cycles_send_each_letter_once(tmp_path, household, brokers):
    t = RecordingTransport()
    request = CycleRequest(household=household, brokers=brokers)
    for _ in range(2):
        wf, _ = build(tmp_path, household, sending=True, transport=t)
        report = await run_cycle(wf, request)
    assert len(t.sent) == 2 and all("[ref " in m["subject"] for m in t.sent)
    assert report.waiting == 0
    ledger = Ledger(tmp_path, household.id)
    assert [x.state.value for x in ledger.threads()] == ["sent", "sent"]


async def test_gate_off_holds_each_first_letter_and_keeps_it_queued(tmp_path, household, brokers):
    wf, evidence = build(tmp_path, household)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert {a.status_reason for a in report.actions} == {"sending is off"}
    assert [x["status"] for x in evidence.read() if x["step"] == "outbox"] == ["held"] * 2
    assert [t.state.value for t in Ledger(tmp_path, household.id).threads()] == ["queued"] * 2


async def test_a_queued_letter_goes_when_sending_is_turned_on_and_not_twice(
    tmp_path, household, brokers
):
    request = CycleRequest(household=household, brokers=brokers)
    wf, _ = build(tmp_path, household)
    await run_cycle(wf, request)
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    await run_cycle(wf, request)
    await run_cycle(build(tmp_path, household, sending=True, transport=t)[0], request)
    assert len(t.sent) == 2


async def test_a_broker_turned_off_after_queueing_is_not_sent(tmp_path, household, brokers):
    wf, _ = build(tmp_path, household)
    await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    off = CycleRequest(household=household, brokers=brokers, disabled_brokers=["spokeo"])
    await run_cycle(wf, off)
    assert t.sent == []


async def test_a_locked_pass_leaves_the_letters_queued_and_the_cycle_reports(
    tmp_path, household, brokers
):
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    with Ledger(tmp_path, household.id).pass_lock():
        report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert t.sent == [] and report.waiting == 2
    assert [x.state.value for x in Ledger(tmp_path, household.id).threads()] == ["queued"] * 2


async def test_a_cycle_on_an_unreadable_ledger_raises_ledger_error(tmp_path, household, brokers):
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / f"{household.id}.json").write_text("{not json")
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    with pytest.raises(LedgerError):
        await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert t.sent == []


def seed_old_listing_threads(tmp_path, household, states):
    """A ledger file an older version wrote: one listing thread per person to spokeo."""
    at = datetime.now(UTC).isoformat()
    threads = []
    for i, (person, state) in enumerate(states.items()):
        sent = {"reserved_at": at, "status": "sent" if state == "sent" else "failed"}
        has_msg = state != "queued"
        threads.append(
            {
                "key": f"{i:x}" * 16,
                "person_id": person,
                "broker_id": "spokeo",
                "kind": "listing",
                "state": state,
                "last_seen_at": at,
                "sent_at": at if state == "sent" else None,
                "due_at": at if state == "sent" else None,
                "messages": [{"id": "m1", "kind": "listing", **sent}] if has_msg else [],
            }
        )
    path = tmp_path / "requests" / f"{household.id}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "household_id": household.id, "threads": threads}))


async def test_an_old_queued_or_failed_listing_thread_does_not_block_a_direct_letter(
    tmp_path, household, brokers
):
    seed_old_listing_threads(tmp_path, household, {"parent-1": "queued", "parent-2": "failed"})
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert {(a.person_id, a.broker_id): a.status for a in report.actions} == {
        ("parent-1", "spokeo"): ActionStatus.SENT,
        ("parent-2", "spokeo"): ActionStatus.SENT,
    }
    assert report.queued == 2
    assert len(t.sent) == 2  # the direct letters only
    threads = Ledger(tmp_path, household.id).threads()
    old = [x for x in threads if x.kind.value == "listing"]
    assert {x.person_id: x.state.value for x in old} == {
        "parent-1": "queued",
        "parent-2": "failed",
    }  # the old queued listing thread is never sent
    assert sum(x.kind.value == "direct" for x in threads) == 2


async def test_an_old_sent_listing_thread_blocks_the_direct_letter_for_that_pair_only(
    tmp_path, household, brokers
):
    seed_old_listing_threads(tmp_path, household, {"parent-1": "sent"})
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert [(a.person_id, a.broker_id) for a in report.actions] == [("parent-2", "spokeo")]
    assert report.queued == 1  # no letter is even composed for the blocked pair
    assert len(t.sent) == 1
    direct = [x for x in Ledger(tmp_path, household.id).threads() if x.kind.value == "direct"]
    assert [x.person_id for x in direct] == ["parent-2"]
