"""The sightings store: claims, passes, gone/back tracking, forget."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dbr.models import MatchedHit, MatchLabel
from dbr.sightings import SightingsError, SightingStore, sightings_path, status

HH = "hh-test"
P = "ada"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
URL = "https://spokeo.test/ada-example"


def hit(
    url: str = URL, label: MatchLabel = MatchLabel.CONFIRMED, broker: str = "spokeo"
) -> MatchedHit:
    return MatchedHit(broker_id=broker, url=url, label=label, reason="name_city")


@pytest.fixture
def store(tmp_path: Path) -> SightingStore:
    return SightingStore(tmp_path, HH)


def day(n: float) -> datetime:
    return T0 + timedelta(days=n)


def one(store: SightingStore, url: str = URL):
    return next(s for s in store.load().sightings if s.url == url)


LETTER = {"spokeo": T0}


def test_load_missing_is_empty(store):
    f = store.load()
    assert f.household_id == HH and not f.people and not f.sightings


def test_load_corrupt_and_wrong_household(store, tmp_path):
    p = sightings_path(tmp_path, HH)
    p.parent.mkdir(parents=True)
    p.write_text("SECRET-CONTENT{")
    with pytest.raises(SightingsError) as e:
        store.load()
    assert "SECRET" not in str(e.value)
    p.write_text(json.dumps({"version": 1, "household_id": "other"}))
    with pytest.raises(SightingsError):
        store.load()


def test_gone_back_gone_sequence(store):
    r = store.record_pass(P, [hit()], LETTER, day(0))
    assert (r.new, r.seen) == (1, 0)
    assert status(one(store)) == "seen"
    store.record_pass(P, [], LETTER, day(30))
    s = one(store)
    assert s.misses == 1 and status(s) == "seen"
    r = store.record_pass(P, [], LETTER, day(60))
    assert r.gone == 1
    s = one(store)
    assert s.gone_since == day(60) and status(s) == "gone"
    r = store.record_pass(P, [hit()], LETTER, day(90))
    assert r.back == 1
    s = one(store)
    assert s.gone_since is None and s.back_at == day(90) and s.misses == 0
    assert status(s) == "back"
    store.record_pass(P, [], LETTER, day(120))
    assert status(one(store)) == "back"
    r = store.record_pass(P, [], LETTER, day(150))
    s = one(store)
    assert r.gone == 1 and s.back_at is None and s.gone_since == day(150)


def test_seen_resets_misses(store):
    store.record_pass(P, [hit()], LETTER, day(0))
    store.record_pass(P, [], LETTER, day(30))
    r = store.record_pass(P, [hit()], LETTER, day(60))
    assert r.seen == 1 and one(store).misses == 0
    store.record_pass(P, [], LETTER, day(90))
    assert status(one(store)) == "seen"


def test_possible_and_no_letter_never_gone(store):
    store.record_pass(
        P,
        [hit(label=MatchLabel.POSSIBLE), hit("https://x.test/b", broker="radaris")],
        LETTER,
        day(0),
    )
    for n in (30, 60, 90, 120):
        store.record_pass(P, [], LETTER, day(n))
    for s in store.load().sightings:
        assert s.misses == 0 and status(s) == "seen"


def test_letter_must_be_before_now(store):
    store.record_pass(P, [hit()], {"spokeo": day(60)}, day(0))
    store.record_pass(P, [], {"spokeo": day(60)}, day(30))
    store.record_pass(P, [], {"spokeo": day(60)}, day(60))
    assert one(store).misses == 0


def test_dedupe_and_label_rules(store):
    r = store.record_pass(
        P,
        [
            hit(label=MatchLabel.POSSIBLE),
            hit(label=MatchLabel.CONFIRMED),
            hit("https://x.test/n", label=MatchLabel.NOT_ME),
        ],
        LETTER,
        day(0),
    )
    assert r.new == 1
    assert len(store.load().sightings) == 1 and one(store).label is MatchLabel.CONFIRMED
    store.record_pass(P, [hit(label=MatchLabel.POSSIBLE)], LETTER, day(30))
    assert one(store).label is MatchLabel.CONFIRMED
    store.record_pass("bo", [hit(label=MatchLabel.POSSIBLE)], LETTER, day(0))
    store.record_pass("bo", [hit(label=MatchLabel.LIKELY)], LETTER, day(30))
    b = next(s for s in store.load().sightings if s.person_id == "bo")
    assert b.label is MatchLabel.LIKELY


def test_pass_updates_person_and_household(store):
    store.record_pass(P, [hit()], LETTER, day(0))
    store.record_pass(P, [hit()], LETTER, day(30))
    f = store.load()
    assert f.people[0].passes == 2 and f.people[0].last_searched_at == day(30)
    assert all(r.household_id == HH for r in (*f.people, *f.sightings))


def test_due_and_claim(store, tmp_path):
    assert store.due(P, day(0))
    assert store.claim(P, day(0))
    p = sightings_path(tmp_path, HH)
    before = p.read_text()
    assert not store.claim(P, day(0))
    assert p.read_text() == before
    assert not store.claim(P, day(0) + timedelta(hours=23))
    assert store.claim(P, day(0) + timedelta(hours=24))


def test_search_interval(store):
    store.claim(P, day(0))
    store.record_pass(P, [], LETTER, day(0))
    assert not store.due(P, day(29))
    assert not store.claim(P, day(29))
    assert store.due(P, day(30))
    assert store.claim(P, day(30))


def test_write_mode_and_json(store, tmp_path):
    store.record_pass(P, [hit()], LETTER, day(0))
    p = sightings_path(tmp_path, HH)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    json.loads(p.read_text())
    assert not list(p.parent.glob("*.tmp")) and not (p.parent / f"{HH}.lock").exists()


def test_forget(store, tmp_path):
    store.record_pass(P, [hit()], LETTER, day(0))
    store.record_pass("bo", [hit("https://x.test/b")], LETTER, day(0))
    assert store.forget({P, "bo"}) == 0
    assert store.forget({P}) == 2
    f = store.load()
    assert [p.person_id for p in f.people] == [P]
    assert [s.person_id for s in f.sightings] == [P]
    assert stat.S_IMODE(sightings_path(tmp_path, HH).stat().st_mode) == 0o600


def test_forget_without_file_creates_nothing(store, tmp_path):
    assert store.forget(set()) == 0
    assert not (tmp_path / "sightings").exists()
