"""Scout agent: finds each family member's listings on each broker.

Searching goes through a ``SiteSearcher``. Three ship: the fixture searcher for tests
and dry runs, and ``dbr.search.BrowserSearcher``, which loads one broker results page
per person per broker, from saved pages (``SavedPageFetcher``) or a headless browser
(``PlaywrightFetcher``). Every search answers with a ``SearchReport``: the listings and
an outcome (found, none, blocked, no_flow, error) that holds ids and a count only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from dbr.models import (
    Broker,
    CycleRequest,
    Listing,
    PersonProfile,
    ScoutResult,
    SearchOutcome,
    SearchReport,
    SearchStatus,
)

if TYPE_CHECKING:
    from dbr.search.rescan import RescanPolicy


class SiteSearcher(Protocol):
    async def search(
        self, household_id: str, broker: Broker, person: PersonProfile
    ) -> SearchReport: ...


def normalize_name(name: str) -> str:
    return " ".join(str(name).lower().split())


def person_names(person: PersonProfile) -> set[str]:
    return {normalize_name(n) for n in [person.full_name, *person.other_names]}


def make_report(
    household_id: str,
    broker: Broker,
    person: PersonProfile,
    listings: list[Listing],
    status: SearchStatus | None = None,
) -> SearchReport:
    """A report whose status is ``found``/``none`` from the listings unless given."""
    if status is None:
        status = SearchStatus.FOUND if listings else SearchStatus.NONE
    outcome = SearchOutcome(
        household_id=household_id,
        person_id=person.id,
        broker_id=broker.id,
        status=status,
        count=len(listings),
    )
    return SearchReport(listings=listings, outcome=outcome)


class FixtureSearcher:
    """Reads saved search results from ``<dir>/<broker_id>.json``. No network."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    async def search(
        self, household_id: str, broker: Broker, person: PersonProfile
    ) -> SearchReport:
        path = self.directory / f"{broker.id}.json"
        if not path.exists():
            return make_report(household_id, broker, person, [])
        rows = json.loads(path.read_text(encoding="utf-8")).get("listings", [])
        wanted = person_names(person)
        out: list[Listing] = []
        for row in rows:
            if normalize_name(row.get("name", "")) not in wanted:
                continue
            out.append(
                Listing(household_id=household_id, person_id=person.id, broker_id=broker.id, **row)
            )
        return make_report(household_id, broker, person, out)


class ScoutAgent:
    def __init__(self, searcher: SiteSearcher, rescan: RescanPolicy | None = None) -> None:
        self.searcher = searcher
        self.rescan = rescan

    async def scan(self, request: CycleRequest) -> ScoutResult:
        household = request.household
        listings: list[Listing] = []
        outcomes: list[SearchOutcome] = []
        skipped = [m.id for m in household.members if not m.may_act]
        for person in household.members:
            if not person.may_act:
                continue
            for broker in request.brokers:
                if self.rescan is not None and not self.rescan.due(person.id, broker.id):
                    outcomes.append(
                        SearchOutcome(
                            household_id=household.id,
                            person_id=person.id,
                            broker_id=broker.id,
                            status=SearchStatus.NOT_DUE,
                            count=0,
                        )
                    )
                    continue
                report = await self.searcher.search(household.id, broker, person)
                listings.extend(report.listings)
                outcomes.append(report.outcome)
        return ScoutResult(
            request=request, listings=listings, skipped_people=skipped, search_outcomes=outcomes
        )
