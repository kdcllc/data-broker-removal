from dbr.agents.request import RequestAgent
from dbr.models import (
    ActionStatus,
    Address,
    Broker,
    BrokerKind,
    Channel,
    Consent,
    LegalBasis,
    LetterKind,
)


def _guardian_household(household):
    child = household.member("child-1").model_copy(update={"consent": Consent.GUARDIAN})
    return household.model_copy(
        update={"members": [m if m.id != "child-1" else child for m in household.members]}
    )


def test_nc_request_is_voluntary_and_cites_no_law(household, brokers):
    spokeo = next(b for b in brokers if b.id == "spokeo")
    a = RequestAgent().compose_direct(household, spokeo, "parent-1")
    assert a.legal_basis is LegalBasis.VOLUNTARY and a.letter is LetterKind.DIRECT
    assert a.channel is Channel.EMAIL and a.to == spokeo.privacy_email
    assert a.status is ActionStatus.HELD
    for word in ("Act", "law", "resident", "California"):
        assert word not in a.body
    assert "- Page:" not in a.body and a.listing_url is None  # names no listing


def test_california_resident_letter_cites_ccpa(household, brokers):
    ca = household.model_copy(
        update={
            "residence_state": "CA",
            "members": [
                household.member("parent-1").model_copy(
                    update={"addresses": [Address(city="Fresno", state="CA")]}
                )
            ],
        }
    )
    spokeo = next(b for b in brokers if b.id == "spokeo")
    a = RequestAgent().compose_direct(ca, spokeo, "parent-1")
    assert a.legal_basis is LegalBasis.CCPA and "California Consumer Privacy Act" in a.body


def test_web_form_channel_and_no_channel(household, brokers):
    wp = next(b for b in brokers if b.id == "whitepages")
    assert RequestAgent().compose_direct(household, wp, "parent-2").channel is Channel.WEB_FORM
    bare = Broker(id="bare", name="Bare", domain="bare.test", kind=BrokerKind.PEOPLE_SEARCH)
    a = RequestAgent().compose_direct(household, bare, "parent-2")
    assert a.status is ActionStatus.SKIPPED and a.channel is Channel.NONE and a.body == ""


def test_minor_gets_a_guardian_letter_signed_by_the_parent(household, brokers):
    hh = _guardian_household(household)
    spokeo = next(b for b in brokers if b.id == "spokeo")
    a = RequestAgent().compose_direct(hh, spokeo, "child-1")
    assert "parent or guardian of Riley Example" in a.body
    assert a.body.rstrip().endswith("Avery Example")  # signed by the guardian
    assert a.legal_basis is LegalBasis.VOLUNTARY and a.law_state is None
    assert "remove their listing" not in a.body and "- Page:" not in a.body
    assert a.letter is LetterKind.DIRECT


def test_no_consent_gets_no_letter(household, brokers):
    import pytest

    spokeo = next(b for b in brokers if b.id == "spokeo")
    assert household.member("child-1").consent is Consent.NONE
    with pytest.raises(ValueError):
        RequestAgent().compose_direct(household, spokeo, "child-1")


def test_subject_carries_a_reference_token_and_no_name(household, brokers):
    from dbr.agents.inbox import parse_ref
    from dbr.models import direct_key

    spokeo = next(b for b in brokers if b.id == "spokeo")
    a = RequestAgent().compose_direct(household, spokeo, "parent-1")
    key = direct_key(household.id, "parent-1", "spokeo")
    assert a.subject == f"Personal information deletion request (Spokeo) [ref {key[:10]}]"
    assert parse_ref(a.subject) == key[:10]
    assert "Avery" not in a.subject


def test_a_letter_that_cites_a_law_records_the_state(household, brokers):
    from .test_letters import _in

    spokeo = next(b for b in brokers if b.id == "spokeo")
    va = _in(household, "VA")
    a = RequestAgent().compose_direct(va, spokeo, "parent-1")
    assert a.law_state == "VA" and a.legal_basis is LegalBasis.STATE_PRIVACY_LAW
    assert "Virginia Consumer Data Protection Act" in a.body and "resident of Virginia" in a.body
    nc = RequestAgent().compose_direct(household, spokeo, "parent-1")
    assert nc.law_state is None and nc.letter == "direct"
    assert nc.listing_url is None


def test_the_agent_composes_direct_letters_and_follow_ups(household, brokers):
    from datetime import UTC, datetime

    from dbr.letters import LetterWording, ThreadFacts

    spokeo = next(b for b in brokers if b.id == "spokeo")
    agent = RequestAgent(LetterWording("Hi there.", None))
    direct = agent.compose_direct(household, spokeo, "parent-1")
    assert direct.letter is LetterKind.DIRECT and "Hi there." in direct.body
    at = datetime(2026, 12, 1, tzinfo=UTC)
    f = agent.compose_followup(
        LetterKind.REMINDER, household, spokeo, ThreadFacts("parent-1", direct.listing_key, at), at
    )
    assert f.subject == "Re: " + direct.subject and "Hi there." not in f.body
