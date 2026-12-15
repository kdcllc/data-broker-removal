from dbr.agents.match import MatchAgent
from dbr.agents.request import RequestAgent
from dbr.agents.scout import FixtureSearcher, ScoutAgent
from dbr.evidence import EvidenceLog
from dbr.models import ActionStatus, CycleRequest
from dbr.outbox import Outbox, RecordingTransport
from dbr.workflow import build_workflow, run_cycle

from .conftest import FIXTURES, NAMES


def build(tmp_path, household, sending=False, transport=None):
    evidence = EvidenceLog(tmp_path, household.id)
    wf = build_workflow(
        scout=ScoutAgent(FixtureSearcher(FIXTURES / "search")),
        matcher=MatchAgent(),
        requester=RequestAgent(),
        outbox=Outbox(sending_enabled=sending, evidence=evidence, email=transport),
        evidence=evidence,
        checkpoint_dir=tmp_path / "checkpoints",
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
    assert report.searches == {"found": 2, "none": 2, "blocked": 2, "no_flow": 2, "error": 0}
    assert "searches found 2 · none 2 · blocked 2 · no_flow 2 · error 0" in report.summary_lines()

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
