"""Records passed between the agents.

Every record carries ``household_id``. A household is the tenant: today it is the
owner's own family; later, on the platform, each customer gets one. Keeping the key on
every record now means the platform needs no data migration.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
StateCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]


def utcnow() -> datetime:
    return datetime.now(UTC)


class Consent(StrEnum):
    """Why we may act for this person. Each family member's data belongs to them."""

    SELF = "self"  # the household owner, acting for themself
    AGREED = "agreed"  # an adult family member who agreed to this
    GUARDIAN = "guardian"  # a minor, acted for by their parent or guardian
    NONE = "none"  # not recorded: the agents skip this person


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Address(_Record):
    city: str
    state: StateCode
    street: str | None = None
    postal_code: str | None = None


class PersonProfile(_Record):
    """One family member. Real values live outside the repo (local file or Key Vault)."""

    id: Slug
    full_name: str
    other_names: list[str] = Field(default_factory=list)
    birth_year: int | None = Field(default=None, ge=1900, le=2100)
    addresses: list[Address] = Field(default_factory=list)
    phones: list[str] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list)
    relatives: list[str] = Field(default_factory=list)
    consent: Consent = Consent.NONE

    @property
    def may_act(self) -> bool:
        return self.consent is not Consent.NONE

    @property
    def states(self) -> set[str]:
        return {a.state for a in self.addresses}


class Household(_Record):
    """The tenant. Owner and family today; a customer account on the platform later."""

    id: Slug
    residence_state: StateCode
    contact_email: str | None = None  # the alias mailbox requests ask brokers to reply to
    members: list[PersonProfile]

    def member(self, person_id: str) -> PersonProfile:
        for m in self.members:
            if m.id == person_id:
                return m
        raise KeyError(person_id)


class BrokerKind(StrEnum):
    PEOPLE_SEARCH = "people_search"
    REGISTERED_BROKER = "registered_broker"


class Hurdle(StrEnum):
    CAPTCHA = "captcha"
    PHONE = "phone"
    ID_UPLOAD = "id_upload"
    EMAIL_LINK = "email_link"
    ACCOUNT = "account"


class BrokerTier(StrEnum):
    PEOPLE_SEARCH = "people_search"
    LARGEST = "largest"
    OTHER = "other"


_HOST_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$"
)


class Broker(_Record):
    id: Slug
    name: str
    domain: str
    kind: BrokerKind
    privacy_email: str | None = None
    opt_out_url: str | None = None
    hurdles: list[Hurdle] = Field(default_factory=list)
    tier: BrokerTier | None = None  # derived from ``kind`` when not given
    default_off: bool = False
    # Domain of ``privacy_email`` when it is not ``domain`` or a subdomain of it.
    mail_domain: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _derive_tier(cls, data: object) -> object:
        if isinstance(data, dict) and data.get("tier") is None:
            kind = data.get("kind")
            data = dict(data)
            data["tier"] = (
                BrokerTier.PEOPLE_SEARCH
                if kind in (BrokerKind.PEOPLE_SEARCH, "people_search")
                else BrokerTier.OTHER
            )
        return data

    @model_validator(mode="after")
    def _check_mail_domain(self) -> Broker:
        if self.mail_domain is not None and not _HOST_RE.fullmatch(self.mail_domain):
            raise ValueError("mail_domain must be a lowercase host name")
        return self


class Listing(_Record):
    """A record a broker shows. Its text came from the broker's site: untrusted data."""

    household_id: Slug
    person_id: Slug
    broker_id: Slug
    url: str
    name: str
    age: int | None = None
    locations: list[str] = Field(default_factory=list)  # "City, ST"
    phones: list[str] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list)
    relatives: list[str] = Field(default_factory=list)
    found_at: datetime = Field(default_factory=utcnow)

    @property
    def key(self) -> str:
        """Stable id for the evidence log, so the log never needs the listing's text."""
        raw = f"{self.broker_id}|{self.person_id}|{self.url}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


def direct_key(household_id: str, person_id: str, broker_id: str) -> str:
    """Request key of a direct letter (a listing letter's key is ``Listing.key``)."""
    raw = f"direct|{household_id}|{person_id}|{broker_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class Decision(StrEnum):
    FILE = "file"  # confident it is this person: request removal
    SKIP = "skip"  # confident it is someone else
    RECHECK = "recheck"  # not sure: leave it, look again next cycle


class MatchResult(_Record):
    household_id: Slug
    person_id: Slug
    listing: Listing
    score: float = Field(ge=0.0, le=1.0)
    decision: Decision
    decided_by: str  # "rules" or "model"
    reasons: list[str] = Field(default_factory=list)


class LegalBasis(StrEnum):
    CCPA = "ccpa"
    STATE_PRIVACY_LAW = "state_privacy_law"
    VOLUNTARY = "voluntary"


class Channel(StrEnum):
    EMAIL = "email"
    WEB_FORM = "web_form"
    NONE = "none"


class ActionStatus(StrEnum):
    HELD = "held"  # ready, waiting for the send gate
    SENT = "sent"
    SKIPPED = "skipped"
    FAILED = "failed"


class LetterKind(StrEnum):
    LISTING = "listing"
    DIRECT = "direct"
    REMINDER = "reminder"
    ANSWER_ID = "answer_id"
    ANSWER_FORM = "answer_form"
    ANSWER_DETAILS = "answer_details"
    ANSWER_REFUSED = "answer_refused"
    FINAL_NOTICE = "final_notice"
    RELISTED = "relisted"


FIRST_LETTERS: frozenset[LetterKind] = frozenset({LetterKind.LISTING, LetterKind.DIRECT})


class LetterMode(StrEnum):
    MATCHED = "matched"
    DIRECT = "direct"


class ReplyDetail(StrEnum):
    ID = "id"
    FORM = "form"
    DETAILS = "details"
    NO_RECORD = "no_record"
    REFUSED = "refused"


class RemovalAction(_Record):
    household_id: Slug
    person_id: Slug
    broker_id: Slug
    listing_key: str
    channel: Channel
    legal_basis: LegalBasis
    to: str | None = None  # email address or form URL
    subject: str
    body: str
    status: ActionStatus = ActionStatus.HELD
    status_reason: str = ""
    letter: LetterKind = LetterKind.LISTING
    listing_url: str | None = None
    law_state: StateCode | None = None  # state whose law the letter cites; None = voluntary


class SearchStatus(StrEnum):
    FOUND = "found"  # the page loaded and showed this person's listings
    NONE = "none"  # the page loaded and showed no listing for this person
    BLOCKED = "blocked"  # a bot check or block page: not solved, not retried
    NO_FLOW = "no_flow"  # no verified search flow for this broker yet
    ERROR = "error"  # anything else went wrong; details stay out of records
    NOT_DUE = "not_due"  # not searched this cycle: its re-scan gap has not passed


class SearchOutcome(_Record):
    """What one search of one broker for one person came to. Ids and a count only."""

    household_id: Slug
    person_id: Slug
    broker_id: Slug
    status: SearchStatus
    count: int = Field(default=0, ge=0)


class SearchReport(_Record):
    """A ``SiteSearcher``'s answer: the listings it found and how the search went."""

    listings: list[Listing] = Field(default_factory=list)
    outcome: SearchOutcome


def search_counts(outcomes: list[SearchOutcome]) -> dict[str, int]:
    """Searches per status, every status present (zero when none)."""
    counts = {str(s): 0 for s in SearchStatus}
    for o in outcomes:
        counts[str(o.status)] += 1
    return counts


class CycleRequest(_Record):
    """Input to one workflow run: one household, one list of brokers."""

    household: Household
    brokers: list[Broker]
    # Brokers the owner turned off for this household: the scout skips them.
    disabled_brokers: list[Slug] = Field(default_factory=list)
    cycle_id: str = Field(default_factory=lambda: utcnow().strftime("%Y%m%dT%H%M%SZ"))


class ScoutResult(_Record):
    request: CycleRequest
    listings: list[Listing]
    skipped_people: list[str] = Field(default_factory=list)  # person ids with no consent
    search_outcomes: list[SearchOutcome] = Field(default_factory=list)


class MatchBatch(_Record):
    request: CycleRequest
    results: list[MatchResult]
    skipped_people: list[str] = Field(default_factory=list)
    search_outcomes: list[SearchOutcome] = Field(default_factory=list)


class ActionBatch(_Record):
    request: CycleRequest
    matches: list[MatchResult]
    actions: list[RemovalAction]
    skipped_people: list[str] = Field(default_factory=list)
    search_outcomes: list[SearchOutcome] = Field(default_factory=list)


class CycleReport(_Record):
    household_id: Slug
    cycle_id: str
    listings_found: int
    filed: int
    skipped: int
    rechecks: int
    actions: list[RemovalAction]
    skipped_people: list[str]
    sending_enabled: bool
    searches: dict[str, int] = Field(default_factory=dict)  # search status -> count
    waiting: int = 0  # letters queued for a later day

    def summary_lines(self) -> list[str]:
        """Ids and counts only: safe to print and to log."""
        held = sum(a.status is ActionStatus.HELD for a in self.actions)
        sent = sum(a.status is ActionStatus.SENT for a in self.actions)
        lines = [
            f"household {self.household_id} · cycle {self.cycle_id}",
            f"listings found {self.listings_found} · to remove {self.filed} · "
            f"not them {self.skipped} · recheck {self.rechecks}",
            f"requests held {held} · sent {sent} · sending "
            + ("on" if self.sending_enabled else "off"),
        ]
        if self.searches:
            lines.append("searches " + " · ".join(f"{k} {v}" for k, v in self.searches.items()))
        for a in self.actions:
            lines.append(
                f"  {a.person_id} @ {a.broker_id}: {a.channel} {a.legal_basis} -> {a.status}"
                + (f" ({a.status_reason})" if a.status_reason else "")
            )
        if self.skipped_people:
            lines.append("no consent recorded, skipped: " + ", ".join(self.skipped_people))
        return lines


class ReplyKind(StrEnum):
    """What a mail in the household's alias mailbox says. See ``dbr.agents.inbox``."""

    CONFIRMED = "confirmed"  # an authenticated broker mail says the removal is done
    NEEDS_CONFIRMATION = "needs_confirmation"  # asks for a click on a confirmation link
    NEEDS_INFO = "needs_info"  # asks for more: an ID copy, a phone check, other details
    REJECTED = "rejected"  # won't remove, or found nothing to remove
    AUTO_REPLY = "auto_reply"  # an acknowledgement or out-of-office reply
    UNKNOWN = "unknown"  # the rules (and model, if any) could not tell: rechecked later
    UNRELATED = "unrelated"  # not from a catalog broker's domain: nothing is done
    SUSPICIOUS = "suspicious"  # failed SPF or DMARC, or a forged From: not believed
    # A broker mail whose sender was not proven (no trusted Authentication-Results pass)
    # says the removal is done. Not believed as "confirmed": the follow-up goes on.
    UNVERIFIED_CONFIRMED = "unverified_confirmed"


class LinkStatus(StrEnum):
    HELD = "held"  # a confirmation link is waiting for the send gate
    OPENED = "opened"  # loaded once on the broker's domain, 2xx
    FAILED = "failed"  # the load failed or left the broker's domain
    NO_LINK = "no_link"  # asked for a confirmation, but no https link on its domain
    SKIPPED = "skipped"  # model-only confirmation, or an unauthenticated sender
    EXPIRED = "expired"  # held or unknown past the recheck limit: not read again


class InboxResult(_Record):
    """One mail read from the alias mailbox. Ids and statuses only: no address, name,
    body or URL."""

    household_id: Slug
    broker_id: Slug | None
    message_key: str  # sha256 of the Message-ID (or the raw mail), 16 hex characters
    ref: str | None = None  # the "[ref ...]" token from the subject: a listing key prefix
    kind: ReplyKind
    decided_by: str = "rules"  # "rules" or "model"
    link_status: LinkStatus | None = None
    link_reason: str = ""  # a fixed reason from our code, never text from the mail
    rechecked: bool = False  # looked at again (unknown, or a link held for the gate)
    detail: ReplyDetail | None = None
    verified: bool = False
    # A confirmation mail with no ref in its subject, tied to the household's one open
    # recent request to that broker (dbr.agents.inbox): that request's ref. Recorded
    # only; it is never given to the ledger as the mail's ref.
    matched_ref: str | None = None


def inbox_counts(results: list[InboxResult]) -> tuple[dict[str, int], dict[str, int]]:
    """Mails per kind and links per status, every value present (zero when none)."""
    kinds = {str(k): 0 for k in ReplyKind}
    links = {str(s): 0 for s in LinkStatus}
    for r in results:
        kinds[str(r.kind)] += 1
        if r.link_status is not None:
            links[str(r.link_status)] += 1
    return kinds, links
