from dbr.agents.match import MatchAgent
from dbr.agents.request import RequestAgent
from dbr.agents.scout import FixtureSearcher, ScoutAgent
from dbr.evidence import EvidenceLog
from dbr.ledger import Ledger
from dbr.models import ActionStatus, CycleRequest, LetterMode
from dbr.outbox import Outbox, RecordingTransport
from dbr.workflow import build_workflow, run_cycle

from .conftest import FIXTURES, NAMES


def build(
    tmp_path, household, sending=False, transport=None, mode=LetterMode.MATCHED, search=None, **kw
):
    evidence = EvidenceLog(tmp_path, household.id)
    ledger = Ledger(tmp_path, household.id)
    wf = build_workflow(
        scout=ScoutAgent(FixtureSearcher(search or FIXTURES / "search")),
        matcher=MatchAgent(),
        requester=RequestAgent(),
        outbox=Outbox(sending_enabled=sending, evidence=evidence, email=transport, ledger=ledger),
        evidence=evidence,
        checkpoint_dir=tmp_path / "checkpoints",
        ledger=ledger,
        letter_mode=mode,
        **kw,
    )
    return wf, evidence


async def test_full_cycle_holds_everything_while_sending_is_off(tmp_path, household, brokers):
    wf, evidence = build(tmp_path, household)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert report.household_id == household.id
    assert report.skipped_people == ["child-1"]
    assert report.filed == 2 and len(report.actions) == 2
    assert all(a.status is ActionStatus.HELD for a in report.actions)
    assert {(a.person_id, a.broker_id) for a in report.actions} == {
        ("parent-1", "spokeo"),
        ("parent-2", "whitepages"),
    }
    lines = evidence.read()
    assert lines and all(line["household_id"] == household.id for line in lines)
    text = evidence.path.read_text()
    assert not any(n in text for n in NAMES)
    assert not any(
        line.get("person_id") == "child-1" and line["step"] != "consent" for line in lines
    )


async def test_checkpoints_are_written_each_step(tmp_path, household, brokers):
    wf, _ = build(tmp_path, household)
    await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert len(list((tmp_path / "checkpoints").glob("*.json"))) >= 4


async def test_sending_on_with_transport_sends_only_email(tmp_path, household, brokers):
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    statuses = {a.broker_id: a.status for a in report.actions}
    assert statuses == {"spokeo": ActionStatus.SENT, "whitepages": ActionStatus.HELD}
    assert len(t.sent) == 1


async def test_report_summary_has_ids_not_names(tmp_path, household, brokers):
    wf, _ = build(tmp_path, household)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    out = "\n".join(report.summary_lines())
    assert "parent-1" in out and not any(n in out for n in NAMES)


async def test_search_outcomes_survive_a_checkpointed_run(tmp_path, household):
    from agent_framework import FileCheckpointStorage

    from dbr.catalog import load_catalog
    from dbr.search import BrowserSearcher, SavedPageFetcher, load_flows
    from dbr.workflow import CHECKPOINT_TYPES

    brokers = load_catalog(FIXTURES / "search_catalog.yaml")
    flows = load_flows(FIXTURES / "search_flows.yaml", brokers)
    evidence = EvidenceLog(tmp_path, household.id)
    wf = build_workflow(
        scout=ScoutAgent(BrowserSearcher(SavedPageFetcher(FIXTURES / "pages"), flows)),
        matcher=MatchAgent(),
        requester=RequestAgent(),
        outbox=Outbox(sending_enabled=False, evidence=evidence),
        evidence=evidence,
        checkpoint_dir=tmp_path / "checkpoints",
    )
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert report.searches == {
        "found": 2,
        "none": 2,
        "blocked": 2,
        "no_flow": 2,
        "error": 0,
        "not_due": 0,
    }
    assert (
        "searches found 2 · none 2 · blocked 2 · no_flow 2 · error 0 · not_due 0"
        in report.summary_lines()
    )

    # Every checkpoint loads back through the allow-list, outcomes included.
    assert "dbr.models:SearchOutcome" in CHECKPOINT_TYPES
    storage = FileCheckpointStorage(
        tmp_path / "checkpoints", allowed_checkpoint_types=CHECKPOINT_TYPES
    )
    restored = await storage.list_checkpoints(workflow_name="removal-cycle")
    files = list((tmp_path / "checkpoints").glob("*.json"))
    assert len(files) >= 4 and len(restored) == len(files)  # a blocked type would be skipped
    assert any("SearchOutcome" in str(c) for c in restored)

    # The evidence log holds ids, statuses and counts for searches: no text, no URLs.
    searches = [x for x in evidence.read() if x["step"] == "search"]
    assert len(searches) == 8
    assert set(searches[0]) == {
        "at",
        "household_id",
        "step",
        "cycle_id",
        "person_id",
        "broker_id",
        "status",
        "count",
    }
    text = evidence.path.read_text()
    assert "http" not in text and not any(n in text for n in NAMES)


async def test_brokers_turned_off_are_skipped_with_one_ids_only_line(tmp_path, household, brokers):
    wf, evidence = build(tmp_path, household)
    request = CycleRequest(
        household=household, brokers=brokers, disabled_brokers=["spokeo", "not-in-catalog"]
    )
    report = await run_cycle(wf, request)
    assert all(a.broker_id != "spokeo" for a in report.actions)
    lines = evidence.read()
    skipped = [x for x in lines if x["step"] == "brokers"]
    assert len(skipped) == 1
    assert skipped[0]["broker_ids"] == ["spokeo"]  # only catalog ids, sorted
    assert skipped[0]["status"] == "skipped: turned off for this household"
    assert not any(x.get("broker_id") == "spokeo" for x in lines)
    text = (tmp_path / "evidence" / f"{household.id}.jsonl").read_text()
    assert not any(n in text for n in NAMES)


async def test_two_identical_cycles_send_each_request_once(tmp_path, household, brokers):
    t = RecordingTransport()
    request = CycleRequest(household=household, brokers=brokers)
    for _ in range(2):
        wf, _ = build(tmp_path, household, sending=True, transport=t)
        report = await run_cycle(wf, request)
    assert len(t.sent) == 1 and "[ref " in t.sent[0]["subject"]
    assert report.waiting == 0
    ledger = Ledger(tmp_path, household.id)
    assert [x.state.value for x in ledger.threads()] == ["sent"]


async def test_gate_off_holds_each_first_letter_and_keeps_it_queued(tmp_path, household, brokers):
    wf, evidence = build(tmp_path, household)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    held = [a for a in report.actions if a.broker_id == "spokeo"]
    assert [a.status_reason for a in held] == ["sending is off"]
    assert [x["status"] for x in evidence.read() if x["step"] == "outbox"] == ["held", "held"]
    assert [t.state.value for t in Ledger(tmp_path, household.id).threads()] == ["queued"]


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
    assert len(t.sent) == 1


async def test_a_queued_listing_no_longer_found_is_dropped_not_sent(
    tmp_path, household, brokers, tmp_path_factory
):
    request = CycleRequest(household=household, brokers=brokers)
    wf, _ = build(tmp_path, household)
    await run_cycle(wf, request)
    empty = tmp_path_factory.mktemp("empty")  # the broker now shows nothing
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t, search=empty)
    await run_cycle(wf, request)
    assert t.sent == [] and Ledger(tmp_path, household.id).threads() == []


async def test_a_broker_turned_off_after_queueing_is_not_sent(tmp_path, household, brokers):
    wf, _ = build(tmp_path, household)
    await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    off = CycleRequest(household=household, brokers=brokers, disabled_brokers=["spokeo"])
    await run_cycle(wf, off)
    assert t.sent == []


async def test_matched_mode_with_no_match_sends_nothing(
    tmp_path, household, brokers, tmp_path_factory
):
    t = RecordingTransport()
    wf, _ = build(
        tmp_path, household, sending=True, transport=t, search=tmp_path_factory.mktemp("e")
    )
    await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert t.sent == [] and Ledger(tmp_path, household.id).threads() == []


async def test_direct_mode_sends_to_eligible_pairs_only(
    tmp_path, household, brokers, tmp_path_factory
):
    t = RecordingTransport()
    empty = tmp_path_factory.mktemp("e")
    wf, _ = build(
        tmp_path, household, sending=True, transport=t, mode=LetterMode.DIRECT, search=empty
    )
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    # Adults with consent, a people-search broker with an email channel: spokeo only.
    assert {a.person_id for a in report.actions} == {"parent-1", "parent-2"}
    assert {a.broker_id for a in report.actions} == {"spokeo"}
    assert len(t.sent) == 2 and all("Name:" in m["body"] for m in t.sent)
    # Run again, and with the broker off: nothing more.
    await run_cycle(
        build(tmp_path, household, sending=True, transport=t, mode=LetterMode.DIRECT, search=empty)[
            0
        ],
        CycleRequest(household=household, brokers=brokers),
    )
    assert len(t.sent) == 2


async def test_direct_mode_skips_a_pair_with_a_found_listing_and_off_brokers(
    tmp_path, household, brokers
):
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t, mode=LetterMode.DIRECT)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    # parent-1 has a listing at spokeo (a listing letter, no direct one); parent-2 has none.
    letters = sorted(
        (a.person_id, str(a.letter)) for a in report.actions if a.broker_id == "spokeo"
    )
    assert letters == [("parent-1", "listing"), ("parent-2", "direct")]
    t2 = RecordingTransport()
    off = tmp_path / "off"
    wf, _ = build(off, household, sending=True, transport=t2, mode=LetterMode.DIRECT)
    await run_cycle(
        wf, CycleRequest(household=household, brokers=brokers, disabled_brokers=["spokeo"])
    )
    assert t2.sent == []


async def test_a_locked_pass_leaves_the_letters_queued_and_the_cycle_reports(
    tmp_path, household, brokers
):
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    with Ledger(tmp_path, household.id).pass_lock():
        report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert t.sent == [] and report.waiting == 1
    assert [x.state.value for x in Ledger(tmp_path, household.id).threads()] == ["queued"]


async def test_a_cycle_on_an_unreadable_ledger_raises_ledger_error(tmp_path, household, brokers):
    import pytest

    from dbr.ledger import LedgerError

    (tmp_path / "requests").mkdir()
    (tmp_path / "requests" / f"{household.id}.json").write_text("{not json")
    t = RecordingTransport()
    wf, _ = build(tmp_path, household, sending=True, transport=t)
    with pytest.raises(LedgerError):
        await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    assert t.sent == []


async def test_direct_mode_sends_no_direct_letter_for_a_broker_of_another_tier(
    tmp_path, household, brokers, tmp_path_factory
):
    from dbr.models import BrokerTier

    t = RecordingTransport()
    other = [b.model_copy(update={"tier": BrokerTier.OTHER}) for b in brokers if b.id == "spokeo"]
    assert other[0].privacy_email  # it has an email channel, the tier alone excludes it
    wf, _ = build(
        tmp_path,
        household,
        sending=True,
        transport=t,
        mode=LetterMode.DIRECT,
        search=tmp_path_factory.mktemp("e"),  # the search outcome is "none" for every pair
    )
    report = await run_cycle(wf, CycleRequest(household=household, brokers=other))
    assert report.actions == [] and t.sent == []
    assert Ledger(tmp_path, household.id).threads() == []


async def test_direct_mode_sends_no_direct_letter_for_a_pair_with_an_unsure_match(
    tmp_path, household, brokers, tmp_path_factory
):
    import json

    unsure = tmp_path_factory.mktemp("unsure")
    (unsure / "spokeo.json").write_text(
        json.dumps(
            {"listings": [{"url": "https://spokeo.example.test/a/p9", "name": "Avery Example"}]}
        )
    )
    t = RecordingTransport()
    wf, _ = build(
        tmp_path, household, sending=True, transport=t, mode=LetterMode.DIRECT, search=unsure
    )
    spokeo = [b for b in brokers if b.id == "spokeo"]
    report = await run_cycle(wf, CycleRequest(household=household, brokers=spokeo))
    assert report.rechecks == 1 and report.filed == 0  # the listing is unsure, so rechecked
    # parent-1 is unsure (no letter at all); parent-2 had nothing and gets the direct letter.
    assert {a.person_id for a in report.actions} == {"parent-2"}
    assert len(t.sent) == 1
    assert all(th.person_id != "parent-1" for th in Ledger(tmp_path, household.id).threads())
