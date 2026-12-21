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

Registered brokers get a registry letter for each person, with no listing to find first
(``dbr.letters.registry_requests``): those are the real letters, built here by the same
function a cycle uses. There can be hundreds, so the Sending page shows them as a summary
per person (a count, one sample letter, the broker names) while the fingerprint covers
every one of them.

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
from typing import Any

from dbr.letters import (
    LetterWording,
    channel_for,
    compose_request,
    is_registry,
    owner_of,
    registry_requests,
    registry_skip_reason,
)
from dbr.models import Broker, BrokerKind, Channel, Decision, Household, Listing, MatchResult

EXAMPLE_BROKER = Broker(
    id="example-broker", name="Example Broker", domain="example.test", kind=BrokerKind.PEOPLE_SEARCH
)

SKIP_NO_CONSENT = "no consent recorded: no letter goes for them"
SKIP_TURNED_OFF = "turned off for this household (Settings, Brokers)"
SKIP_WEB_FORM = (
    "only a web form in the catalog: the browser worker is not built yet, so nothing goes"
)
SKIP_NO_CHANNEL = "no removal email in the catalog yet: nothing goes"
SKIP_NOT_YOUR_STATE = "holds data only on other states' residents: no letter goes"
REGISTRY_SKIPS = {
    "turned off": SKIP_TURNED_OFF,
    "not your state": SKIP_NOT_YOUR_STATE,
    "web form only": SKIP_WEB_FORM,
    "no channel": SKIP_NO_CHANNEL,
}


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


@dataclass(frozen=True)
class RegistrySummary:
    """One person's registry letters, as the Sending page shows them."""

    person_id: str
    person_name: str
    count: int
    sample: Letter
    broker_names: list[str]


@dataclass
class Preview:
    letters: list[Letter] = field(default_factory=list)
    # Registry letters: one per person per registered broker, no listing needed.
    registry_letters: list[Letter] = field(default_factory=list)
    # Registered brokers that get no letter, and why (one line each).
    registry_skipped: list[tuple[str, str]] = field(default_factory=list)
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
            "letters": [letter(x) for x in self.letters],
            "registry": [letter(x) for x in self.registry_letters],
            "samples": [letter(x) for x in self.samples],
            "people": self.skipped_people,
            "brokers": self.skipped_brokers,
            "registry_skipped": self.registry_skipped,
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]

    @property
    def registry_summary(self) -> list[RegistrySummary]:
        """The registry letters per person: how many, one sample, the broker names."""
        by_person: dict[str, list[Letter]] = {}
        for x in self.registry_letters:
            by_person.setdefault(x.person_id, []).append(x)
        return [
            RegistrySummary(
                person_id=pid,
                person_name=xs[0].person_name,
                count=len(xs),
                sample=xs[0],
                broker_names=sorted({x.broker_name for x in xs}, key=str.lower),
            )
            for pid, xs in by_person.items()
        ]

    @property
    def registry_skip_counts(self) -> list[tuple[str, int, list[str]]]:
        """Registered brokers with no letter, grouped by why: (why, count, names)."""
        groups: dict[str, list[str]] = {}
        for name, why in self.registry_skipped:
            groups.setdefault(why, []).append(name)
        return [(why, len(names), sorted(names, key=str.lower)) for why, names in groups.items()]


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
) -> Preview:
    last, marked = marked_last_cycle(lines or [])
    preview = Preview(last_cycle=last)
    people = [m for m in household.members if m.may_act]
    preview.skipped_people = [
        (m.full_name, SKIP_NO_CONSENT) for m in household.members if not m.may_act
    ]
    enabled: list[Broker] = []
    for b in brokers:
        if is_registry(b):
            why = registry_skip_reason(b, household, disabled)
            if why is not None:
                preview.registry_skipped.append((b.name, REGISTRY_SKIPS[why]))
            continue
        channel, _ = channel_for(b)
        if b.id in disabled:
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
    names = {b.id: b.name for b in brokers}
    persons = {m.id: m.full_name for m in household.members}
    for action in registry_requests(household, brokers, disabled, wording):
        preview.registry_letters.append(
            Letter(
                action.person_id,
                persons[action.person_id],
                action.broker_id,
                names[action.broker_id],
                action.to,
                action.subject,
                action.body,
            )
        )
    if not enabled and not preview.registry_letters:
        preview.samples = [sample_letter(household, person.id, wording) for person in people]
    return preview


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
    household: Household, brokers: list[Broker], disabled: set[str], wording: LetterWording
) -> str:
    """The letters' fingerprint (``Preview.version``) without the evidence log."""
    return build_preview(household, brokers, disabled, wording).version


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
