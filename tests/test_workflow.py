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
