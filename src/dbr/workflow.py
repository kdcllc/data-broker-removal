"""One removal cycle as a Microsoft Agent Framework graph workflow.

scout -> match -> request -> outbox, checkpointed after each step so a Container Apps
job can stop and the next run can resume. Every step writes the evidence log. No step
waits for a person: the only gate is the send gate in the outbox, which stays off until
the owner turns it on.

Checkpoints hold the household's personal data (they carry the cycle's messages), so they
live only in the data directory (an encrypted volume on Azure) and are cleared once a
cycle finishes.
"""

from __future__ import annotations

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
from dbr.models import (
    ActionBatch,
    CycleReport,
    CycleRequest,
    Decision,
    MatchBatch,
    ScoutResult,
    search_counts,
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
        off = sorted(set(request.disabled_brokers) & {b.id for b in request.brokers})
        if off:
            # One line, ids only: these brokers are not searched, matched or written to.
            self.evidence.write(
                "brokers",
                cycle_id=request.cycle_id,
                status="skipped: turned off for this household",
                broker_ids=off,
            )
            request = request.model_copy(
                update={"brokers": [b for b in request.brokers if b.id not in off]}
            )
        result = await self.scout.scan(request)
        for outcome in result.search_outcomes:
            # Ids, a status and a count: never listing text, names, URLs or page content.
            self.evidence.write(
                "search",
                cycle_id=request.cycle_id,
                person_id=outcome.person_id,
                broker_id=outcome.broker_id,
                status=str(outcome.status),
                count=outcome.count,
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
    def __init__(self, requester: RequestAgent, evidence: EvidenceLog | None = None) -> None:
        super().__init__(id="request")
        self.requester = requester
        self.evidence = evidence

    @handler
    async def run(self, batch: MatchBatch, ctx: WorkflowContext[ActionBatch]) -> None:
        brokers = {b.id: b for b in batch.request.brokers}
        actions = [
            self.requester.compose(batch.request.household, brokers[m.listing.broker_id], m)
            for m in batch.results
            if m.decision is Decision.FILE
        ]
        # Registered brokers: one request per person, no listing needed.
        registry = self.requester.registry(
            batch.request.household, batch.request.brokers, batch.request.disabled_brokers
        )
        if self.evidence is not None and registry:
            # One line, counts only: each request also gets its own outbox line.
            self.evidence.write(
                "registry",
                cycle_id=batch.request.cycle_id,
                status="requests written",
                count=len(registry),
                broker_count=len({a.broker_id for a in registry}),
            )
        actions.extend(registry)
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
    def __init__(self, outbox: Outbox) -> None:
        super().__init__(id="outbox")
        self.outbox = outbox

    @handler
    async def run(self, batch: ActionBatch, ctx: WorkflowContext[None, CycleReport]) -> None:
        done = [await self.outbox.dispatch(a) for a in batch.actions]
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
            )
        )


def build_workflow(
    *,
    scout: ScoutAgent,
    matcher: MatchAgent,
    requester: RequestAgent,
    outbox: Outbox,
    evidence: EvidenceLog,
    checkpoint_dir: Path | None = None,
) -> Workflow:
    s = ScoutExecutor(scout, evidence)
    m = MatchExecutor(matcher, evidence)
    r = RequestExecutor(requester, evidence)
    o = OutboxExecutor(outbox)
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
