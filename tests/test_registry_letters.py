"""Registry letters: a request to each registered broker for each family member, without a
found listing (the approach f-ck_data_brokers takes). Offline: fictional catalog and the
fictional example household."""

from __future__ import annotations

from dbr.agents.match import MatchAgent
from dbr.agents.request import RequestAgent
from dbr.agents.scout import FixtureSearcher, ScoutAgent
from dbr.catalog import load_catalog
from dbr.evidence import EvidenceLog
from dbr.letters import (
    CONFIRM,
    LetterWording,
    compose_registry_request,
    registry_key,
    registry_requests,
)
from dbr.models import (
    ActionStatus,
    Address,
    Channel,
    Consent,
    CycleRequest,
    LegalBasis,
    SearchStatus,
)
from dbr.outbox import Outbox, RecordingTransport
from dbr.preview import SKIP_NOT_YOUR_STATE, SKIP_TURNED_OFF, SKIP_WEB_FORM, build_preview
from dbr.workflow import build_workflow, run_cycle

from .conftest import FIXTURES, NAMES

CATALOG = FIXTURES / "registry_catalog.yaml"
REGISTERED_WITH_EMAIL = {"ca-2001", "ca-2002"}  # NC household: not the CA-only one


def brokers():
    return load_catalog(CATALOG)


def test_one_letter_per_person_per_registered_broker_with_an_email(household):
    actions = registry_requests(household, brokers())
    # parent-1 and parent-2 may be acted for; child-1 has no consent.
    assert {(a.person_id, a.broker_id) for a in actions} == {
        (p, b) for p in ("parent-1", "parent-2") for b in REGISTERED_WITH_EMAIL
    }
    assert all(a.channel is Channel.EMAIL and a.status is ActionStatus.HELD for a in actions)
    assert {a.to for a in actions} == {"privacy@alpha-reg.test", "optout@beta-reg.test"}
    # Broker by broker: each broker's letters for the family are next to each other.
    assert [a.broker_id for a in actions] == ["ca-2001", "ca-2001", "ca-2002", "ca-2002"]


def test_people_search_sites_and_form_only_brokers_get_no_registry_letter(household):
    ids = {a.broker_id for a in registry_requests(household, brokers())}
    assert "spokeo" not in ids and "radaris" not in ids  # these need a found listing
    assert "tx-3001" not in ids  # web form only: the browser worker is not built


def test_turned_off_brokers_get_none(household):
    ids = {a.broker_id for a in registry_requests(household, brokers(), {"ca-2001"})}
    assert ids == {"ca-2002"}


def test_state_coverage_follows_the_household_residence(household):
    assert "more-cal-only" not in {a.broker_id for a in registry_requests(household, brokers())}
    ca = household.model_copy(update={"residence_state": "CA"})
    assert "more-cal-only" in {a.broker_id for a in registry_requests(ca, brokers())}


def test_the_key_is_stable_per_broker_and_person(household):
    first = registry_requests(household, brokers())
    again = registry_requests(household, brokers())
    assert [a.listing_key for a in first] == [a.listing_key for a in again]
    assert len({a.listing_key for a in first}) == len(first)
    a = first[0]
    assert a.listing_key == registry_key(household.id, a.broker_id, a.person_id)
    assert len(a.listing_key) == 16 and a.subject.endswith(f"[ref {a.listing_key[:10]}]")


def test_the_letter_has_the_fixed_core_and_no_listing_page(household):
    broker = brokers()[2]
    a = compose_registry_request(household, broker, household.member("parent-1"))
    assert a.legal_basis is LegalBasis.VOLUNTARY  # NC has no deletion law
    assert "Page:" not in a.body and "listing" not in a.body.lower()
    assert "- Name: Avery Example" in a.body
    assert "- Places: Riverton, VA, Springfield, NC" in a.body
    assert CONFIRM in a.body and a.body.rstrip().endswith("Avery Example")
    assert "California" not in a.body and "law" not in a.body


def test_a_state_law_is_cited_only_for_a_resident(household):
    va = household.model_copy(update={"residence_state": "VA"})
    by = {a.person_id: a for a in registry_requests(va, brokers()) if a.broker_id == "ca-2001"}
    assert by["parent-1"].legal_basis is LegalBasis.STATE_PRIVACY_LAW  # lives in VA
    assert by["parent-2"].legal_basis is LegalBasis.VOLUNTARY  # recorded only in NC
    assert "consumer privacy law of my state" in by["parent-1"].body


def test_a_minor_gets_the_guardian_letter_signed_by_the_owner(household):
    child = household.member("child-1").model_copy(update={"consent": Consent.GUARDIAN})
    members = [m if m.id != "child-1" else child for m in household.members]
    h = household.model_copy(update={"members": members})
    letters = [a for a in registry_requests(h, brokers()) if a.person_id == "child-1"]
    assert len(letters) == 2
    body = letters[0].body
    assert letters[0].legal_basis is LegalBasis.VOLUNTARY
    assert body.startswith("Hello,\n\nI am the parent or guardian of Riley Example, a minor")
    assert "listing" not in body and body.rstrip().endswith("Avery Example")


def test_the_owner_words_go_only_in_letters_the_owner_signs(household):
    wording = LetterWording("Thank you for your help.", "Kind regards,")
    by = {
        a.person_id: a
        for a in registry_requests(household, brokers(), wording=wording)
        if a.broker_id == "ca-2001"
    }
    assert "Thank you for your help." in by["parent-1"].body
    assert "Kind regards," in by["parent-1"].body
    assert "Thank you for your help." not in by["parent-2"].body  # another adult signs


# --- in a cycle ---------------------------------------------------------------------------


def _workflow(tmp_path, household, *, sending=False, transport=None):
    evidence = EvidenceLog(tmp_path, household.id)
    wf = build_workflow(
        scout=ScoutAgent(FixtureSearcher(FIXTURES / "search")),
        matcher=MatchAgent(),
        requester=RequestAgent(),
        outbox=Outbox(sending_enabled=sending, evidence=evidence, email=transport),
        evidence=evidence,
        checkpoint_dir=tmp_path / "checkpoints",
    )
    return wf, evidence


async def test_a_cycle_writes_registry_letters_without_a_listing(tmp_path, household):
    wf, evidence = _workflow(tmp_path, household)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers()))
    registry = [a for a in report.actions if a.broker_id in REGISTERED_WITH_EMAIL]
    assert len(registry) == 4 and all(a.status is ActionStatus.HELD for a in registry)
    # Registered brokers are not searched: they have no people-search page.
    lines = evidence.read()
    searched = {x["broker_id"] for x in lines if x["step"] == "search"}
    assert searched == {"spokeo", "radaris"}
    (count,) = [x for x in lines if x["step"] == "registry"]
    assert count["count"] == 4 and count["broker_count"] == 2
    outbox = [x for x in lines if x["step"] == "outbox" and x["broker_id"] in REGISTERED_WITH_EMAIL]
    assert len(outbox) == 4
    text = evidence.path.read_text()
    assert not any(n in text for n in NAMES) and "alpha-reg.test" not in text


async def test_a_cycle_skips_turned_off_registered_brokers(tmp_path, household):
    wf, _ = _workflow(tmp_path, household)
    request = CycleRequest(household=household, brokers=brokers(), disabled_brokers=["ca-2001"])
    report = await run_cycle(wf, request)
    assert "ca-2001" not in {a.broker_id for a in report.actions}
    assert "ca-2002" in {a.broker_id for a in report.actions}


async def test_people_search_brokers_still_need_a_found_listing(tmp_path, household):
    wf, _ = _workflow(tmp_path, household)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers()))
    people_search = [a for a in report.actions if a.broker_id in {"spokeo", "radaris"}]
    # The fixture search finds parent-1 at spokeo only (radaris has no saved results).
    assert {(a.person_id, a.broker_id) for a in people_search} == {("parent-1", "spokeo")}
    assert report.searches[str(SearchStatus.NONE)] >= 1


async def test_registry_letters_are_sent_through_the_gate_and_transport(tmp_path, household):
    t = RecordingTransport()
    wf, _ = _workflow(tmp_path, household, sending=True, transport=t)
    report = await run_cycle(wf, CycleRequest(household=household, brokers=brokers()))
    sent = [a for a in report.actions if a.status is ActionStatus.SENT]
    assert len(sent) == 5  # 4 registry letters and the spokeo listing
    assert {m["to"] for m in t.sent} >= {"privacy@alpha-reg.test", "optout@beta-reg.test"}


# --- in the preview and the fingerprint ---------------------------------------------------


def test_the_preview_holds_every_registry_letter_and_why_others_get_none(household):
    preview = build_preview(household, brokers(), set(), LetterWording())
    assert len(preview.registry_letters) == 4
    assert [x.body for x in preview.registry_letters] == [
        a.body for a in registry_requests(household, brokers())
    ]
    summary = {g.person_id: g for g in preview.registry_summary}
    assert set(summary) == {"parent-1", "parent-2"}
    assert summary["parent-1"].count == 2
    assert summary["parent-1"].broker_names == ["Alpha Registered", "Beta Registered"]
    skipped = dict(preview.registry_skipped)
    assert skipped == {"Cal Only Data": SKIP_NOT_YOUR_STATE, "Form Only Registered": SKIP_WEB_FORM}
    assert preview.samples == []  # real letters are shown, not the example


def test_the_fingerprint_covers_the_registry_letters(household):
    registered = [b for b in brokers() if b.kind == "registered_broker"]
    base = build_preview(household, registered, set(), LetterWording())
    assert base.letters == [] and len(base.registry_letters) == 4
    off = build_preview(household, registered, {"ca-2002"}, LetterWording())
    assert off.version != base.version
    assert ("Beta Registered", SKIP_TURNED_OFF) in off.registry_skipped
    # A member's place changes every registry letter for them, and so the fingerprint.
    p1 = household.member("parent-1")
    moved = p1.model_copy(update={"addresses": [Address(city="Lakeside", state="NC")]})
    members = [moved if m.id == "parent-1" else m for m in household.members]
    h2 = household.model_copy(update={"members": members})
    assert build_preview(h2, registered, set(), LetterWording()).version != base.version
    # A new registered broker in the catalog changes it too.
    extra = registered[0].model_copy(update={"id": "ca-2999", "domain": "new-reg.test"})
    grown = build_preview(household, [*registered, extra], set(), LetterWording())
    assert grown.version != base.version
