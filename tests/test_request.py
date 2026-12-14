from dbr.agents.request import RequestAgent
from dbr.models import (
    ActionStatus,
    Address,
    Broker,
    BrokerKind,
    Channel,
    Decision,
    Household,
    LegalBasis,
    Listing,
    MatchResult,
)


def match_for(household: Household, person_id: str, broker_id: str) -> MatchResult:
    lst = Listing(
        household_id=household.id,
        person_id=person_id,
        broker_id=broker_id,
        url="https://example.test/listing/1",
        name="whatever the page said",
    )
    return MatchResult(
        household_id=household.id,
        person_id=person_id,
        listing=lst,
        score=0.9,
        decision=Decision.FILE,
        decided_by="rules",
    )


def test_nc_request_is_voluntary_and_cites_no_law(household, brokers):
    spokeo = next(b for b in brokers if b.id == "spokeo")
    a = RequestAgent().compose(household, spokeo, match_for(household, "parent-1", "spokeo"))
    assert a.legal_basis is LegalBasis.VOLUNTARY
    assert a.channel is Channel.EMAIL and a.to == spokeo.privacy_email
    assert a.status is ActionStatus.HELD
    for word in ("Act", "law", "resident", "California"):
        assert word not in a.body
    assert "https://example.test/listing/1" in a.body
    assert "whatever the page said" not in a.body  # broker text never echoed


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
    a = RequestAgent().compose(ca, spokeo, match_for(ca, "parent-1", "spokeo"))
    assert a.legal_basis is LegalBasis.CCPA and "California Consumer Privacy Act" in a.body


def test_web_form_channel_and_no_channel(household, brokers):
    wp = next(b for b in brokers if b.id == "whitepages")
    assert (
        RequestAgent()
        .compose(household, wp, match_for(household, "parent-2", "whitepages"))
        .channel
        is Channel.WEB_FORM
    )
    bare = Broker(id="bare", name="Bare", domain="bare.test", kind=BrokerKind.PEOPLE_SEARCH)
    a = RequestAgent().compose(household, bare, match_for(household, "parent-2", "bare"))
    assert a.status is ActionStatus.SKIPPED and a.channel is Channel.NONE and a.body == ""


def test_minor_gets_a_guardian_letter_signed_by_the_parent(household, brokers):
    from dbr.models import Consent

    child = household.member("child-1").model_copy(update={"consent": Consent.GUARDIAN})
    hh = household.model_copy(
        update={"members": [m if m.id != "child-1" else child for m in household.members]}
    )
    spokeo = next(b for b in brokers if b.id == "spokeo")
    a = RequestAgent().compose(hh, spokeo, match_for(hh, "child-1", "spokeo"))
    assert "parent or guardian of Riley Example" in a.body
    assert a.body.rstrip().endswith("Avery Example")  # signed by the guardian
    assert a.legal_basis is LegalBasis.VOLUNTARY


def test_subject_carries_a_reference_token_and_no_name(household, brokers):
    from dbr.agents.inbox import parse_ref

    spokeo = next(b for b in brokers if b.id == "spokeo")
    m = match_for(household, "parent-1", "spokeo")
    a = RequestAgent().compose(household, spokeo, m)
    assert a.subject == f"Personal information deletion request (Spokeo) [ref {m.listing.key[:10]}]"
    assert parse_ref(a.subject) == m.listing.key[:10]
    assert "Avery" not in a.subject
