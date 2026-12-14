from dbr.legal import legal_basis
from dbr.models import Address, Consent, LegalBasis, PersonProfile


def person(*states: str) -> PersonProfile:
    return PersonProfile(
        id="p",
        full_name="A B",
        consent=Consent.SELF,
        addresses=[Address(city="X", state=s) for s in states],
    )


def test_north_carolina_is_voluntary():
    assert legal_basis("NC", person("NC")) is LegalBasis.VOLUNTARY


def test_california_resident_gets_ccpa():
    assert legal_basis("CA", person("CA")) is LegalBasis.CCPA


def test_never_claims_a_residency_the_person_lacks():
    assert legal_basis("CA", person("NC")) is LegalBasis.VOLUNTARY


def test_state_with_privacy_law():
    assert legal_basis("TX", person("TX")) is LegalBasis.STATE_PRIVACY_LAW


def test_no_address_on_file_is_voluntary():
    assert legal_basis("CA", person()) is LegalBasis.VOLUNTARY
