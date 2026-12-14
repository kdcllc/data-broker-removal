"""Scout agent: finds each family member's listings on each broker.

Searching goes through a ``SiteSearcher``. This goal ships the fixture searcher used by
tests and dry runs; the Playwright browser worker (a Container Apps job) is the next
goal and plugs in behind the same protocol.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from dbr.models import Broker, CycleRequest, Listing, PersonProfile, ScoutResult


class SiteSearcher(Protocol):
    async def search(
        self, household_id: str, broker: Broker, person: PersonProfile
    ) -> list[Listing]: ...


def _names(person: PersonProfile) -> set[str]:
    return {" ".join(n.lower().split()) for n in [person.full_name, *person.other_names]}


class FixtureSearcher:
    """Reads saved search results from ``<dir>/<broker_id>.json``. No network."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    async def search(
        self, household_id: str, broker: Broker, person: PersonProfile
    ) -> list[Listing]:
        path = self.directory / f"{broker.id}.json"
        if not path.exists():
            return []
        rows = json.loads(path.read_text(encoding="utf-8")).get("listings", [])
        wanted = _names(person)
        out: list[Listing] = []
        for row in rows:
            if " ".join(str(row.get("name", "")).lower().split()) not in wanted:
                continue
            out.append(
                Listing(household_id=household_id, person_id=person.id, broker_id=broker.id, **row)
            )
        return out


class ScoutAgent:
    def __init__(self, searcher: SiteSearcher) -> None:
        self.searcher = searcher

    async def scan(self, request: CycleRequest) -> ScoutResult:
        household = request.household
        listings: list[Listing] = []
        skipped = [m.id for m in household.members if not m.may_act]
        for person in household.members:
            if not person.may_act:
                continue
            for broker in request.brokers:
                listings.extend(await self.searcher.search(household.id, broker, person))
        return ScoutResult(request=request, listings=listings, skipped_people=skipped)
