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


def test_deletion_state_set_is_unchanged():
    from dbr.legal import STATES_WITH_DELETION_RIGHT

    assert {
        "CO", "CT", "DE", "IA", "IN", "KY", "MD", "MN", "MT",
        "NE", "NH", "NJ", "OR", "RI", "TN", "TX", "UT", "VA",
    } == STATES_WITH_DELETION_RIGHT  # fmt: skip


def test_state_law_none_for_no_law_state_minor_and_non_resident():
    from dbr.legal import state_law

    assert state_law("NC", person("NC")) is None
    assert state_law("CA", person("NC")) is None
    minor = person("TX").model_copy(update={"consent": Consent.GUARDIAN})
    assert state_law("TX", minor) is None


def test_state_law_for_every_listed_state():
    from dbr.legal import STATE_LAWS, state_law

    assert len(STATE_LAWS) == 19
    for st in STATE_LAWS:
        law = state_law(st, person(st))
        assert law is not None and law.state == st
        assert law.regulator and law.response_days == (90 if st == "IA" else 45)
    assert "715D" in state_law("IA", person("IA")).name


EXPECTED_LAWS = {
    "CA": ("the California Consumer Privacy Act", "the California Privacy Protection Agency", 45),
    "CO": ("the Colorado Privacy Act", "the Colorado Attorney General", 45),
    "CT": ("the Connecticut Data Privacy Act", "the Connecticut Attorney General", 45),
    "DE": ("the Delaware Personal Data Privacy Act", "the Delaware Department of Justice", 45),
    "IA": (
        "Iowa's consumer data protection law (Iowa Code chapter 715D)",
        "the Iowa Attorney General",
        90,
    ),
    "IN": ("the Indiana Consumer Data Protection Act", "the Indiana Attorney General", 45),
    "KY": ("the Kentucky Consumer Data Protection Act", "the Kentucky Attorney General", 45),
    "MD": (
        "the Maryland Online Data Privacy Act",
        "the Maryland Attorney General's Consumer Protection Division",
        45,
    ),
    "MN": ("the Minnesota Consumer Data Privacy Act", "the Minnesota Attorney General", 45),
    "MT": (
        "the Montana Consumer Data Privacy Act",
        "the Montana Office of Consumer Protection",
        45,
    ),
    "NE": ("the Nebraska Data Privacy Act", "the Nebraska Attorney General", 45),
    "NH": ("the New Hampshire Data Privacy Act", "the New Hampshire Attorney General", 45),
    "NJ": ("the New Jersey Data Privacy Act", "the New Jersey Division of Consumer Affairs", 45),
    "OR": ("the Oregon Consumer Privacy Act", "the Oregon Department of Justice", 45),
    "RI": (
        "the Rhode Island Data Transparency and Privacy Protection Act",
        "the Rhode Island Attorney General",
        45,
    ),
    "TN": ("the Tennessee Information Protection Act", "the Tennessee Attorney General", 45),
    "TX": ("the Texas Data Privacy and Security Act", "the Texas Attorney General", 45),
    "UT": ("the Utah Consumer Privacy Act", "the Utah Division of Consumer Protection", 45),
    "VA": (
        "the Virginia Consumer Data Protection Act",
        "the Office of the Attorney General of Virginia",
        45,
    ),
}


def test_every_row_of_the_law_table_is_pinned():
    from dbr.legal import STATE_LAWS

    assert {
        s: (law.name, law.regulator, law.response_days) for s, law in STATE_LAWS.items()
    } == EXPECTED_LAWS
