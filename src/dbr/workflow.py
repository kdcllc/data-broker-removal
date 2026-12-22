"""One removal cycle as a Microsoft Agent Framework graph workflow.

start -> outbox, checkpointed after each step. Nothing resumes a
cycle from its checkpoints: a cycle that stops is not picked up again, and the next run
starts a fresh cycle (the request ledger, not the checkpoints, keeps a letter from going
twice). No step visits a broker site: the cycle writes direct letters only. Every step
writes the evidence log. No step waits for a person: the only gate is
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
from dbr.agents.request import RequestAgent
from dbr.evidence import EvidenceLog
from dbr.followups import letters_pass
from dbr.ledger import Ledger
from dbr.letters import channel_for
from dbr.models import (
    ActionBatch,
    ActionStatus,
    Channel,
    CycleReport,
    CycleRequest,
    LetterKind,
    RemovalAction,
    direct_key,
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


class StartExecutor(Executor):
    """Records what this cycle will not touch (brokers turned off, people without consent)
    and the cycle's size, then hands the request on. It visits no site."""

    def __init__(self, evidence: EvidenceLog) -> None:
        super().__init__(id="start")
        self.evidence = evidence

    @handler
    async def run(self, request: CycleRequest, ctx: WorkflowContext[ActionBatch]) -> None:
        in_catalog = {b.id: b for b in request.brokers}
        off = sorted(set(request.disabled_brokers) & in_catalog.keys())
        if off:
            # One line: the ids the owner turned off, and only a count of the brokers
            # that are off by default. These brokers are not written to.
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
        skipped = [m.id for m in request.household.members if not m.may_act]
        for person_id in skipped:
            self.evidence.write(
                "consent",
                cycle_id=request.cycle_id,
                person_id=person_id,
                status="skipped: no consent recorded",
            )
        # Ids and counts only.
        self.evidence.write(
            "cycle",
            cycle_id=request.cycle_id,
            members=len(request.household.members),
            brokers=len(request.brokers),
        )
        await ctx.send_message(ActionBatch(request=request, skipped_people=skipped))


class OutboxExecutor(Executor):
    """Queues this cycle's direct letters in the ledger (each consenting member x each
    enabled broker with an email channel), then runs one letters pass: due follow-ups,
    then queued letters, until the daily limit. Without a ledger the actions go straight
    to the outbox (which holds them: no request ledger)."""

    def __init__(
        self,
        outbox: Outbox,
        ledger: Ledger | None,
        requester: RequestAgent,
        notes: list[str] | None,
        clock: Callable[[], datetime],
    ) -> None:
        super().__init__(id="outbox")
        self.outbox = outbox
        self.ledger = ledger
        self.requester = requester
        self.notes = notes if notes is not None else []
        self.clock = clock

    @handler
    async def run(self, batch: ActionBatch, ctx: WorkflowContext[None, CycleReport]) -> None:
        waiting = 0
        queued = 0
        if self.ledger is None:
            done = [await self.outbox.dispatch(a) for a in batch.actions]
        else:
            done, waiting, queued = await self._with_ledger(batch, self.ledger)
        await ctx.yield_output(
            CycleReport(
                household_id=batch.request.household.id,
                cycle_id=batch.request.cycle_id,
                members=len(batch.request.household.members),
                brokers_enabled=len(batch.request.brokers),
                queued=queued,
                actions=done,
                skipped_people=batch.skipped_people,
                sending_enabled=self.outbox.sending_enabled,
                waiting=waiting,
            )
        )

    def _direct_actions(self, batch: ActionBatch, ledger: Ledger) -> list[RemovalAction]:
        """One direct letter per consenting member and enabled broker with an email channel."""
        household = batch.request.household
        threads = ledger.threads()
        legacy = ledger.legacy_blocked_pairs()  # the ledger's own rule, read once
        out = []
        for person in household.members:
            for broker in batch.request.brokers:  # the start step dropped the off ones
                if channel_for(broker)[0] is not Channel.EMAIL:
                    continue
                pair = (person.id, broker.id)
                own = direct_key(household.id, person.id, broker.id)
                if pair in legacy or any(
                    (t.person_id, t.broker_id) == pair
                    and t.kind is LetterKind.DIRECT
                    and not (t.key == own and t.state.value == "queued")
                    for t in threads
                ):
                    continue
                try:
                    out.append(self.requester.compose_direct(household, broker, person.id))
                except ValueError:
                    break  # consent the direct letter does not cover: skip this member
        return out

    async def _with_ledger(
        self, batch: ActionBatch, ledger: Ledger
    ) -> tuple[list[RemovalAction], int, int]:
        now = self.clock()
        request = batch.request
        household = request.household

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
            return skipped + held, 0, len(first)
        off = set(request.disabled_brokers)
        brokers_on = [b for b in request.brokers if b.id not in off]
        result = await letters_pass(
            household=household,
            brokers_on=brokers_on,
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
            return actions, len(first), len(first)
        return actions, result.waiting, len(first)


def build_workflow(
    *,
    requester: RequestAgent,
    outbox: Outbox,
    evidence: EvidenceLog,
    checkpoint_dir: Path | None = None,
    ledger: Ledger | None = None,
    notes: list[str] | None = None,
    clock: Callable[[], datetime] = utcnow,
) -> Workflow:
    s = StartExecutor(evidence)
    o = OutboxExecutor(outbox, ledger, requester, notes, clock)
    storage = None
    if checkpoint_dir is not None:
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        storage = FileCheckpointStorage(checkpoint_dir, allowed_checkpoint_types=CHECKPOINT_TYPES)
    return (
        WorkflowBuilder(name="removal-cycle", start_executor=s, checkpoint_storage=storage)
        .add_chain([s, o])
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
