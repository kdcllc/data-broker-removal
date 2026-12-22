"""Scout honours the re-scan gap and the workflow records it. Fictional data; no network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from dbr.agents.scout import FixtureSearcher, ScoutAgent
from dbr.ledger import Ledger, Refusal
from dbr.models import (
    CycleRequest,
    LetterKind,
    LetterMode,
    SearchOutcome,
    SearchReport,
    SearchStatus,
    direct_key,
)
from dbr.search.rescan import RescanPolicy
from dbr.workflow import run_cycle

from .conftest import FIXTURES
from .test_workflow import build

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
LONG_AGO = NOW - timedelta(days=200)


def policy(household, not_due=(), now=NOW):
    """Pairs in ``not_due`` were loaded a day ago; every other pair was loaded long ago."""
    last = {}
    for m in household.members:
        for b in ("spokeo", "whitepages", "radaris"):
            last[(m.id, b)] = LONG_AGO
    for pair in not_due:
        last[pair] = now - timedelta(days=1)
    return RescanPolicy(household.id, last, now)


class Recorder:
    def __init__(self):
        self.calls = []

    async def search(self, household_id, broker, person):
        self.calls.append((person.id, broker.id))
        outcome = SearchOutcome(
            household_id=household_id,
            person_id=person.id,
            broker_id=broker.id,
            status=SearchStatus.NONE,
            count=0,
        )
        return SearchReport(listings=[], outcome=outcome)


async def test_scout_searches_only_the_due_pairs(household, brokers):
    rec = Recorder()
    pol = policy(household, not_due=[("parent-2", "spokeo")])
    result = await ScoutAgent(rec, pol).scan(CycleRequest(household=household, brokers=brokers))
    assert ("parent-2", "spokeo") not in rec.calls
    assert ("parent-1", "spokeo") in rec.calls and ("parent-2", "whitepages") in rec.calls
    assert len(rec.calls) == 5  # 2 consenting people x 3 brokers, minus one
    nd = [o for o in result.search_outcomes if o.status is SearchStatus.NOT_DUE]
    assert [(o.household_id, o.person_id, o.broker_id, o.count) for o in nd] == [
        (household.id, "parent-2", "spokeo", 0)
    ]
    assert len(result.search_outcomes) == 6 and result.listings == []
    assert result.skipped_people == ["child-1"]


async def test_without_a_policy_every_pair_is_searched(household, brokers):
    rec = Recorder()
    await ScoutAgent(rec).scan(CycleRequest(household=household, brokers=brokers))
    assert len(rec.calls) == 6


async def test_workflow_writes_no_search_line_for_a_not_due_pair_and_one_rescan_line(
    tmp_path, household, brokers
):
    _, evidence = build(tmp_path, household)
    pol = policy(household, not_due=[("parent-2", "spokeo"), ("parent-1", "radaris")])
    wf = _with_policy(tmp_path, household, pol)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers))
    lines = evidence.read()
    searched = {(x["person_id"], x["broker_id"]) for x in lines if x["step"] == "search"}
    assert ("parent-2", "spokeo") not in searched and ("parent-1", "radaris") not in searched
    assert len(searched) == 4
    rescan = [x for x in lines if x["step"] == "rescan"]
    assert len(rescan) == 1
    assert rescan[0]["household_id"] == household.id
    assert (rescan[0]["searched"], rescan[0]["not_due"]) == (4, 2)
    assert rescan[0]["cycle_id"]
    assert report.searches.get("not_due") == 2


def _with_policy(tmp_path, household, pol, mode=LetterMode.MATCHED, catalog=None):
    from dbr.agents.match import MatchAgent
    from dbr.agents.request import RequestAgent
    from dbr.evidence import EvidenceLog
    from dbr.outbox import Outbox
    from dbr.workflow import build_workflow

    evidence = EvidenceLog(tmp_path, household.id)
    ledger = Ledger(tmp_path, household.id)
    return build_workflow(
        scout=ScoutAgent(FixtureSearcher(FIXTURES / "search"), pol),
        matcher=MatchAgent(),
        requester=RequestAgent(),
        outbox=Outbox(sending_enabled=False, evidence=evidence, email=None, ledger=ledger),
        evidence=evidence,
        checkpoint_dir=tmp_path / "checkpoints",
        ledger=ledger,
        letter_mode=mode,
        clock=lambda: NOW,
    )


async def test_direct_mode_skips_not_due_pairs_and_keeps_their_queued_letters(
    tmp_path, household, brokers
):
    only_spokeo = [b for b in brokers if b.id == "spokeo"]
    empty = tmp_path / "empty-search"
    empty.mkdir()
    # Not-due pair's letter was queued 46 days before NOW and would be stale.
    ledger = Ledger(tmp_path, household.id)
    old = NOW - timedelta(days=46)
    k1 = direct_key(household.id, "parent-1", "spokeo")
    ledger.queue(LetterKind.DIRECT, "parent-1", "spokeo", k1, None, old)
    pol = policy(household, not_due=[("parent-1", "spokeo")])

    from dbr.agents.match import MatchAgent
    from dbr.agents.request import RequestAgent
    from dbr.evidence import EvidenceLog
    from dbr.outbox import Outbox
    from dbr.workflow import build_workflow

    evidence = EvidenceLog(tmp_path, household.id)
    wf = build_workflow(
        scout=ScoutAgent(FixtureSearcher(empty), pol),
        matcher=MatchAgent(),
        requester=RequestAgent(),
        outbox=Outbox(sending_enabled=False, evidence=evidence, email=None, ledger=ledger),
        evidence=evidence,
        checkpoint_dir=tmp_path / "checkpoints",
        ledger=ledger,
        letter_mode=LetterMode.DIRECT,
        clock=lambda: NOW,
    )
    await run_cycle(wf, CycleRequest(household=household, brokers=only_spokeo))
    by_key = {t.key: t for t in ledger.threads()}
    k2 = direct_key(household.id, "parent-2", "spokeo")
    assert k2 in by_key  # the due `none` pair gets its direct letter
    assert k1 in by_key and by_key[k1].last_seen_at == NOW  # refreshed, not re-queued anew
    assert ledger.drop_stale(NOW) == []
    assert {t.key for t in ledger.threads()} == {k1, k2}


async def test_direct_mode_writes_no_letter_for_a_not_due_pair(tmp_path, household, brokers):
    only_spokeo = [b for b in brokers if b.id == "spokeo"]
    empty = tmp_path / "empty-search"
    empty.mkdir()
    from dbr.agents.match import MatchAgent
    from dbr.agents.request import RequestAgent
    from dbr.evidence import EvidenceLog
    from dbr.outbox import Outbox
    from dbr.workflow import build_workflow

    ledger = Ledger(tmp_path, household.id)
    evidence = EvidenceLog(tmp_path, household.id)
    wf = build_workflow(
        scout=ScoutAgent(
            FixtureSearcher(empty), policy(household, not_due=[("parent-1", "spokeo")])
        ),
        matcher=MatchAgent(),
        requester=RequestAgent(),
        outbox=Outbox(sending_enabled=False, evidence=evidence, email=None, ledger=ledger),
        evidence=evidence,
        checkpoint_dir=tmp_path / "checkpoints",
        ledger=ledger,
        letter_mode=LetterMode.DIRECT,
        clock=lambda: NOW,
    )
    await run_cycle(wf, CycleRequest(household=household, brokers=only_spokeo))
    assert [t.key for t in ledger.threads()] == [direct_key(household.id, "parent-2", "spokeo")]


def test_keep_queued_refreshes_only_that_pairs_queued_threads(tmp_path):
    led = Ledger(tmp_path, "example-family")
    old = NOW - timedelta(days=46)
    led.queue(LetterKind.LISTING, "avery", "acme", "a" * 16, "https://acme.test/1", old)
    led.queue(LetterKind.LISTING, "avery", "other", "b" * 16, "https://other.test/1", old)
    led.queue(LetterKind.LISTING, "jordan", "acme", "c" * 16, "https://acme.test/2", old)
    assert led.keep_queued("avery", "acme", NOW) == 1
    seen = {t.key: t.last_seen_at for t in led.threads()}
    assert seen == {"a" * 16: NOW, "b" * 16: old, "c" * 16: old}
    assert led.drop_stale(NOW) == ["b" * 16, "c" * 16]
    assert led.keep_queued("avery", "acme", NOW) == 1
    assert led.keep_queued("nobody", "acme", NOW) == 0


def test_keep_queued_ignores_threads_that_are_not_queued(tmp_path):
    from .test_ledger import action

    led = Ledger(tmp_path, "example-family")
    old = NOW - timedelta(days=46)
    led.queue(LetterKind.LISTING, "avery", "acme", "a" * 16, "https://acme.test/1", old)
    res = led.reserve(action(key="a" * 16, url="https://acme.test/1"), old)
    assert not isinstance(res, Refusal)
    assert led.keep_queued("avery", "acme", NOW) == 0
    assert all(t.last_seen_at != NOW for t in led.threads())
