from pathlib import Path

import pytest

from dbr.catalog import load_catalog
from dbr.models import Consent, InboxResult, RemovalAction
from dbr.profiles import ProfileError, load_household

from .test_catalog import role_rank


def test_example_household_loads_one_profile_per_member(household):
    assert [m.id for m in household.members] == ["parent-1", "parent-2", "child-1"]
    assert household.member("child-1").consent is Consent.NONE
    assert not household.member("child-1").may_act
    assert household.member("parent-1").may_act


def test_duplicate_member_ids_rejected(tmp_path: Path):
    f = tmp_path / "h.yaml"
    f.write_text(
        "id: h\nresidence_state: NC\nmembers:\n"
        "  - {id: a, full_name: A B, consent: self}\n"
        "  - {id: a, full_name: C D, consent: agreed}\n"
    )
    with pytest.raises(ProfileError):
        load_household(f)


def test_missing_household_file_is_a_clear_error(tmp_path: Path):
    with pytest.raises(ProfileError, match="not found"):
        load_household(tmp_path / "nope.yaml")


def test_unknown_fields_rejected(tmp_path: Path):
    f = tmp_path / "h.yaml"
    f.write_text("id: h\nresidence_state: NC\nssn: x\nmembers: []\n")
    with pytest.raises(ValueError):
        load_household(f)


def test_every_catalog_email_is_a_role_mailbox():
    brokers = load_catalog()
    assert len(brokers) >= 10
    emails = [b.privacy_email for b in brokers if b.privacy_email]
    assert emails
    assert all(role_rank(e.split("@")[0]) is not None for e in emails)


def _broker(**kw):
    from dbr.models import Broker

    base = {"id": "b", "name": "B", "domain": "b.test", "kind": "people_search"}
    return Broker(**(base | kw))


def test_broker_defaults_and_tier_derivation():
    from dbr.models import BrokerTier

    b = _broker()
    assert b.tier is BrokerTier.PEOPLE_SEARCH
    assert b.default_off is False and b.mail_domain is None
    assert _broker(kind="registered_broker").tier is BrokerTier.OTHER
    assert _broker(kind="registered_broker", tier="largest").tier is BrokerTier.LARGEST


@pytest.mark.parametrize("bad", ["Mail.Test", "mail", "a b.test", "https://x.test", "", "m.test\n"])
def test_mail_domain_must_be_lowercase_host(bad):
    with pytest.raises(ValueError):
        _broker(mail_domain=bad)
    assert _broker(mail_domain="mail.example.test").mail_domain == "mail.example.test"


def test_direct_key_is_stable_and_distinct():
    from dbr.models import direct_key

    k = direct_key("h", "p", "b")
    assert k == direct_key("h", "p", "b") and len(k) == 16
    assert k == "d8f92e7cc67f98ac"
    assert k != direct_key("h", "q", "b")
    assert k != direct_key("x", "p", "b") and k != direct_key("h", "p", "x")


def test_new_record_defaults():
    from dbr.models import FIRST_LETTERS, CycleReport, LetterKind

    # listing is a legacy kind kept for readers of old sent letters
    assert {LetterKind.LISTING, LetterKind.DIRECT} == FIRST_LETTERS
    assert CycleReport.model_fields["waiting"].default == 0
    action, result = RemovalAction.model_fields, InboxResult.model_fields
    assert action["letter"].default is LetterKind.DIRECT
    assert action["listing_url"].default is None and action["law_state"].default is None
    assert result["detail"].default is None and result["verified"].default is False
