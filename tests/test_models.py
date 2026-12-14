from pathlib import Path

import pytest

from dbr.catalog import load_catalog
from dbr.models import Consent, Listing
from dbr.profiles import ProfileError, load_household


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


def test_listing_key_is_stable_and_hides_text():
    a = Listing(household_id="h", person_id="p", broker_id="b", url="https://x/1", name="N M")
    b = Listing(household_id="h", person_id="p", broker_id="b", url="https://x/1", name="Other")
    assert a.key == b.key and len(a.key) == 16 and "N M" not in a.key


def test_bundled_catalog_loads_without_guessed_contacts():
    brokers = load_catalog()
    assert len(brokers) >= 10
    assert all(b.privacy_email is None for b in brokers)  # filled by import, never guessed
