"""``BrowserSearcher``: the Scout's live ``SiteSearcher``.

One page load per person per broker per cycle, and nothing more: no link is followed,
no bot check is solved or retried, and no exception escapes. Each search ends in a
``SearchOutcome`` that holds ids, a status and a count only.

* no flow for the broker, or a flow without selectors and no extractor agent: ``no_flow``
  (nothing is loaded);
* HTTP 403 or 429, or a block marker in the page: ``blocked``;
* any other non-2xx status, a fetch or extraction failure, or a URL off the broker's
  domain (built or after a redirect): ``error``;
* otherwise rows whose name matches one of the person's names become listings:
  ``found`` or ``none``.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from dbr.agents.scout import make_report, normalize_name, person_names
from dbr.models import Broker, Listing, PersonProfile, SearchReport, SearchStatus
from dbr.search.extract import (
    BLOCK_STATUSES,
    ExtractedRow,
    block_reason,
    extract_with_model,
    extract_with_selectors,
)
from dbr.search.fetch import PageFetcher
from dbr.search.flows import SearchFlow, host_allowed, resolve_link


class BrowserSearcher:
    def __init__(
        self,
        fetcher: PageFetcher,
        flows: dict[str, SearchFlow],
        extractor_agent: Any | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.flows = flows
        self.extractor_agent = extractor_agent

    async def search(
        self, household_id: str, broker: Broker, person: PersonProfile
    ) -> SearchReport:
        def report(status: SearchStatus) -> SearchReport:
            return make_report(household_id, broker, person, [], status)

        flow = self.flows.get(broker.id)
        if flow is None or (flow.selectors is None and self.extractor_agent is None):
            return report(SearchStatus.NO_FLOW)
        try:
            url = flow.build_url(person)
        except (ValueError, KeyError, IndexError):
            return report(SearchStatus.ERROR)
        if not host_allowed(url, broker.domain):
            return report(SearchStatus.ERROR)
        try:
            page = await self.fetcher.fetch(url, domain=broker.domain)
        except Exception:  # noqa: BLE001 - a failed load is an outcome, never a crash
            return report(SearchStatus.ERROR)

        html = page.html or ""
        if page.status in BLOCK_STATUSES:
            return report(SearchStatus.BLOCKED)
        if not 200 <= page.status < 300 or not host_allowed(page.url, broker.domain):
            return report(SearchStatus.ERROR)
        if block_reason(page.status, html, flow.block_markers, None) is not None:
            return report(SearchStatus.BLOCKED)

        try:
            if flow.selectors is not None:
                rows = extract_with_selectors(html, flow)
            else:
                rows = await extract_with_model(self.extractor_agent, html, flow)
        except Exception:  # noqa: BLE001 - parser or model failure: record, move on
            return report(SearchStatus.ERROR)

        if block_reason(page.status, html, flow.block_markers, len(rows)) is not None:
            return report(SearchStatus.BLOCKED)
        listings = self._listings(household_id, broker, person, rows, page.url)
        return make_report(household_id, broker, person, listings)

    @staticmethod
    def _listings(
        household_id: str,
        broker: Broker,
        person: PersonProfile,
        rows: list[ExtractedRow],
        page_url: str,
    ) -> list[Listing]:
        wanted = person_names(person)
        out: list[Listing] = []
        for row in rows:
            if normalize_name(row.name) not in wanted:
                continue
            try:
                out.append(
                    Listing(
                        household_id=household_id,
                        person_id=person.id,
                        broker_id=broker.id,
                        url=resolve_link(row.link, page_url, broker.domain),
                        name=row.name,
                        age=row.age,
                        locations=row.locations,
                        phones=row.phones,
                        relatives=row.relatives,
                    )
                )
            except ValidationError:
                continue
        return out
