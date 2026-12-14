"""Pick what a request may rest on, from the person's state of residence.

Rule: never cite a law that does not cover the person, and never claim a residency or
status they do not have. Where no law applies, the request is a polite, voluntary ask.
The state list is a starting point and must be checked by a lawyer before any customer
relies on it.
"""

from __future__ import annotations

from dbr.models import LegalBasis, PersonProfile

# States with a comprehensive consumer privacy law that includes a deletion right.
# California is handled on its own (CCPA). Verify before platform use.
STATES_WITH_DELETION_RIGHT: frozenset[str] = frozenset(
    {
        "CO",
        "CT",
        "DE",
        "IA",
        "IN",
        "KY",
        "MD",
        "MN",
        "MT",
        "NE",
        "NH",
        "NJ",
        "OR",
        "RI",
        "TN",
        "TX",
        "UT",
        "VA",
    }
)


def legal_basis(residence_state: str, person: PersonProfile) -> LegalBasis:
    """The household's state decides, and only if the person is recorded as living there."""
    if residence_state not in person.states:
        return LegalBasis.VOLUNTARY
    if residence_state == "CA":
        return LegalBasis.CCPA
    if residence_state in STATES_WITH_DELETION_RIGHT:
        return LegalBasis.STATE_PRIVACY_LAW
    return LegalBasis.VOLUNTARY
