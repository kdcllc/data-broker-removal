"""The search step of `dbr scheduled` and `dbr sightings`, on a canned search client and
a fixed clock. Offline; fictional people only."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from dbr import cli
from dbr.household_settings import (
    HouseholdSettings,
    Schedule,
    dump_settings,
    load_settings,
    settings_path,
)
from dbr.search import SearchError, SearchHit
from dbr.sightings import SightingStore

from .conftest import FIXTURES

HID = "quill-family"
NOW = datetime(2026, 12, 15, 13, 0, 5, tzinfo=UTC)
KEY = "tvly-canned-key-0000"
HOUSEHOLD = """\
id: quill-family
residence_state: NC
members:
  - id: ada
    full_name: Ada Quillfeather
    birth_year: 1980
    addresses:
      - {city: Springfield, state: NC, street: 12 Elm Street}
    phones: ["555-0101"]
    emails: [ada@example.test]
    consent: self
  - id: ben
    full_name: Ben Quillfeather
    birth_year: 1982
    addresses:
      - {city: Springfield, state: NC}
    consent: agreed
  - id: kit
    full_name: Kit Quillfeather
    birth_year: 2012
    addresses:
      - {city: Springfield, state: NC, street: 98 Oak Lane}
    consent: guardian
  - id: zed
    full_name: Zed Quillfeather
    addresses:
      - {city: Springfield, state: NC}
    consent: none
"""
CATALOG = ("--catalog", str(FIXTURES / "search_catalog.yaml"))
PERSONAL = ["Quillfeather", "Ada", "Springfield", "Elm", "555-0101", "example.test/p/", KEY]


class FakeClient:
    """A canned SearchClient: records every query, never touches the network."""

    def __init__(self, on_query=None, fail_for=()) -> None:
        self.unmatched = False  # add a catalog-host hit that names nobody
        self.absent = False  # the listings are gone: only other sites answer
        self.namesake = False  # add a catalog-host hit for a namesake of another age
        self.queries: list = []
        self.on_query = on_query
        self.fail_for = fail_for

    def search(self, query):
        self.queries.append(query)
        if self.on_query:
            self.on_query(len(self.queries))
        if any(name in query.text for name in self.fail_for):
            raise SearchError("canned failure")
        name = query.text.split('"')[1]
        slug = name.lower().replace(" ", "-")
        other_site = SearchHit(url="https://elsewhere.example.test/x", title=name)
        if self.absent:
            return [other_site]
        extra = (
            [SearchHit(url="https://peoplefinder.example.test/about", title="About us")]
            if self.unmatched
            else []
        )
        if self.namesake:
            extra.append(
                SearchHit(
                    url=f"https://peoplefinder.example.test/p/{slug}-senior",
                    title=f"{name} in Springfield NC",
                    content=f"{name}, age 71, Springfield, NC",
                )
            )
        return [
            *extra,
            SearchHit(
                url=f"https://peoplefinder.example.test/p/{slug}",
                title=f"{name} in Springfield NC",
                content=f"{name}, age 46, Springfield, NC",
            ),
            other_site,
        ]


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("DBR_SENDING_ENABLED", "DBR_MAIL_VAULT_URI", "DBR_IMAP_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, "_now", lambda: NOW)
    hh = tmp_path / "household.yaml"
    hh.write_text(HOUSEHOLD)
    data = tmp_path / "data"
    data.mkdir()
    fake = FakeClient()
    monkeypatch.setattr(cli, "_search_client", lambda key: fake)

    class E:
        household = hh
        data_dir = data
        client = fake

    return E


def _keys(monkeypatch, *, azure=True, key=True) -> None:
    if azure:
        monkeypatch.setenv("DBR_SEARCH_ENABLED", "true")
    if key:
        monkeypatch.setenv("DBR_TAVILY_API_KEY", KEY)


def _settings(env, **fields) -> None:
    path = settings_path(env.data_dir, HID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_settings(HouseholdSettings(household_id=HID, **fields)))


def _scheduled(env, *extra) -> int:
    return cli.main(
        [
            "scheduled",
            "--household",
            str(env.household),
            "--data-dir",
            str(env.data_dir),
            *CATALOG,
            *extra,
        ]
    )


def _line(out: str) -> str:
    lines = [ln for ln in out.splitlines() if ln.startswith("search:")]
    assert len(lines) == 1, out
    return lines[0]


def _no_personal_data(out: str) -> None:
    for text in PERSONAL:
        assert text not in out


def test_two_adults_are_searched_and_the_minor_never(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    assert _scheduled(env) == 0
    out = capsys.readouterr().out
    assert len(env.client.queries) == 6
    texts = " ".join(q.text for q in env.client.queries)
    for forbidden in ("Kit", "Zed", "Elm", "Oak", "555", "example.test"):
        assert forbidden not in texts
    data = SightingStore(env.data_dir, HID).load()
    assert {p.person_id for p in data.people} == {"ada", "ben"}
    assert data.sightings and all(s.household_id == HID for s in data.sightings)
    line = _line(out)
    assert line.startswith("search: 2 people · 6 queries · new 2 · seen 0 · gone 0 · back 0")
    assert "other 6" in line and "failed" not in line
    _no_personal_data(out)


def test_it_runs_when_nothing_else_is_due(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, schedule=Schedule.OFF, search_requested=True)
    assert _scheduled(env) == 0
    out = capsys.readouterr().out
    assert "not due: the schedule is off" in out
    assert len(env.client.queries) == 6
    # The search step writes nothing to the settings file.
    assert load_settings(env.data_dir, HID).search_requested is True


def test_it_runs_after_the_cycle_steps_and_keeps_their_exit_code(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    order: list[str] = []

    async def cycle(args, settings):
        order.append("cycle")
        args.cycle_started = True
        return 1

    monkeypatch.setattr(cli, "_run", cycle)
    monkeypatch.setattr(cli, "_letters", cycle)
    monkeypatch.setattr(cli, "_inbox", cycle)
    env.client.on_query = lambda n: order.append("query")
    _settings(env, search_requested=True, schedule=Schedule.WEEKLY)
    assert _scheduled(env, "--mailbox-dir", str(FIXTURES / "mail")) == 1
    assert order[0] == "cycle" and "query" in order and order.index("query") > order.index("cycle")
    assert _line(capsys.readouterr().out).startswith("search: 2 people")


def test_no_exit_2_path_runs_the_search(env, monkeypatch, capsys):
    _keys(monkeypatch)
    (env.data_dir / "settings").mkdir()
    settings_path(env.data_dir, HID).write_text("{{ not yaml")
    assert _scheduled(env) == 2
    assert "search:" not in capsys.readouterr().out
    assert env.client.queries == []


@pytest.mark.parametrize(
    ("azure", "key", "household", "label"),
    [
        (False, True, True, "search: off (Azure switch off)"),
        (True, True, False, "search: off (household switch off)"),
        (True, False, True, "search: no key"),
    ],
)
def test_a_closed_gate_or_no_key_sends_nothing(
    env, monkeypatch, capsys, azure, key, household, label
):
    _keys(monkeypatch, azure=azure, key=key)
    _settings(env, search_requested=household)
    assert _scheduled(env) == 0
    assert _line(capsys.readouterr().out) == label
    assert env.client.queries == []
    assert not (env.data_dir / "sightings").exists()


def test_an_invalid_search_requested_value_is_off(env, monkeypatch, capsys):
    _keys(monkeypatch)
    path = settings_path(env.data_dir, HID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"household_id: {HID}\nsearch_requested: maybe\n")
    assert _scheduled(env) == 0
    assert _line(capsys.readouterr().out).startswith("search: off")
    assert env.client.queries == []
    assert not (env.data_dir / "sightings").exists()


def test_gate_off_with_no_sightings_file_creates_nothing(env, capsys):
    assert _scheduled(env) == 0
    assert _line(capsys.readouterr().out).startswith("search: off")
    assert sorted(p.name for p in env.data_dir.iterdir()) == []


def test_the_key_comes_from_the_app_vault_when_not_in_the_environment(env, monkeypatch, capsys):
    _keys(monkeypatch, key=False)
    monkeypatch.setenv("DBR_APP_VAULT_URI", "https://kv-app-example.vault.azure.net/")
    monkeypatch.setenv("AZURE_CLIENT_ID", "client-id-example")
    _settings(env, search_requested=True)
    made: list = []
    seen_keys: list = []

    class Vault:
        def __init__(self, uri, client_id):
            made.append((uri, client_id))

        def get(self, name):
            seen_keys.append(name)
            return KEY

    monkeypatch.setattr(cli, "_app_vault", Vault)
    monkeypatch.setattr(cli, "_search_client", lambda key: seen_keys.append(key) or env.client)
    assert _scheduled(env) == 0
    assert made == [("https://kv-app-example.vault.azure.net/", "client-id-example")]
    assert seen_keys == ["dbr-tavily-key", KEY]
    assert len(env.client.queries) == 6
    assert KEY not in capsys.readouterr().out


def test_a_missing_vault_secret_is_no_key(env, monkeypatch, capsys):
    _keys(monkeypatch, key=False)
    monkeypatch.setenv("DBR_APP_VAULT_URI", "https://kv-app-example.vault.azure.net/")
    _settings(env, search_requested=True)

    class Vault:
        def __init__(self, uri, client_id): ...

        def get(self, name):
            return None

    monkeypatch.setattr(cli, "_app_vault", Vault)
    assert _scheduled(env) == 0
    assert _line(capsys.readouterr().out) == "search: no key"
    assert env.client.queries == []


def test_the_vault_is_not_read_when_nobody_is_due(env, monkeypatch, capsys):
    _keys(monkeypatch, key=False)
    monkeypatch.setenv("DBR_APP_VAULT_URI", "https://kv-app-example.vault.azure.net/")
    _settings(env, search_requested=True)
    store = SightingStore(env.data_dir, HID)
    for pid in ("ada", "ben"):
        assert store.claim(pid, NOW - timedelta(hours=1))

    def boom(uri, client_id):
        raise AssertionError("the vault was read")

    monkeypatch.setattr(cli, "_app_vault", boom)
    assert _scheduled(env) == 0
    assert _line(capsys.readouterr().out) == "search: nothing due"


def test_two_checks_back_to_back_query_once(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    assert _scheduled(env) == 0
    assert len(env.client.queries) == 6
    assert _scheduled(env) == 0
    assert len(env.client.queries) == 6
    assert "nothing due" in _line(capsys.readouterr().out.split("household")[-1])


def test_a_claim_refused_means_no_query_for_that_person(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    # Another check claims ada between this one's due test and its claim.
    real = cli.SightingStore.claim

    def claim(self, person_id, now):
        if person_id == "ada":
            real(self, person_id, now)
        return real(self, person_id, now)

    monkeypatch.setattr(cli.SightingStore, "claim", claim)
    assert _scheduled(env) == 0
    assert len(env.client.queries) == 3
    assert all("Ben" in q.text for q in env.client.queries)
    assert _line(capsys.readouterr().out).startswith("search: 1 people · 3 queries")


def test_the_household_switch_off_between_queries_stops_the_step(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)

    def close(n):
        if n == 1:
            _settings(env, search_requested=False)

    env.client.on_query = close
    assert _scheduled(env) == 0
    assert len(env.client.queries) == 1
    data = SightingStore(env.data_dir, HID).load()
    assert data.sightings == []
    (ada,) = data.people
    assert ada.person_id == "ada" and ada.last_attempt_at == NOW
    assert ada.last_searched_at is None and ada.passes == 0
    assert _line(capsys.readouterr().out).startswith("search: 0 people · 1 queries")


def test_a_search_error_fails_that_person_only(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    env.client.fail_for = ("Ada",)
    assert _scheduled(env) == 0
    out = capsys.readouterr().out
    assert _line(out).startswith("search: 1 people · 4 queries")
    assert _line(out).endswith("· failed 1")
    data = SightingStore(env.data_dir, HID).load()
    by = {p.person_id: p for p in data.people}
    assert by["ada"].last_searched_at is None and by["ada"].last_attempt_at == NOW
    assert by["ben"].last_searched_at == NOW


def test_an_unexpected_error_is_a_line_and_not_an_exit_code(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)

    def boom(self, person_id, now):
        raise ValueError("secret detail Quillfeather")

    monkeypatch.setattr(cli.SightingStore, "due", boom)
    assert _scheduled(env) == 0
    out = capsys.readouterr().out
    assert _line(out) == "search: error ValueError"
    _no_personal_data(out)


def test_consent_withdrawn_removes_sightings_with_the_gate_off(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    assert _scheduled(env) == 0
    capsys.readouterr()
    store = SightingStore(env.data_dir, HID)
    assert {s.person_id for s in store.load().sightings} == {"ada", "ben"}
    env.household.write_text(HOUSEHOLD.replace("consent: agreed", "consent: none"))
    monkeypatch.delenv("DBR_SEARCH_ENABLED")
    assert _scheduled(env) == 0
    assert _line(capsys.readouterr().out).startswith("search: off")
    data = store.load()
    assert {s.person_id for s in data.sightings} == {"ada"}
    assert {p.person_id for p in data.people} == {"ada"}


def test_sightings_command_prints_ids_labels_and_dates_only(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    assert _scheduled(env) == 0
    capsys.readouterr()
    assert (
        cli.main(["sightings", "--household", str(env.household), "--data-dir", str(env.data_dir)])
        == 0
    )
    out = capsys.readouterr().out
    assert "ada:" in out and "peoplefinder-example:" in out
    assert "first seen 2026-12-15" in out and "totals: 2 sightings · seen 2" in out
    _no_personal_data(out)
    assert "http" not in out


def test_sightings_command_with_nothing_stored(env, capsys):
    assert (
        cli.main(["sightings", "--household", str(env.household), "--data-dir", str(env.data_dir)])
        == 0
    )
    assert "no sightings yet" in capsys.readouterr().out


def test_sightings_command_with_a_corrupt_file_exits_2(env, capsys):
    path = SightingStore(env.data_dir, HID).path
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"household_id": "other-family"}))
    assert (
        cli.main(["sightings", "--household", str(env.household), "--data-dir", str(env.data_dir)])
        == 2
    )


@pytest.mark.parametrize("command", ["run", "scheduled"])
@pytest.mark.parametrize("flag", ["--searcher", "--fixtures", "--pages", "--flows"])
def test_the_old_search_options_stay_unrecognised(command, flag):
    with pytest.raises(SystemExit) as exc:
        cli.main([command, flag, "x"])
    assert exc.value.code == 2


def test_an_unmatched_catalog_hit_is_not_counted_as_other(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    env.client.unmatched = True
    assert _scheduled(env) == 0
    line = _line(capsys.readouterr().out)
    # Only the 6 results from a site outside the catalog; the 6 unmatched catalog-host
    # results are not "other".
    assert "other 6" in line


def test_a_catalog_hit_with_a_conflicting_age_is_other_and_not_a_sighting(env, monkeypatch, capsys):
    _keys(monkeypatch)
    _settings(env, search_requested=True)
    env.client.namesake = True  # age 71 by the name; the adults are 46 and 44 in 2026
    assert _scheduled(env) == 0
    line = _line(capsys.readouterr().out)
    # 6 results from a site outside the catalog plus the 6 not_me results.
    assert "new 2 " in line and line.endswith("other 12")
    sightings = SightingStore(env.data_dir, HID).load().sightings
    assert len(sightings) == 2
    assert not any(s.url.endswith("-senior") for s in sightings)


def test_letters_sent_is_the_earliest_per_broker_and_makes_a_missing_listing_gone(
    env, monkeypatch, capsys
):
    from dbr.ledger import Thread
    from dbr.models import LetterKind

    _keys(monkeypatch)
    _settings(env, search_requested=True)
    early, late = NOW - timedelta(days=10), NOW + timedelta(days=40)

    class FakeLedger:
        def __init__(self, data_dir, household_id): ...

        def threads(self):
            return [
                Thread(
                    key=f"t{i}",
                    person_id="ada",
                    broker_id="peoplefinder-example",
                    kind=LetterKind.DIRECT,
                    sent_at=at,
                )
                for i, at in enumerate((late, early))
            ]

    monkeypatch.setattr(cli, "Ledger", FakeLedger)
    clock = {"now": NOW}
    monkeypatch.setattr(cli, "_now", lambda: clock["now"])
    assert _scheduled(env) == 0  # found
    capsys.readouterr()
    env.client.absent = True
    for days in (31, 62):
        clock["now"] = NOW + timedelta(days=days)
        assert _scheduled(env) == 0
        out = capsys.readouterr().out
    assert "gone 1" in _line(out)
    (ada,) = [s for s in SightingStore(env.data_dir, HID).load().sightings if s.person_id == "ada"]
    assert ada.gone_since == NOW + timedelta(days=62)
