"""Request agent: writes the removal request for each listing the match agent filed.

Letters come from fixed templates, not from a model, so they can never promise, claim
or cite something untrue. The contact address always comes from the broker catalog,
never from the listing's own text. The subject ends with ``[ref <first ten hex characters
of the listing key>]``, which the Inbox agent reads back from a broker's reply.
"""

from __future__ import annotations

from dbr.legal import legal_basis
from dbr.models import (
    ActionStatus,
    Broker,
    Channel,
    Consent,
    Household,
    LegalBasis,
    MatchResult,
    PersonProfile,
    RemovalAction,
)

_OPENERS = {
    LegalBasis.CCPA: (
        "I am a California resident. Under the California Consumer Privacy Act I request "
        "that you delete the personal information you hold about me and stop selling or "
        "sharing it."
    ),
    LegalBasis.STATE_PRIVACY_LAW: (
        "Under the consumer privacy law of my state of residence I request that you "
        "delete the personal information you hold about me and stop selling or sharing it."
    ),
    LegalBasis.VOLUNTARY: (
        "I am asking you to remove my listing and delete the personal information you "
        "hold about me, and to stop selling or sharing it. Thank you for honoring this "
        "request."
    ),
}


def _channel(broker: Broker) -> tuple[Channel, str | None]:
    if broker.privacy_email:
        return Channel.EMAIL, broker.privacy_email
    if broker.opt_out_url:
        return Channel.WEB_FORM, broker.opt_out_url
    return Channel.NONE, None


_GUARDIAN_OPENER = (
    "I am the parent or guardian of {name}, a minor, and I am writing on their behalf. "
    "Please remove their listing, delete the personal information you hold about them, "
    "and stop selling or sharing it."
)


def compose_body(
    person: PersonProfile, match: MatchResult, basis: LegalBasis, household: Household
) -> str:
    places = ", ".join(sorted({f"{a.city}, {a.state}" for a in person.addresses})) or "n/a"
    if person.consent is Consent.GUARDIAN:
        opener = _GUARDIAN_OPENER.format(name=person.full_name)
        signer = _guardian_signer(household)
    else:
        opener, signer = _OPENERS[basis], person.full_name
    return "\n".join(
        [
            "Hello,",
            "",
            opener,
            "",
            "The listing is:",
            f"- Page: {match.listing.url}",
            f"- Name: {person.full_name}",
            f"- Places: {places}",
            "",
            "Please confirm by reply once it is done.",
            "",
            signer,
        ]
    )


def _guardian_signer(household: Household) -> str:
    """The household member acting as owner signs for a minor."""
    for m in household.members:
        if m.consent is Consent.SELF:
            return m.full_name
    return "Parent or guardian"


class RequestAgent:
    def compose(self, household: Household, broker: Broker, match: MatchResult) -> RemovalAction:
        person = household.member(match.person_id)
        basis = legal_basis(household.residence_state, person)
        if person.consent is Consent.GUARDIAN:
            # A minor's request goes from the guardian; no law is cited on their behalf.
            basis = LegalBasis.VOLUNTARY
        channel, to = _channel(broker)
        common = {
            "household_id": household.id,
            "person_id": person.id,
            "broker_id": broker.id,
            "listing_key": match.listing.key,
            "channel": channel,
            "legal_basis": basis,
            "to": to,
            # The ref token ties a broker's reply to this request without any name.
            "subject": (
                f"Personal information deletion request ({broker.name}) "
                f"[ref {match.listing.key[:10]}]"
            ),
        }
        if channel is Channel.NONE:
            return RemovalAction(
                **common,
                body="",
                status=ActionStatus.SKIPPED,
                status_reason="no channel in catalog yet",
            )
        return RemovalAction(**common, body=compose_body(person, match, basis, household))
