"""Request agent: writes the removal request for each listing the match agent filed.

Letters come from fixed templates, not from a model, so they can never promise, claim
or cite something untrue. The contact address always comes from the broker catalog,
never from the listing's own text. The subject ends with ``[ref <first ten hex characters
of the listing key>]``, which the Inbox agent reads back from a broker's reply.

The letter itself is composed in ``dbr.letters`` (shared with the web UI's previews, which
must never import an agent): the fixed core from code and the owner's own intro and
closing around it, checked there.
"""

from __future__ import annotations

from datetime import datetime

from dbr.letters import (
    LetterWording,
    ThreadFacts,
    compose_direct,
    compose_followup,
    compose_request,
)
from dbr.models import Broker, Household, LetterKind, MatchResult, RemovalAction


class RequestAgent:
    def __init__(self, wording: LetterWording | None = None) -> None:
        self.wording = wording or LetterWording()

    def compose(self, household: Household, broker: Broker, match: MatchResult) -> RemovalAction:
        return compose_request(household, broker, match, self.wording)

    def compose_direct(self, household: Household, broker: Broker, person_id: str) -> RemovalAction:
        return compose_direct(household, broker, person_id, self.wording)

    def compose_followup(
        self,
        kind: LetterKind,
        household: Household,
        broker: Broker,
        facts: ThreadFacts,
        now: datetime,
    ) -> RemovalAction:
        return compose_followup(kind, household, broker, facts, now)
