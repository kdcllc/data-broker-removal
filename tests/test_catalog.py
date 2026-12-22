"""The catalog importer (scripts/import_brokers.py) and the bundled catalog it produced."""

import ast
import importlib.util
import json
import socket
import subprocess
import sys
from collections import Counter

import pytest
import yaml

from dbr.catalog import load_catalog
from dbr.models import BrokerTier

from .conftest import ROOT

_spec = importlib.util.spec_from_file_location("import_brokers", ROOT / "scripts/import_brokers.py")
assert _spec and _spec.loader
ib = importlib.util.module_from_spec(_spec)
sys.modules["import_brokers"] = ib
_spec.loader.exec_module(ib)

role_rank = ib.role_rank

SEEDS = [
    {"id": "seedco", "name": "SeedCo", "domain": "seedco.test", "kind": "people_search"},
    {"id": "bigco", "name": "BigCo", "domain": "bigco.test", "kind": "registered_broker"},
]
PS = frozenset({"finder.test"})
BIG = frozenset({"bigco.test", "huge.test"})


def entry(name, website, email="", rights="", **kw):
    return {
        "name": name,
        "website": website,
        "email": email,
        "rights_url": rights,
        "source": "california registry",
        **kw,
    }


def run(brokers):
    keyed = {f"k{n}": e for n, e in enumerate(brokers, 1)}
    entries, seed_channels, stats = ib.build({"brokers": keyed}, SEEDS, PS, BIG)
    by_domain = {e["domain"]: e for e in entries}
    assert len(by_domain) == len(entries)  # one entry per domain
    assert len({e["privacy_email"] for e in entries if "privacy_email" in e}) == len(
        [e for e in entries if "privacy_email" in e]
    )  # one entry per mailbox
    return by_domain, seed_channels, stats


# --- role filter ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "local",
    ["privacy", "dpo", "legal", "compliance", "optout", "opt-out", "ccpa", "dsar", "removal",
     "remove", "support", "info", "contact", "customercare", "customerservice", "help",
     "consumerrights", "datarequest", "privacy.inquiries", "consumer.documents", "dataprivacy",
     "privacy-team", "askprivacy", "membersupport"],
)  # fmt: skip
def test_role_local_parts_are_kept(local):
    assert role_rank(local) is not None


@pytest.mark.parametrize(
    "local",
    ["first.last", "jsmith", "john", "mary.jones", "privacy.jsmith", "legalsam", "sales",
     "billing", "x", "privacy+tag", ""],
)  # fmt: skip
def test_personal_and_other_local_parts_are_dropped(local):
    assert role_rank(local) is None


def test_privacy_is_preferred_over_legal_over_general():
    assert role_rank("privacy") < role_rank("legal") < role_rank("support")
    got, _, _ = run(
        [entry("A", "a.test", "support@a.test; legal@a.test; privacy@a.test", "https://a.test/p")]
    )
    assert got["a.test"]["privacy_email"] == "privacy@a.test"
    got, _, _ = run([entry("A", "a.test", "support@a.test; legal@a.test")])
    assert got["a.test"]["privacy_email"] == "legal@a.test"


def test_personal_and_free_mail_are_dropped_and_counted():
    got, _, stats = run(
        [
            entry("A", "a.test", "jsmith@a.test", "https://a.test/optout"),
            entry("B", "b.test", "privacy@gmail.com", "https://b.test/optout"),
            entry("C", "c.test", "first.last@c.test; privacy@c.test"),
        ]
    )
    assert "privacy_email" not in got["a.test"] and "privacy_email" not in got["b.test"]
    assert got["c.test"]["privacy_email"] == "privacy@c.test"
    assert stats["emails_dropped"] == 3
    assert "Email addresses dropped" in ib.render(list(got.values()), stats)


# --- pages, domains, dropping --------------------------------------------------------------


def test_opt_out_url_is_cleaned_and_must_be_https_on_the_domain():
    got, _, _ = run(
        [
            entry("A", "https://www.a.test", "", "https://www.a.test/privacy;"),
            entry("B", "b.test", "", "http://b.test/optout"),
            entry("C", "c.test", "", "https://evil.example/c.test"),
            entry("D", "d.test", "", "https://opt.d.test/x junk"),
            entry("E", "e.test", "", "e.test/privacy"),
            entry("F", "f.test", "privacy@f.test", "https://f.test.evil.example/"),
        ]
    )
    assert got["a.test"]["opt_out_url"] == "https://www.a.test/privacy"
    assert got["d.test"]["opt_out_url"] == "https://opt.d.test/x"
    for d in ("b.test", "c.test", "e.test"):
        assert d not in got  # neither a mailbox nor a usable page: dropped
    assert "opt_out_url" not in got["f.test"]


def test_entry_without_channel_or_domain_is_dropped_and_counted():
    got, _, stats = run(
        [
            entry("NoChannel", "nc.test"),
            entry("NoDomain", "not a site"),
            entry("Ok", "ok.test", "privacy@ok.test"),
        ]
    )
    assert list(got) == ["ok.test"]
    assert stats["no_channel"] == 1 and stats["no_domain"] == 1
    text = ib.render(list(got.values()), stats)
    assert "no valid domain 1" in text and "neither a role mailbox nor an https page 1" in text


def test_domain_is_the_first_valid_website_without_www():
    got, _, _ = run([entry("A", "junk; WWW.First.test; second.test", "privacy@first.test")])
    assert list(got) == ["first.test"] and got["first.test"]["id"] == "first-test"


def test_only_us_entries_and_no_platform_entries():
    got, _, _ = run(
        [
            entry("Eu", "eu.test", "privacy@eu.test", only=["eu"]),
            entry("Ca", "ca.test", "privacy@ca.test", only=["california", "texas"]),
            entry("Plat", "plat.test", "privacy@plat.test", source="platform, read on its pages"),
            entry("Any", "any.test", "privacy@any.test"),
        ]
    )
    assert sorted(got) == ["any.test", "ca.test"]


# --- merging ---------------------------------------------------------------------------------


def test_same_as_group_picks_channels_from_all_members():
    got, _, _ = run(
        [
            entry("Root", "root.test"),
            entry("Copy", "copy.test", "privacy@copy.test", "https://copy.test/x", same_as="k1"),
            entry("Page", "root.test", "", "https://root.test/optout", same_as="k1"),
        ]
    )
    assert list(got) == ["root.test"]
    assert got["root.test"]["privacy_email"] == "privacy@copy.test"
    assert got["root.test"]["mail_domain"] == "copy.test"
    assert got["root.test"]["opt_out_url"] == "https://root.test/optout"


def test_same_as_links_are_followed_by_key():
    brokers = {
        "k1": entry("Root", "root.test"),
        "k2": entry("Copy", "root.test", "privacy@root.test", same_as="k1"),
    }
    entries, _, _ = ib.build({"brokers": brokers}, SEEDS, PS, BIG)
    assert [e["domain"] for e in entries] == ["root.test"]
    assert entries[0]["privacy_email"] == "privacy@root.test"


def test_entries_sharing_a_domain_or_mailbox_or_mail_domain_merge():
    got, _, _ = run(
        [
            entry("One", "one.test", "privacy@one.test"),
            entry("OneAgain", "www.one.test", "legal@one.test"),
            entry("Two", "two.test", "privacy@shared.test"),
            entry("TwoMail", "twomail.test", "privacy@shared.test"),
            entry("Three", "three.test", "privacy@mail.example"),
            entry("ThreeHost", "threehost.test", "support@mail.example"),
            entry("Four", "four.test", "privacy@help.zendesk.example"),
            entry("FourOther", "fourother.test", "privacy@other.zendesk.example"),
        ]
    )
    assert "twomail.test" not in got and "two.test" in got
    assert "threehost.test" not in got and "three.test" in got
    # shared hosts compare as the full host: different zendesk subdomains stay apart
    assert "four.test" in got and "fourother.test" in got
    assert got["four.test"]["mail_domain"] == "help.zendesk.example"
    assert "mail_domain" not in got["one.test"]


def test_entry_whose_mail_is_under_another_entrys_domain_merges_into_it():
    got, _, _ = run(
        [
            entry("Parent", "parent.test", "privacy@parent.test"),
            entry("Child", "child.test", "privacy@legal.parent.test"),
            entry("Sibling", "sibling.test", "privacy@parent.test"),
        ]
    )
    assert list(got) == ["parent.test"]


def test_seed_domain_is_not_imported_and_fills_the_seed():
    got, seeds, _ = run(
        [
            entry(
                "SeedCo Group",
                "seedco.test; other-site.test",
                "privacy@seedco.test",
                "https://www.seedco.test/optout",
            ),
            entry("Other", "x.test", "privacy@x.test"),
            entry("Via site", "www.seedco.test", "privacy@elsewhere.test"),
        ]
    )
    assert sorted(got) == ["x.test"]
    assert seeds["seedco"] == ("privacy@seedco.test", "https://www.seedco.test/optout")
    assert seeds["bigco"] == (None, None)


def test_seed_mailbox_is_not_reused_by_an_import():
    got, seeds, stats = run(
        [
            entry("SeedCo", "seedco.test", "privacy@parent.test"),
            entry("Reuse", "reuse.test", "privacy@parent.test"),
        ]
    )
    assert seeds["seedco"][0] == "privacy@parent.test"
    assert "reuse.test" not in got and got == {}
    assert stats["absorbed_by_seed_mailbox"] == 1


def test_separate_company_under_a_seed_domain_gets_its_own_entry(monkeypatch):
    monkeypatch.setattr(ib, "SEPARATE_FROM_SEED", frozenset({"risk.seedco.test"}))
    got, seeds, _ = run(
        [
            entry("SeedCo", "seedco.test", "privacy@seedco.test"),
            entry("Seed Risk", "https://risk.seedco.test", "consumer.documents@riskmail.test"),
        ]
    )
    assert seeds["seedco"][0] == "privacy@seedco.test"
    assert got["risk.seedco.test"]["privacy_email"] == "consumer.documents@riskmail.test"


def test_portal_and_shared_person_hosts_are_never_websites_or_pages():
    got, _, stats = run(
        [
            entry("Zed", "zed.onetrust.com; real-zed.test", "privacy@real-zed.test",
                  "https://zed.onetrust.com/form"),
            entry("Yan", "yan.onetrust.com", "privacy@yan.test"),
            entry("OnlyPortal", "x.trustsuperset.com; y.dporganizer.com",
                  "privacy@onlyportal.test"),
            entry("NoMail", "z.onetrust.com"),
        ]
    )  # fmt: skip
    assert sorted(got) == ["onlyportal.test", "real-zed.test", "yan.test"]
    assert "opt_out_url" not in got["real-zed.test"]
    assert stats["excluded_hosts"] >= 5 and stats["domain_from_mailbox"] == 2
    assert stats["no_domain"] == 1  # the company with only a portal site and no mailbox
    assert "Portal and shared-person hosts skipped" in ib.render(list(got.values()), stats)


def test_page_on_a_shared_person_host_is_not_a_page(monkeypatch):
    monkeypatch.setattr(ib, "SHARED_PERSONAL_HOSTS", frozenset({"agents.big.test"}))
    monkeypatch.setattr(ib, "EXCLUDED_HOSTS", ib.PORTAL_HOSTS | {"agents.big.test"})
    got, _, _ = run(
        [entry("Big", "big.test", "privacy@big.test", "https://agents.big.test/jo-doe")]
    )
    assert "opt_out_url" not in got["big.test"]


def test_the_real_farmers_agents_host_is_excluded():
    assert {"agents.farmers.com"} <= ib.SHARED_PERSONAL_HOSTS
    assert ib.clean_url("https://agents.farmers.com/somebody", "farmers.com") is None


def test_near_miss_mail_host_is_dropped():
    got, _, _ = run([entry("Intent", "intent.test", "privacy@intentisfy.io; legal@intent.test")])
    assert got["intent.test"]["privacy_email"] == "legal@intent.test"
    assert ib.classify_email("privacy@intentisfy.io") is None


def test_query_strings_and_fragments_are_stripped_unless_needed():
    assert (
        ib.clean_url("https://a.test/p/?utm_source=x&gclid=1#top", "a.test") == "https://a.test/p/"
    )
    assert ib.clean_url("https://a.test/policies?name=privacy-policy", "a.test").endswith(
        "?name=privacy-policy"
    )
    assert ib.clean_url("https://a.test/p?name=x&hs_preview=tok", "a.test") == "https://a.test/p"


def test_display_names_replace_subsidiary_names_for_curated_tiers_only():
    got, _, _ = run(
        [
            entry("Huge Legal Entity LLC", "huge.test", "privacy@huge.test"),
            entry("Plain Legal Entity LLC", "plain.test", "privacy@plain.test"),
        ]
    )
    monkey = dict(ib.DISPLAY_NAMES, **{"huge.test": "Huge"})
    ib.DISPLAY_NAMES.update(monkey)
    try:
        got, _, _ = run(
            [
                entry("Huge Legal Entity LLC", "huge.test", "privacy@huge.test"),
                entry("Plain Legal Entity LLC", "plain.test", "privacy@plain.test"),
            ]
        )
    finally:
        del ib.DISPLAY_NAMES["huge.test"]
    assert got["huge.test"]["name"] == "Huge"
    assert got["plain.test"]["name"] == "Plain Legal Entity LLC"
    assert ib.DISPLAY_NAMES["equifax.com"] == "Equifax"


@pytest.mark.parametrize("local", ["consumerjohn", "removsmith", "consumer.jsmith", "removed"])
def test_open_wildcards_do_not_admit_names(local):
    assert role_rank(local) is None


def test_ids_are_valid_unique_slugs_distinct_from_seed_ids():
    got, _, _ = run(
        [
            entry("A", "a-b.test", "privacy@a-b.test"),
            entry("B", "a.b.test", "privacy@a.b.test"),
            entry("C", "seedco-test.test", "privacy@seedco-test.test"),
        ]
    )
    ids = [e["id"] for e in got.values()]
    assert len(set(ids)) == 3 and not set(ids) & {"seedco", "bigco"}
    assert all(ib._SLUG_JUNK.sub("", i) == i for i in ids)


# --- tiers ----------------------------------------------------------------------------------


def test_tiers_and_default_off():
    got, _, stats = run(
        [
            entry("Finder", "finder.test", "privacy@finder.test"),
            entry("Huge", "huge.test", "privacy@huge.test"),
            entry("Plain", "plain.test", "privacy@plain.test"),
        ]
    )
    assert got["finder.test"]["kind"] == "people_search" and "default_off" not in got["finder.test"]
    assert got["huge.test"]["tier"] == "largest" and "default_off" not in got["huge.test"]
    assert got["plain.test"]["default_off"] is True and "tier" not in got["plain.test"]
    assert (stats["tier_people_search"], stats["tier_largest"], stats["tier_other"]) == (1, 1, 1)


def test_curated_lists_are_small_and_disjoint():
    assert not ib.PEOPLE_SEARCH_DOMAINS & ib.LARGEST_DOMAINS
    assert 10 <= len(ib.LARGEST_DOMAINS) <= 20
    assert {"lexisnexis.com", "acxiom.com"} <= ib.LARGEST_DOMAINS


# --- determinism, files, network -----------------------------------------------------------


def _write_source(tmp_path):
    brokers = {
        "k2": entry("B", "b.test", "privacy@b.test"),
        "k1": entry("A", "a.test", "privacy@a.test", "https://a.test/p"),
        "k3": entry("Seed", "seedco.test", "privacy@seedco.test"),
    }
    src = tmp_path / "brokers.json"
    src.write_text(json.dumps({"brokers": brokers}))
    seeds = tmp_path / "seeds.yaml"
    seeds.write_text(yaml.safe_dump({"brokers": SEEDS}))
    return src, seeds


def test_same_input_gives_byte_identical_output_sorted_by_id(tmp_path, capsys):
    src, seeds = _write_source(tmp_path)
    outs = []
    for n in (1, 2):
        out = tmp_path / f"out{n}.yaml"
        assert ib.main(["--source", str(src), "--out", str(out), "--seeds", str(seeds)]) == 0
        outs.append(out.read_bytes())
    assert outs[0] == outs[1]
    data = yaml.safe_load(outs[0])["brokers"]
    assert [b["id"] for b in data] == sorted(b["id"] for b in data) == ["a-test", "b-test"]
    assert "seed seedco: privacy_email=privacy@seedco.test" in capsys.readouterr().out


def test_source_is_required():
    with pytest.raises(SystemExit):
        ib.main([])


def test_importer_and_loading_never_touch_the_network(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    src, seeds = _write_source(tmp_path)
    ib.main(["--source", str(src), "--out", str(tmp_path / "o.yaml"), "--seeds", str(seeds)])
    load_catalog()
    tree = ast.parse((ROOT / "scripts/import_brokers.py").read_text())
    imported = {
        (n.module if isinstance(n, ast.ImportFrom) else a.name).split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in (n.names if isinstance(n, ast.Import) else [n])
    }
    assert imported <= {"__future__", "argparse", "json", "re", "sys", "collections",
                        "dataclasses", "pathlib", "urllib", "yaml"}  # fmt: skip
    assert "urlopen" not in ast.unparse(tree)


# --- the bundled catalog -----------------------------------------------------------------------

SEED_IDS = {
    "spokeo", "whitepages", "radaris", "intelius", "beenverified", "truepeoplesearch",
    "fastpeoplesearch", "infotracer", "mylife", "acxiom", "lexisnexis",
}  # fmt: skip


def test_bundled_catalog_holds_seeds_then_imported():
    brokers = load_catalog()
    assert len(brokers) >= 400
    seed_file = yaml.safe_load((ROOT / "src/dbr/catalog/brokers.yaml").read_text())["brokers"]
    assert [b.id for b in brokers[:11]] == [b["id"] for b in seed_file]
    assert {b.id for b in brokers[:11]} == SEED_IDS
    seeds = {b.id: b for b in brokers[:11]}
    assert all(b.privacy_email for i, b in seeds.items() if i != "radaris")
    assert seeds["radaris"].privacy_email is None and seeds["radaris"].opt_out_url is None
    assert {seeds[i].tier for i in ("lexisnexis", "acxiom")} == {BrokerTier.LARGEST}


def test_bundled_imports_have_channels_and_are_off_unless_curated():
    imported = load_catalog()[11:]
    assert sum(1 for b in imported if b.privacy_email) >= 300
    for b in imported:
        assert b.privacy_email or (b.opt_out_url or "").startswith("https://"), b.id
        if b.tier is BrokerTier.OTHER:
            assert b.default_off, b.id
        else:
            assert not b.default_off, b.id
    assert Counter(b.tier for b in imported)[BrokerTier.OTHER] > 300


def test_bundled_emails_are_role_mailboxes_and_pages_are_on_the_domain():
    for b in load_catalog():
        if b.privacy_email:
            local, host = b.privacy_email.split("@")
            assert role_rank(local) is not None, b.privacy_email
            assert host not in ib.FREE_MAIL
            assert (b.mail_domain is None) == ib.under(host, b.domain), b.id
        if b.opt_out_url:
            host = b.opt_out_url.split("/")[2].removeprefix("www.")
            assert b.opt_out_url.startswith("https://") and ib.under(host, b.domain), b.id


def test_load_catalog_checks_unique_ids_domains_and_mailboxes(tmp_path):
    def load(*rows):
        f = tmp_path / "c.yaml"
        f.write_text(yaml.safe_dump({"brokers": list(rows)}))
        return load_catalog(f)

    a = {"id": "a", "name": "A", "domain": "a.test", "kind": "people_search"}
    b = {"id": "b", "name": "B", "domain": "b.test", "kind": "people_search"}
    assert len(load(a, b)) == 2
    with pytest.raises(ValueError, match="ids"):
        load(a, {**b, "id": "a"})
    with pytest.raises(ValueError, match="domains"):
        load(a, {**b, "domain": "a.test"})
    with pytest.raises(ValueError, match="mailboxes"):
        load({**a, "privacy_email": "privacy@x.test"}, {**b, "privacy_email": "Privacy@x.test"})


def test_both_yaml_files_ship_in_the_package_and_wheel():
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert 'packages = ["src/dbr"]' in pyproject  # the whole package directory, data files too
    for name in ("brokers.yaml", "us_registry.yaml"):
        assert (ROOT / "src/dbr/catalog" / name).is_file()
    tracked = subprocess.run(
        ["git", "check-ignore", "src/dbr/catalog/us_registry.yaml", "src/dbr/catalog/brokers.yaml"],
        cwd=ROOT, capture_output=True, text=True,
    )  # fmt: skip
    assert tracked.returncode == 1  # neither file is git-ignored


def test_third_party_notice_carries_the_mit_text():
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text()
    assert "Copyright (c) 2026 The fuck_data_brokers contributors" in text
    assert "Permission is hereby granted, free of charge" in text
    assert "26930d3a5a6e4f106cdb40789b8dee218d26d287" in text
    for name in ("brokers.yaml", "us_registry.yaml"):
        head = (ROOT / "src/dbr/catalog" / name).read_text().split("brokers:")[0]
        assert "26930d3a5a6e4f106cdb40789b8dee218d26d287" in head
    assert "California" in (ROOT / "src/dbr/catalog/us_registry.yaml").read_text()[:600]


def test_entries_are_sorted_by_id_not_domain():
    entries, _, _ = ib.build(
        {
            "brokers": {
                "k1": entry("Big", "big.test", "privacy@big.test"),
                "k2": entry("Village", "big-village.test", "privacy@big-village.test"),
            }
        },
        SEEDS, PS, BIG,
    )  # fmt: skip
    assert [e["id"] for e in entries] == ["big-test", "big-village-test"]
    assert [e["domain"] for e in entries] == ["big.test", "big-village.test"]


# --- aliases -------------------------------------------------------------------------------

_INTELIUS_ALIASES = ["ussearch.com", "zabasearch.com", "addresses.com", "peoplelookup.com",
                     "publicrecords.com"]  # fmt: skip


def _catalog_file(tmp_path, rows):
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump({"brokers": rows}))
    return path


def test_alias_repeating_another_brokers_domain_or_alias_fails_to_load(tmp_path):
    a = {"id": "a-test", "name": "A", "domain": "a.test", "kind": "people_search"}
    b = {"id": "b-test", "name": "B", "domain": "b.test", "kind": "people_search"}
    with pytest.raises(ValueError, match="must be unique"):
        load_catalog(_catalog_file(tmp_path, [a, {**b, "aliases": ["a.test"]}]))
    with pytest.raises(ValueError, match="must be unique"):
        load_catalog(_catalog_file(tmp_path, [{**a, "aliases": ["x.test"]},
                                              {**b, "aliases": ["x.test"]}]))  # fmt: skip
    ok = load_catalog(_catalog_file(tmp_path, [{**a, "aliases": ["x.test"]}, b]))
    assert ok[0].aliases == ["x.test"]


def test_bundled_catalog_loads_and_intelius_has_its_aliases():
    catalog = load_catalog()
    by_id = {b.id: b for b in catalog}
    assert by_id["intelius"].aliases == _INTELIUS_ALIASES
    domains = {b.domain for b in catalog}
    assert not domains & set(_INTELIUS_ALIASES)


def test_importer_folds_a_company_on_an_alias_domain_into_the_seed():
    seeds = [
        {"id": "seedco", "name": "SeedCo", "domain": "seedco.test", "kind": "people_search",
         "aliases": ["sister.test"]},
        {"id": "bigco", "name": "BigCo", "domain": "bigco.test", "kind": "registered_broker"},
    ]  # fmt: skip
    source = {"brokers": {
        "k1": entry("Sister Co", "sister.test", "privacy@sister.test"),
        "k2": entry("Other", "x.test", "privacy@x.test"),
    }}  # fmt: skip
    entries, channels, _ = ib.build(source, seeds, PS, BIG)
    assert [e["domain"] for e in entries] == ["x.test"]
    assert channels["seedco"][0] == "privacy@sister.test"
    # without the alias the same company is imported on its own, as before
    plain = [{k: v for k, v in s.items() if k != "aliases"} for s in seeds]
    entries, _, _ = ib.build(source, plain, PS, BIG)
    assert [e["domain"] for e in entries] == ["sister.test", "x.test"]


def test_aliases_do_not_change_the_letters_fingerprint(household):
    from dbr.letters import LetterWording
    from dbr.preview import letters_fingerprint

    catalog = load_catalog()
    bare = [b.model_copy(update={"aliases": []}) for b in catalog]
    wording = LetterWording(None, None)
    assert letters_fingerprint(household, catalog, set(), wording) == letters_fingerprint(
        household, bare, set(), wording
    )
