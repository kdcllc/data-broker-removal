from datetime import UTC, datetime, timedelta

import pytest

from dbr.models import SearchStatus, search_counts
from dbr.search import RescanPolicy, rescan_days

NOW = datetime(2026, 6, 1, tzinfo=UTC)
H = "home-test"


def test_not_due_status_exists_and_is_counted():
    assert SearchStatus("not_due") is SearchStatus.NOT_DUE
    assert search_counts([])["not_due"] == 0


def test_rescan_days_is_stable_bounded_and_varied():
    assert rescan_days(H, "a", "b") == rescan_days(H, "a", "b")
    days = {rescan_days(H, f"p{i}", f"b{i % 7}") for i in range(500)}
    assert all(30 <= d <= 45 for d in days)
    assert len(days) >= 10


def test_due_boundaries():
    gap = rescan_days(H, "p", "b")
    last = NOW - timedelta(days=gap)
    assert RescanPolicy(H, {("p", "b"): last}, NOW).due("p", "b")
    assert not RescanPolicy(H, {("p", "b"): last + timedelta(seconds=1)}, NOW).due("p", "b")
    assert RescanPolicy(H, {}, NOW).due("p", "b")
    assert RescanPolicy(H, {}, NOW).next_due("p", "b") is None
    assert RescanPolicy(H, {("p", "b"): last}, NOW).next_due("p", "b") == NOW


def test_naive_datetimes_raise():
    with pytest.raises(ValueError):
        RescanPolicy(H, {}, datetime(2026, 6, 1))
    with pytest.raises(ValueError):
        RescanPolicy(H, {("p", "b"): datetime(2026, 5, 1)}, NOW)


def _search(at, status="found", person="p", broker="b", household=H, step="search"):
    return {"at": at, "household_id": household, "step": step, "person_id": person,
            "broker_id": broker, "status": status}  # fmt: skip


def test_from_evidence_keeps_latest_found_or_none_and_ignores_noise():
    lines = [
        _search("2026-05-01T00:00:00+00:00", status="none"),
        _search("2026-04-01T00:00:00+00:00"),
        _search("2026-05-20T00:00:00+00:00", status="blocked"),
        _search("2026-05-21T00:00:00+00:00", status="error"),
        _search("2026-05-22T00:00:00+00:00", status="no_flow"),
        _search("2026-05-23T00:00:00+00:00", status="not_due"),
        _search("2026-05-24T00:00:00+00:00", household="other"),
        _search("2026-05-25T00:00:00+00:00", step="match"),
        _search("garbled"),
        _search(None),
        _search("2026-05-26T00:00:00"),
        {"step": "search", "household_id": H, "status": "found", "at": "2026-05-27T00:00:00+00:00"},
        _search("2026-05-28T00:00:00+00:00", person=3),
    ]
    p = RescanPolicy.from_evidence(lines, H, NOW)
    assert p.last_loaded == {("p", "b"): datetime(2026, 5, 1, tzinfo=UTC)}


def _match(at, decision, person="p", broker="b"):
    return {"at": at, "household_id": H, "step": "match", "person_id": person,
            "broker_id": broker, "decision": decision}  # fmt: skip


def test_recheck_makes_a_pair_due_only_when_not_older_than_the_search():
    found = _search("2026-05-30T00:00:00+00:00")
    assert not RescanPolicy.from_evidence([found], H, NOW).due("p", "b")
    later = _match("2026-05-30T00:00:01+00:00", "recheck")
    assert RescanPolicy.from_evidence([found, later], H, NOW).due("p", "b")
    same = _match("2026-05-30T00:00:00+00:00", "recheck")
    assert RescanPolicy.from_evidence([found, same], H, NOW).due("p", "b")
    older = _match("2026-05-29T00:00:00+00:00", "recheck")
    assert not RescanPolicy.from_evidence([found, older], H, NOW).due("p", "b")
    assert RescanPolicy.from_evidence([found, later, older], H, NOW).due("p", "b")
    for d in ("file", "skip"):
        other = _match("2026-05-31T00:00:00+00:00", d)
        assert not RescanPolicy.from_evidence([found, other], H, NOW).due("p", "b")
