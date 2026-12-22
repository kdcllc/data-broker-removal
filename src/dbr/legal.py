"""Pick what a request may rest on, from the person's state of residence.

Rule: never cite a law that does not cover the person, and never claim a residency or
status they do not have. Where no law applies, the request is a polite, voluntary ask.
The state list is a starting point and must be checked by a lawyer before any customer
relies on it.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from dbr.models import Consent, LegalBasis, PersonProfile


class StateLaw(BaseModel):
    """One state's consumer privacy law as a letter cites it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str
    name: str
    response_days: int
    regulator: str


# Verify before platform use: a lawyer must check this list.
STATE_LAWS: dict[str, StateLaw] = {
    row.state: row
    for row in (
        StateLaw(
            state="CA",
            name="the California Consumer Privacy Act",
            response_days=45,
            regulator="the California Privacy Protection Agency",
        ),
        StateLaw(
            state="CO",
            name="the Colorado Privacy Act",
            response_days=45,
            regulator="the Colorado Attorney General",
        ),
        StateLaw(
            state="CT",
            name="the Connecticut Data Privacy Act",
            response_days=45,
            regulator="the Connecticut Attorney General",
        ),
        StateLaw(
            state="DE",
            name="the Delaware Personal Data Privacy Act",
            response_days=45,
            regulator="the Delaware Department of Justice",
        ),
        StateLaw(
            state="IA",
            name="Iowa's consumer data protection law (Iowa Code chapter 715D)",
            response_days=90,
            regulator="the Iowa Attorney General",
        ),
        StateLaw(
            state="IN",
            name="the Indiana Consumer Data Protection Act",
            response_days=45,
            regulator="the Indiana Attorney General",
        ),
        StateLaw(
            state="KY",
            name="the Kentucky Consumer Data Protection Act",
            response_days=45,
            regulator="the Kentucky Attorney General",
        ),
        StateLaw(
            state="MD",
            name="the Maryland Online Data Privacy Act",
            response_days=45,
            regulator="the Maryland Attorney General's Consumer Protection Division",
        ),
        StateLaw(
            state="MN",
            name="the Minnesota Consumer Data Privacy Act",
            response_days=45,
            regulator="the Minnesota Attorney General",
        ),
        StateLaw(
            state="MT",
            name="the Montana Consumer Data Privacy Act",
            response_days=45,
            regulator="the Montana Office of Consumer Protection",
        ),
        StateLaw(
            state="NE",
            name="the Nebraska Data Privacy Act",
            response_days=45,
            regulator="the Nebraska Attorney General",
        ),
        StateLaw(
            state="NH",
            name="the New Hampshire Data Privacy Act",
            response_days=45,
            regulator="the New Hampshire Attorney General",
        ),
        StateLaw(
            state="NJ",
            name="the New Jersey Data Privacy Act",
            response_days=45,
            regulator="the New Jersey Division of Consumer Affairs",
        ),
        StateLaw(
            state="OR",
            name="the Oregon Consumer Privacy Act",
            response_days=45,
            regulator="the Oregon Department of Justice",
        ),
        StateLaw(
            state="RI",
            name="the Rhode Island Data Transparency and Privacy Protection Act",
            response_days=45,
            regulator="the Rhode Island Attorney General",
        ),
        StateLaw(
            state="TN",
            name="the Tennessee Information Protection Act",
            response_days=45,
            regulator="the Tennessee Attorney General",
        ),
        StateLaw(
            state="TX",
            name="the Texas Data Privacy and Security Act",
            response_days=45,
            regulator="the Texas Attorney General",
        ),
        StateLaw(
            state="UT",
            name="the Utah Consumer Privacy Act",
            response_days=45,
            regulator="the Utah Division of Consumer Protection",
        ),
        StateLaw(
            state="VA",
            name="the Virginia Consumer Data Protection Act",
            response_days=45,
            regulator="the Office of the Attorney General of Virginia",
        ),
    )
}

# States with a comprehensive consumer privacy law that includes a deletion right.
# California is handled on its own (CCPA) in ``legal_basis``.
STATES_WITH_DELETION_RIGHT: frozenset[str] = frozenset(STATE_LAWS) - {"CA"}


def state_law(residence_state: str, person: PersonProfile) -> StateLaw | None:
    """The law a letter may cite: only when ``legal_basis`` would cite one, never for a
    guardian's (minor's) request."""
    if person.consent is Consent.GUARDIAN:
        return None
    if legal_basis(residence_state, person) is LegalBasis.VOLUNTARY:
        return None
    return STATE_LAWS.get(residence_state)


def legal_basis(residence_state: str, person: PersonProfile) -> LegalBasis:
    """The household's state decides, and only if the person is recorded as living there."""
    if residence_state not in person.states:
        return LegalBasis.VOLUNTARY
    if residence_state == "CA":
        return LegalBasis.CCPA
    if residence_state in STATES_WITH_DELETION_RIGHT:
        return LegalBasis.STATE_PRIVACY_LAW
    return LegalBasis.VOLUNTARY
