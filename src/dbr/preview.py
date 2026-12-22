"""The letters a cycle would write, and their fingerprint: the web UI's previews and the
send gate's check that the letters did not change since the owner turned sending on.

Built only from the household file, the catalog, the household's settings and the
evidence log: no site is visited, no search is run and nothing is sent. Letters come
from ``dbr.letters.compose_request``, which a cycle's request agent uses too, so the
preview is the letter, word for word, except for the listing's page address.

No listing page is saved anywhere: the evidence log keeps ids and counts only, and a
cycle's results (checkpoints) are cleared when it ends. So the listing block always
shows a placeholder clearly marked "example listing" where a found listing's page
address would be; from the evidence log the preview adds how many listings the latest
cycle marked for removal at each broker (ids and counts only).

``Preview.version`` (``letters_fingerprint``) is a hash of the letters alone: every
composed letter and sample, the people and brokers skipped, from the household file,
the catalog, the broker choices and the wording. It leaves out the counts from the
evidence log, which change while a cycle runs. The Sending page turns sending on only
for the version the owner read, and stores it as ``sending_fingerprint``; the send gate
(``dbr.gate``) holds sending while the fingerprint computed now differs from it.

The previews hold the family's real names and places. They are shown only to the
signed-in owner, rendered escaped, and never logged. The fingerprint is a hash only.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from dbr.legal import state_law
from dbr.letters import (
    FOLLOWUP_KINDS,
    LetterWording,
    ThreadFacts,
    channel_for,
    compose_direct,
    compose_followup,
    compose_request,
    owner_of,
)
from dbr.models import (
    Broker,
    BrokerKind,
    BrokerTier,
    Channel,
    Consent,
    Decision,
    Household,
    LetterKind,
    LetterMode,
    Listing,
    MatchResult,
)

EXAMPLE_BROKER = Broker(
    id="example-broker", name="Example Broker", domain="example.test", kind=BrokerKind.PEOPLE_SEARCH
)

SKIP_NO_CONSENT = "no consent recorded: no letter goes for them"
SKIP_TURNED_OFF = "turned off for this household (Settings, Brokers)"
SKIP_WEB_FORM = (
    "only a web form in the catalog: the browser worker is not built yet, so nothing goes"
)
SKIP_NO_CHANNEL = "no removal email in the catalog yet: nothing goes"
# The dates of the follow-up samples: fixed, so the fingerprint is the same every day.
PAGE_KINDS = (LetterKind.REMINDER, LetterKind.FINAL_NOTICE, LetterKind.RELISTED)
SAMPLE_FIRST = datetime(2026, 1, 1, tzinfo=UTC)
SAMPLE_NOW = datetime(2026, 2, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Letter:
    person_id: str
    person_name: str
    broker_id: str
    broker_name: str
    to: str | None
    subject: str
    body: str
    # Listings the latest cycle marked for removal for this person at this broker.
    marked: int = 0
    kind: str = "listing"


@dataclass
class Preview:
    mode: LetterMode = LetterMode.MATCHED
    letters: list[Letter] = field(default_factory=list)
    # In mode ``direct``: the letters that name no listing, for eligible people.
    direct: list[Letter] = field(default_factory=list)
    # One sample of each follow-up kind per person, to the example broker.
    followups: list[Letter] = field(default_factory=list)
    # Brokers that are merely off by default (not a row each).
    default_off_count: int = 0
    # One letter per person who may be acted for, to an example broker: shown when no
    # enabled broker has a removal email, so the wording can still be read.
    samples: list[Letter] = field(default_factory=list)
    skipped_people: list[tuple[str, str]] = field(default_factory=list)
    skipped_brokers: list[tuple[str, str]] = field(default_factory=list)
    last_cycle: str | None = None

    @property
    def version(self) -> str:
        """A hash of the letters (see the module docstring), for the sending form's stale
        check and the send gate: the owner turns sending on for the letters they read,
        not for letters changed since. The evidence-log counts are left out."""

        def letter(x: Letter) -> dict[str, Any]:
            d = asdict(x)
            d.pop("marked")
            return d

        data: dict[str, Any] = {
            "mode": str(self.mode),
            "default_off": self.default_off_count,
            "direct": [letter(x) for x in self.direct],
            "followups": [letter(x) for x in self.followups],
            "letters": [letter(x) for x in self.letters],
            "samples": [letter(x) for x in self.samples],
            "people": self.skipped_people,
            "brokers": self.skipped_brokers,
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


def example_match(household: Household, person_id: str, broker: Broker) -> MatchResult:
    """A stand-in for a found listing. Its page is a marked placeholder, not an address."""
    listing = Listing(
        household_id=household.id,
        person_id=person_id,
        broker_id=broker.id,
        url=f"[example listing: the page a cycle finds at {broker.name}]",
        name="example listing",
    )
    return MatchResult(
        household_id=household.id,
        person_id=person_id,
        listing=listing,
        score=1.0,
        decision=Decision.FILE,
        decided_by="rules",
    )


def marked_last_cycle(lines: list[dict[str, Any]]) -> tuple[str | None, Counter[tuple[str, str]]]:
    """The latest cycle's id and its "file" decisions per (person, broker), from the
    evidence log's ``match`` lines."""
    matches = [x for x in lines if x.get("step") == "match" and x.get("cycle_id")]
    if not matches:
        return None, Counter()
    last = str(matches[-1]["cycle_id"])
    counts: Counter[tuple[str, str]] = Counter(
        (str(x.get("person_id")), str(x.get("broker_id")))
        for x in matches
        if x["cycle_id"] == last and x.get("decision") == str(Decision.FILE)
    )
    return last, counts


def build_preview(
    household: Household,
    brokers: list[Broker],
    disabled: set[str],
    wording: LetterWording,
    lines: list[dict[str, Any]] | None = None,
    mode: LetterMode = LetterMode.MATCHED,
) -> Preview:
    """``disabled`` is every broker that is off, default-off ones included
    (``HouseholdSettings.brokers_off``)."""
    last, marked = marked_last_cycle(lines or [])
    preview = Preview(mode=mode, last_cycle=last)
    people = [m for m in household.members if m.may_act]
    preview.skipped_people = [
        (m.full_name, SKIP_NO_CONSENT) for m in household.members if not m.may_act
    ]
    enabled: list[Broker] = []
    for b in brokers:
        channel, _ = channel_for(b)
        if b.id in disabled and b.default_off:
            preview.default_off_count += 1
        elif b.id in disabled:
            preview.skipped_brokers.append((b.name, SKIP_TURNED_OFF))
        elif channel is Channel.WEB_FORM:
            preview.skipped_brokers.append((b.name, SKIP_WEB_FORM))
        elif channel is Channel.NONE:
            preview.skipped_brokers.append((b.name, SKIP_NO_CHANNEL))
        else:
            enabled.append(b)
    for person in people:
        for b in enabled:
            action = compose_request(household, b, example_match(household, person.id, b), wording)
            preview.letters.append(
                Letter(
                    person.id,
                    person.full_name,
                    b.id,
                    b.name,
                    action.to,
                    action.subject,
                    action.body,
                    marked[(person.id, b.id)],
                )
            )
    if mode is LetterMode.DIRECT:
        adults = [m for m in people if m.consent in (Consent.SELF, Consent.AGREED)]
        for person in adults:
            for b in enabled:
                if b.tier not in (BrokerTier.PEOPLE_SEARCH, BrokerTier.LARGEST):
                    continue
                if channel_for(b)[0] is not Channel.EMAIL:
                    continue
                action = compose_direct(household, b, person.id, wording)
                preview.direct.append(
                    Letter(
                        person.id,
                        person.full_name,
                        b.id,
                        b.name,
                        action.to,
                        action.subject,
                        action.body,
                        kind=str(LetterKind.DIRECT),
                    )
                )
    for person in people:
        preview.followups.extend(followup_samples(household, person.id))
    if not enabled:
        preview.samples = [sample_letter(household, person.id, wording) for person in people]
    return preview


def followup_samples(household: Household, person_id: str) -> list[Letter]:
    """One sample of each follow-up kind, to the example broker, with fixed placeholder
    dates. Where a law applies the voluntary wording of the others is shown too (a thread
    goes on as voluntary when the law stops applying), and the final notice only there."""
    broker = EXAMPLE_BROKER.model_copy(update={"privacy_email": "privacy@example.test"})
    person = household.member(person_id)
    listing = example_match(household, person_id, broker).listing
    law = state_law(household.residence_state, person)
    states: list[str | None] = [law.state, None] if law else [None]
    out: list[Letter] = []
    for law_state in states:
        # A thread has its page address while open, or none (a rebuilt one): the letters
        # that refer to it are read in both forms.
        forms = [(listing.url, ""), (None, " (no page address)")]
        for kind, (url, note) in (
            (k, f) for k in FOLLOWUP_KINDS for f in (forms if k in PAGE_KINDS else forms[:1])
        ):
            if kind is LetterKind.FINAL_NOTICE and law_state is None:
                continue
            facts = ThreadFacts(person_id, listing.key, SAMPLE_FIRST, law_state, url)
            action = compose_followup(kind, household, broker, facts, SAMPLE_NOW)
            out.append(
                Letter(
                    person.id,
                    person.full_name,
                    broker.id,
                    broker.name,
                    None,
                    action.subject,
                    action.body,
                    kind=(f"{kind} (voluntary)" if law and law_state is None else str(kind))
                    + (note if url is None and kind in PAGE_KINDS else ""),
                )
            )
    return out


def sample_letter(household: Household, person_id: str, wording: LetterWording) -> Letter:
    """The letter ``person_id`` would get, to the example broker."""
    broker = EXAMPLE_BROKER.model_copy(update={"privacy_email": "privacy@example.test"})
    person = household.member(person_id)
    action = compose_request(
        household, broker, example_match(household, person_id, broker), wording
    )
    return Letter(
        person.id, person.full_name, broker.id, broker.name, None, action.subject, action.body
    )


def letters_fingerprint(
    household: Household,
    brokers: list[Broker],
    disabled: set[str],
    wording: LetterWording,
    mode: LetterMode = LetterMode.MATCHED,
) -> str:
    """The letters' fingerprint (``Preview.version``) without the evidence log."""
    return build_preview(household, brokers, disabled, wording, mode=mode).version


def example_person(household: Household) -> str | None:
    """The member the Letters page previews with: the owner (whose letters carry the
    owner's words), else the first who may be acted for."""
    owner = owner_of(household)
    if owner is not None:
        return owner.id
    for m in household.members:
        if m.may_act:
            return m.id
    return household.members[0].id if household.members else None
