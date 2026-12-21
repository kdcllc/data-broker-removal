"""Request agent: writes the removal request for each listing the match agent filed.

Letters come from fixed templates, not from a model, so they can never promise, claim
or cite something untrue. The contact address always comes from the broker catalog,
never from the listing's own text. The subject ends with ``[ref <first ten hex characters
of the listing key>]``, which the Inbox agent reads back from a broker's reply.

Registered data brokers get a request for each family member without a listing
(``registry``): they hold data with no people-search page to find first. People-search
brokers still get one only for a listing the match agent filed.

The letter itself is composed in ``dbr.letters`` (shared with the web UI's previews, which
must never import an agent): the fixed core from code and the owner's own intro and
closing around it, checked there.
"""

from __future__ import annotations

from collections.abc import Collection

from dbr.letters import LetterWording, compose_request, registry_requests
from dbr.models import Broker, Household, MatchResult, RemovalAction


class RequestAgent:
    def __init__(self, wording: LetterWording | None = None) -> None:
        self.wording = wording or LetterWording()

    def compose(self, household: Household, broker: Broker, match: MatchResult) -> RemovalAction:
        return compose_request(household, broker, match, self.wording)

    def registry(
        self, household: Household, brokers: list[Broker], disabled: Collection[str] = ()
    ) -> list[RemovalAction]:
        """One request per person who may be acted for, per registered broker that is on,
        covers the household's state and has a removal email (``dbr.letters``)."""
        return registry_requests(household, brokers, set(disabled), self.wording)
