"""Search flows: how to load and read one broker's search-results page.

A flow is configuration, not code: a URL template and, where known, CSS selectors. Every
real broker's flow must be captured and verified against that broker's live site before
it is added to the bundled ``search_flows.yaml``; until then the searcher records
``no_flow`` for that broker.

URL safety: a flow's URL must be https and its host must be the broker's catalog
``domain`` or a subdomain of it. This is checked when flows are loaded against the
catalog (``ValueError``) and again for every built URL at search time (an ``error``
outcome), so a bad flow can never send the browser anywhere else.
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum
from importlib import resources
from pathlib import Path
from string import Formatter
from urllib.parse import quote, urljoin, urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from dbr.models import Broker, PersonProfile, Slug

# A plain ASCII hostname. Anything else (backslashes, spaces, control characters,
# percent-escapes) is rejected, because browsers and urlsplit can disagree on the host.
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")


def _unsafe_chars(url: str) -> bool:
    return any(c == "\\" or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)


PLACEHOLDERS = frozenset({"first", "last", "full", "state", "city"})

DEFAULT_BLOCK_MARKERS = (
    "captcha",
    "are you a robot",
    "access denied",
    "verify you are human",
    "cf-challenge",
    "unusual traffic",
    "request blocked",
)


class Selectors(BaseModel):
    """CSS selectors, each applied inside one result card (``card``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    card: str
    name: str
    age: str | None = None
    location: str | None = None
    phone: str | None = None
    relative: str | None = None
    link: str | None = None


class SearchFlow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    broker_id: Slug
    url_template: str
    selectors: Selectors | None = None
    # Lowercase substrings that mean a bot check or a block page. A flow that gives its
    # own list replaces the defaults.
    block_markers: list[str] = Field(default_factory=lambda: list(DEFAULT_BLOCK_MARKERS))
    max_cards: int = Field(default=25, ge=1, le=100)

    @field_validator("block_markers")
    @classmethod
    def _lower(cls, v: list[str]) -> list[str]:
        markers = [m.strip().lower() for m in v if m.strip()]
        if not markers:
            raise ValueError("block_markers must not be empty")
        return markers

    @field_validator("url_template")
    @classmethod
    def _template(cls, v: str) -> str:
        fields = {f for _, f, _, _ in Formatter().parse(v) if f is not None}
        unknown = fields - PLACEHOLDERS
        if unknown:
            raise ValueError(f"unknown placeholders {sorted(unknown)}")
        if _unsafe_chars(v):
            raise ValueError("url_template has a backslash, space or control character")
        parts = urlsplit(v)
        if parts.scheme != "https":
            raise ValueError("url_template must be https")
        if "{" in parts.netloc or "}" in parts.netloc or "@" in parts.netloc:
            raise ValueError("url_template host must be fixed")
        if not HOST_RE.match((parts.hostname or "").lower()):
            raise ValueError("url_template host must be a plain hostname")
        _ = parts.port  # raises ValueError on a malformed port
        return v

    @property
    def host(self) -> str:
        return (urlsplit(self.url_template).hostname or "").lower()

    def build_url(self, person: PersonProfile) -> str:
        """The results-page URL for one person. Every value is URL-encoded."""
        words = person.full_name.split()
        first_address = person.addresses[0] if person.addresses else None
        values = {
            "first": words[0] if words else "",
            "last": words[-1] if words else "",
            "full": " ".join(words),
            "state": first_address.state if first_address else "",
            "city": first_address.city if first_address else "",
        }
        return self.url_template.format_map({k: quote(v, safe="") for k, v in values.items()})


class SkipReason(StrEnum):
    CAPTCHA = "captcha"
    LOGIN = "login"
    BLOCKED = "blocked"
    PAYWALL = "paywall"
    NO_SEARCH = "no_search"


class SkippedBroker(BaseModel):
    """A broker whose search page could not be captured: recorded, never searched."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    broker_id: Slug
    reason: SkipReason
    checked: date
    note: str = Field(default="", max_length=200)

    @field_validator("note")
    @classmethod
    def _single_line(cls, v: str) -> str:
        if "\n" in v or "\r" in v:
            raise ValueError("note must be a single line")
        return v


def host_allowed(url: str, domain: str) -> bool:
    """True when ``url`` is https on ``domain`` or one of its subdomains."""
    if _unsafe_chars(url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    if not HOST_RE.match(host):
        return False
    d = domain.lower().strip().rstrip(".")
    if parts.scheme != "https" or not host or not d or parts.username or parts.password:
        return False
    return host == d or host.endswith("." + d)


def resolve_link(link: str | None, page_url: str, domain: str) -> str:
    """A listing's own URL if it stays on the broker's domain, else the results page."""
    if link:
        try:
            joined = urljoin(page_url, link.strip())
        except ValueError:
            joined = ""
        if joined and host_allowed(joined, domain):
            return joined
    return page_url


def _read_raw(path: Path | None) -> dict:
    if path is None:
        text = resources.files("dbr.catalog").joinpath("search_flows.yaml").read_text("utf-8")
    else:
        text = path.read_text("utf-8")
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ValueError("search flows file is not valid YAML") from exc
    if not isinstance(raw, dict):
        raise ValueError("search flows file must be a mapping with a 'flows' list")
    return raw


def _skipped_from(raw: dict) -> dict[str, SkippedBroker]:
    skipped: dict[str, SkippedBroker] = {}
    for item in raw.get("skipped") or []:
        entry = SkippedBroker.model_validate(item)
        if entry.broker_id in skipped:
            raise ValueError(f"duplicate skipped broker {entry.broker_id}")
        skipped[entry.broker_id] = entry
    return skipped


def load_skipped(
    path: Path | None = None, brokers: list[Broker] | None = None
) -> dict[str, SkippedBroker]:
    """Read the ``skipped:`` list (bundled file by default). With ``brokers``, check ids."""
    skipped = _skipped_from(_read_raw(path))
    if brokers is not None:
        known = {b.id for b in brokers}
        for broker_id in skipped:
            if broker_id not in known:
                raise ValueError(f"skipped broker {broker_id}: not in the catalog")
    return skipped


def load_flows(
    path: Path | None = None, brokers: list[Broker] | None = None
) -> dict[str, SearchFlow]:
    """Read flows (bundled by default). With ``brokers``, check each against the catalog."""
    raw = _read_raw(path)
    flows: dict[str, SearchFlow] = {}
    for item in raw.get("flows") or []:
        flow = SearchFlow.model_validate(item)
        if flow.broker_id in flows:
            raise ValueError(f"duplicate search flow for {flow.broker_id}")
        flows[flow.broker_id] = flow
    both = sorted(set(flows) & set(_skipped_from(raw)))
    if both:
        raise ValueError(f"broker {both[0]} is in both flows and skipped")
    if brokers is not None:
        catalog = {b.id: b for b in brokers}
        for flow in flows.values():
            broker = catalog.get(flow.broker_id)
            if broker is None:
                raise ValueError(f"search flow for {flow.broker_id}: not in the catalog")
            if not host_allowed(f"https://{flow.host}/", broker.domain):
                raise ValueError(f"search flow for {flow.broker_id}: host is not the broker's")
    return flows
