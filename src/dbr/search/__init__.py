"""Listing search: find a person's listings on catalog brokers through a search API.

Everything a search returns is untrusted data held in memory only; it is never stored,
logged or acted on (see ``dbr.sightings`` for what is kept: URL and match only).
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict


class SearchHit(BaseModel):
    """One search result. Untrusted: page text from a third party, in memory only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    title: str = ""
    content: str = ""
    raw_content: str | None = None


class Query(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    include_domains: tuple[str, ...] = ()


class SearchError(RuntimeError):
    """A search failed. The message never holds a key or a query."""


class SearchClient(Protocol):
    def search(self, query: Query) -> list[SearchHit]: ...


__all__ = ["Query", "SearchClient", "SearchError", "SearchHit"]
