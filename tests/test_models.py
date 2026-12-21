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
    from importlib import resources

    from dbr.catalog import parse_catalog

    # The hand-written seeds hold no contacts: every address comes from the import.
    seed_text = resources.files("dbr.catalog").joinpath("brokers.yaml").read_text("utf-8")
    seeds = parse_catalog(seed_text)
    assert len(seeds) >= 10
    assert all(b.privacy_email is None and b.opt_out_url is None for b in seeds)
    registry_text = resources.files("dbr.catalog").joinpath("registry.yaml").read_text("utf-8")
    registry = {b.domain: b for b in parse_catalog(registry_text)}
    brokers = load_catalog()
    assert len(brokers) > 500
    for b in brokers:
        if b.privacy_email is not None:
            assert registry[b.domain].privacy_email == b.privacy_email


def test_a_long_cycle_summary_lists_the_first_requests_and_counts_the_rest():
    from dbr.models import (
        SUMMARY_ACTIONS,
        ActionStatus,
        Channel,
        CycleReport,
        LegalBasis,
        RemovalAction,
    )

    def act(n: int, status: ActionStatus, reason: str = "") -> RemovalAction:
        return RemovalAction(
            household_id="h",
            person_id="p",
            broker_id=f"b{n}",
            listing_key=f"{n:016x}",
            channel=Channel.EMAIL,
            legal_basis=LegalBasis.VOLUNTARY,
            subject="s",
            body="b",
            status=status,
            status_reason=reason,
        )

    actions = [act(n, ActionStatus.SENT, f"message m{n}") for n in range(SUMMARY_ACTIONS)]
    actions += [act(100 + n, ActionStatus.SENT, f"message x{n}") for n in range(3)]
    actions += [act(200 + n, ActionStatus.DEFERRED, "held back") for n in range(5)]
    report = CycleReport(
        household_id="h",
        cycle_id="c",
        listings_found=0,
        filed=0,
        skipped=0,
        rechecks=0,
        actions=actions,
        skipped_people=[],
        sending_enabled=True,
    )
    lines = report.summary_lines()
    assert "held back for a later day 5" in lines[2]
    assert sum(line.startswith("  p @ ") for line in lines) == SUMMARY_ACTIONS
    assert lines[-1] == "  ... and 8 more: deferred (held back) 5 · sent 3"
