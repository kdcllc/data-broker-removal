"""One removal cycle as a Microsoft Agent Framework graph workflow.

scout -> match -> request -> outbox, checkpointed after each step. Nothing resumes a
cycle from its checkpoints: a cycle that stops is not picked up again, and the next run
starts a fresh cycle (the request ledger, not the checkpoints, keeps a letter from going
twice). Every step writes the evidence log. No step waits for a person: the only gate is
the send gate in the outbox, which stays off until the owner turns it on.

Checkpoints hold the household's personal data (they carry the cycle's messages), so they
live only in the data directory (an encrypted volume on Azure) and are cleared when a
cycle ends, finished or failed, and again before the next cycle starts (``dbr run``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from enum import Enum
from pathlib import Path

from agent_framework import (
    Executor,
    FileCheckpointStorage,
    Workflow,
    WorkflowBuilder,
    WorkflowContext,
    handler,
)
from pydantic import BaseModel

from dbr import models
from dbr.agents.match import MatchAgent
from dbr.agents.request import RequestAgent
from dbr.agents.scout import ScoutAgent
from dbr.evidence import EvidenceLog
from dbr.followups import letters_pass
from dbr.ledger import Ledger
from dbr.letters import channel_for
from dbr.models import (
    ActionBatch,
    ActionStatus,
    BrokerTier,
    Channel,
    Consent,
    CycleReport,
    CycleRequest,
    Decision,
    LetterKind,
    LetterMode,
    MatchBatch,
    RemovalAction,
    ScoutResult,
    SearchStatus,
    direct_key,
    search_counts,
    utcnow,
)
from dbr.outbox import Outbox

# Types the checkpoint store may restore: our own records and enums, nothing else.
CHECKPOINT_TYPES = [
    f"{obj.__module__}:{obj.__qualname__}"
    for obj in vars(models).values()
    if isinstance(obj, type)
    and obj.__module__ == models.__name__
    and issubclass(obj, BaseModel | Enum)
]


class ScoutExecutor(Executor):
    def __init__(self, scout: ScoutAgent, evidence: EvidenceLog) -> None:
        super().__init__(id="scout")
        self.scout = scout
        self.evidence = evidence

    @handler
    async def run(self, request: CycleRequest, ctx: WorkflowContext[ScoutResult]) -> None:
        in_catalog = {b.id: b for b in request.brokers}
        off = sorted(set(request.disabled_brokers) & in_catalog.keys())
        if off:
            # One line: the ids the owner turned off, and only a count of the brokers
            # that are off by default. These brokers are not searched, matched or written to.
            owner_off = [i for i in off if not in_catalog[i].default_off]
            line: dict[str, object] = {
                "status": "skipped: turned off for this household",
                "broker_ids": owner_off,
            }
            default_off = len(off) - len(owner_off)
            if default_off:
                line["default_off"] = default_off
            self.evidence.write("brokers", cycle_id=request.cycle_id, **line)
            request = request.model_copy(
                update={"brokers": [b for b in request.brokers if b.id not in off]}
            )
        result = await self.scout.scan(request)
        for outcome in result.search_outcomes:
            if outcome.status is SearchStatus.NOT_DUE:
                continue  # not searched this cycle: no search line
            # Ids, a status and a count: never listing text, names, URLs or page content.
            self.evidence.write(
                "search",
                cycle_id=request.cycle_id,
                person_id=outcome.person_id,
                broker_id=outcome.broker_id,
                status=str(outcome.status),
                count=outcome.count,
            )
        if result.search_outcomes:
            not_due = sum(1 for o in result.search_outcomes if o.status is SearchStatus.NOT_DUE)
            self.evidence.write(
                "rescan",
                cycle_id=request.cycle_id,
                searched=len(result.search_outcomes) - not_due,
                not_due=not_due,
            )
        for listing in result.listings:
            self.evidence.write(
                "scout",
                cycle_id=request.cycle_id,
                person_id=listing.person_id,
                broker_id=listing.broker_id,
                listing_key=listing.key,
            )
        for person_id in result.skipped_people:
            self.evidence.write(
                "consent",
                cycle_id=request.cycle_id,
                person_id=person_id,
                status="skipped: no consent recorded",
            )
        await ctx.send_message(result)


class MatchExecutor(Executor):
    def __init__(self, matcher: MatchAgent, evidence: EvidenceLog) -> None:
        super().__init__(id="match")
        self.matcher = matcher
        self.evidence = evidence

    @handler
    async def run(self, scouted: ScoutResult, ctx: WorkflowContext[MatchBatch]) -> None:
        household = scouted.request.household
        results = []
        for listing in scouted.listings:
            m = await self.matcher.decide(household.member(listing.person_id), listing)
            self.evidence.write(
                "match",
                cycle_id=scouted.request.cycle_id,
                person_id=m.person_id,
                broker_id=listing.broker_id,
                listing_key=listing.key,
                decision=str(m.decision),
                decided_by=m.decided_by,
                score=round(m.score, 2),
            )
            results.append(m)
        await ctx.send_message(
            MatchBatch(
                request=scouted.request,
                results=results,
                skipped_people=scouted.skipped_people,
                search_outcomes=scouted.search_outcomes,
            )
        )


class RequestExecutor(Executor):
    def __init__(self, requester: RequestAgent) -> None:
        super().__init__(id="request")
        self.requester = requester

    @handler
    async def run(self, batch: MatchBatch, ctx: WorkflowContext[ActionBatch]) -> None:
        brokers = {b.id: b for b in batch.request.brokers}
        actions = [
            self.requester.compose(batch.request.household, brokers[m.listing.broker_id], m)
            for m in batch.results
            if m.decision is Decision.FILE
        ]
        await ctx.send_message(
            ActionBatch(
                request=batch.request,
                matches=batch.results,
                actions=actions,
                skipped_people=batch.skipped_people,
                search_outcomes=batch.search_outcomes,
            )
        )


class OutboxExecutor(Executor):
    """Queues this cycle's first letters in the ledger (each FILE match; in mode ``direct``
    each eligible direct letter), then runs one letters pass: due follow-ups, then queued
    listing letters, then queued direct letters, until the daily limit. Without a ledger
    the actions go straight to the outbox (which holds them: no request ledger)."""

    def __init__(
        self,
        outbox: Outbox,
        ledger: Ledger | None,
        requester: RequestAgent,
        mode: LetterMode,
        notes: list[str] | None,
        clock: Callable[[], datetime],
    ) -> None:
        super().__init__(id="outbox")
        self.outbox = outbox
        self.ledger = ledger
        self.requester = requester
        self.mode = mode
        self.notes = notes if notes is not None else []
        self.clock = clock

    @handler
    async def run(self, batch: ActionBatch, ctx: WorkflowContext[None, CycleReport]) -> None:
        waiting = 0
        if self.ledger is None:
            done = [await self.outbox.dispatch(a) for a in batch.actions]
        else:
            done, waiting = await self._with_ledger(batch, self.ledger)
        decisions = [m.decision for m in batch.matches]
        await ctx.yield_output(
            CycleReport(
                household_id=batch.request.household.id,
                cycle_id=batch.request.cycle_id,
                listings_found=len(batch.matches),
                filed=decisions.count(Decision.FILE),
                skipped=decisions.count(Decision.SKIP),
                rechecks=decisions.count(Decision.RECHECK),
                actions=done,
                skipped_people=batch.skipped_people,
                sending_enabled=self.outbox.sending_enabled,
                searches=search_counts(batch.search_outcomes),
                waiting=waiting,
            )
        )

    def _direct_actions(self, batch: ActionBatch, ledger: Ledger) -> list[RemovalAction]:
        """Direct letters this cycle's search outcomes allow (design.md § Who gets one)."""
        if self.mode is not LetterMode.DIRECT:
            return []
        household = batch.request.household
        brokers = {b.id: b for b in batch.request.brokers}  # the scout dropped the off ones
        found = {(m.person_id, m.listing.broker_id) for m in batch.matches}
        threads = ledger.threads()
        out = []
        for o in batch.search_outcomes:
            pair = (o.person_id, o.broker_id)
            broker = brokers.get(o.broker_id)
            if o.status is SearchStatus.NOT_DUE:
                continue
            if broker is None or pair in found or o.status is SearchStatus.FOUND:
                continue
            try:
                person = household.member(o.person_id)
            except KeyError:
                continue
            if person.consent not in (Consent.SELF, Consent.AGREED):
                continue
            if broker.tier not in (BrokerTier.PEOPLE_SEARCH, BrokerTier.LARGEST):
                continue
            if channel_for(broker)[0] is not Channel.EMAIL:
                continue
            own = direct_key(household.id, person.id, broker.id)
            if any(
                (t.person_id, t.broker_id) == pair
                and not (t.key == own and t.kind is LetterKind.DIRECT and t.state.value == "queued")
                for t in threads
            ):
                continue
            out.append(self.requester.compose_direct(household, broker, person.id))
        return out

    async def _with_ledger(
        self, batch: ActionBatch, ledger: Ledger
    ) -> tuple[list[RemovalAction], int]:
        now = self.clock()
        request = batch.request
        household = request.household
        filed: dict[tuple[str, str], set[str]] = {}
        for m in batch.matches:
            if m.decision is Decision.FILE:
                filed.setdefault((m.person_id, m.listing.broker_id), set()).add(m.listing.key)
        # Settle each searched pair first: a letter waiting for quota is dropped when
        # this search no longer supports it.
        for o in batch.search_outcomes:
            ledger.settle_queue(
                o.person_id, o.broker_id, o.status, filed.get((o.person_id, o.broker_id), set())
            )
            if o.status is SearchStatus.NOT_DUE:
                # Waiting out its re-scan gap: a queued letter must not go stale meanwhile.
                ledger.keep_queued(o.person_id, o.broker_id, now)

        def queueable(a: RemovalAction) -> bool:
            return a.status is ActionStatus.HELD and a.channel is Channel.EMAIL

        first = [a for a in [*batch.actions, *self._direct_actions(batch, ledger)] if queueable(a)]
        for a in first:
            ledger.queue(a.letter, a.person_id, a.broker_id, a.listing_key, a.listing_url, now)
        # Other channels (a form, no channel) never queue: the outbox says why as before.
        skipped = [await self.outbox.dispatch(a) for a in batch.actions if not queueable(a)]
        if not self.outbox.gate.on():
            # Held and kept queued: the evidence line says so, nothing else is written.
            held = [await self.outbox.dispatch(a) for a in first]
            return skipped + held, 0
        off = set(request.disabled_brokers)
        brokers_on = [b for b in request.brokers if b.id not in off]
        result = await letters_pass(
            household=household,
            brokers_on=brokers_on,
            mode=self.mode,
            ledger=ledger,
            outbox=self.outbox,
            requester=self.requester,
            now=now,
            evidence=self.outbox.evidence,
        )
        self.notes.extend(result.notes)
        actions = skipped + result.actions
        if result.busy:
            actions += [
                a.model_copy(update={"status_reason": "letters pass busy; stays queued"})
                for a in first
            ]
            return actions, len(first)
        return actions, result.waiting


def build_workflow(
    *,
    scout: ScoutAgent,
    matcher: MatchAgent,
    requester: RequestAgent,
    outbox: Outbox,
    evidence: EvidenceLog,
    checkpoint_dir: Path | None = None,
    ledger: Ledger | None = None,
    letter_mode: LetterMode = LetterMode.MATCHED,
    notes: list[str] | None = None,
    clock: Callable[[], datetime] = utcnow,
) -> Workflow:
    s = ScoutExecutor(scout, evidence)
    m = MatchExecutor(matcher, evidence)
    r = RequestExecutor(requester)
    o = OutboxExecutor(outbox, ledger, requester, letter_mode, notes, clock)
    storage = None
    if checkpoint_dir is not None:
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        storage = FileCheckpointStorage(checkpoint_dir, allowed_checkpoint_types=CHECKPOINT_TYPES)
    return (
        WorkflowBuilder(name="removal-cycle", start_executor=s, checkpoint_storage=storage)
        .add_chain([s, m, r, o])
        .build()
    )


def clear_checkpoints(checkpoint_dir: Path) -> int:
    """Delete a finished cycle's checkpoints. They hold the household's personal data."""
    removed = 0
    for f in checkpoint_dir.glob("*.json"):
        f.unlink()
        removed += 1
    return removed


async def run_cycle(workflow: Workflow, request: CycleRequest) -> CycleReport:
    result = await workflow.run(request)
    outputs = result.get_outputs()
    if not outputs or not isinstance(outputs[-1], CycleReport):
        raise RuntimeError("workflow ended without a cycle report")
    return outputs[-1]
