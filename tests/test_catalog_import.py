"""The registry importer (dbr.catalog.importer), the bundled registry file it wrote, and
the merged catalog. Offline: fictional upstream files under tests/fixtures/upstream."""

from __future__ import annotations

import json
import re
from importlib import resources

import pytest

from dbr.catalog import load_catalog, merge_catalogs, parse_catalog
from dbr.catalog.importer import (
    ALL_STATES,
    OTHER_STATES,
    ImportError_,
    build_registry,
    choose_email,
    clean_email,
    https_url,
    import_catalog,
    render_yaml,
    slug,
    states_of,
)
from dbr.cli import main
from dbr.models import Broker, BrokerKind

from .conftest import FIXTURES

UPSTREAM = FIXTURES / "upstream"
COMMIT = "77505d6b267a53fdd7393f5c21238133a2e777f6"


def _docs():
    brokers = json.loads((UPSTREAM / "brokers.json").read_text())
    more = json.loads((UPSTREAM / "more_brokers.json").read_text())
    return brokers, more


def _built():
    brokers, more = _docs()
    return {b["id"]: b for b in build_registry(brokers, more).brokers}


def test_keeps_registries_and_us_extras_and_drops_the_rest():
    built = _built()
    assert set(built) == {
        "ca-1001",
        "ca-1002",
        "ca-1003",
        "ca-1005",
        "ca-1007",
        "more-cal-only",
        "more-everywhere-us",
        "more-other-states",
    }
    # Platforms, phone companies, non-US extras, work-contact brokers, left-out companies
    # (and their other registrations), and an entry with no domain are not kept.
    assert all(b["kind"] == "registered_broker" for b in built.values())


def test_same_as_entries_become_one_broker_with_a_role_address_on_its_domain():
    b = _built()["ca-1001"]
    assert b["name"] == "Alpha Data, Inc."  # the first registry's entry names it
    assert b["domain"] == "alpha-data.test"
    # A role address on the broker's own domain beats a personal-looking one.
    assert b["privacy_email"] == "optout@alpha-data.test"
    assert b["source"] == "california registry; oregon registry"


def test_entries_on_one_domain_become_one_broker_and_dead_addresses_are_not_used():
    built = _built()
    assert "tx-501" not in built
    b = built["ca-1005"]
    assert b["domain"] == "epsilon.test"
    assert b["privacy_email"] == "records@epsilon.test"  # dead@ is in "dead"


def test_urls_are_made_https_and_junk_is_dropped():
    built = _built()
    assert built["ca-1001"]["opt_out_url"] == "https://www.alpha-data.test/privacy"
    assert built["ca-1002"]["domain"] == "beta-leads.test"
    assert "opt_out_url" not in built["ca-1002"]  # "not a web page"
    assert built["ca-1003"] == {
        "id": "ca-1003",
        "name": "Gamma Form Only Inc.",
        "domain": "gamma-form.test",
        "kind": "registered_broker",
        "opt_out_url": "https://privacy.gamma-form.test/request",
        "source": "california registry",
    }


def test_found_corrections_give_the_address_read_on_the_company_pages():
    b = _built()["ca-1007"]
    assert b["privacy_email"] == "privacy@eta.test"
    assert b["opt_out_url"] == "https://www.eta.test/privacy-request"


def test_only_places_become_state_codes():
    built = _built()
    assert built["more-cal-only"]["states"] == ["CA"]
    assert "states" not in built["more-everywhere-us"]  # every state
    assert built["more-other-states"]["states"] == sorted(OTHER_STATES)
    assert "CA" not in built["more-other-states"]["states"]
    assert "NC" in built["more-other-states"]["states"] and "DC" in OTHER_STATES


@pytest.mark.parametrize(
    ("only", "expected"),
    [
        (None, []),
        ([], []),
        (["california"], ["CA"]),
        (["texas", "eu"], ["TX"]),
        (["eu"], None),
        (["canada_other", "quebec"], None),
        (["us_other"], sorted(OTHER_STATES)),
        (["us_other", "california"], sorted(OTHER_STATES | {"CA"})),
    ],
)
def test_states_of(only, expected):
    assert states_of(only) == expected


def test_every_state_named_is_every_state():
    places = [
        "california",
        "colorado",
        "connecticut",
        "delaware",
        "indiana",
        "iowa",
        "kentucky",
        "maryland",
        "minnesota",
        "montana",
        "nebraska",
        "new_hampshire",
        "new_jersey",
        "oregon",
        "rhode_island",
        "tennessee",
        "texas",
        "us_other",
        "utah",
        "virginia",
    ]
    assert states_of(places) == []
    assert len(ALL_STATES) == 51


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://www.example.test/privacy", "https://www.example.test/privacy"),
        ("www.example.test/privacy;", "https://www.example.test/privacy"),
        ("Acronymix.test", "https://acronymix.test"),
        ("http://example.test/a?b=1", "https://example.test/a?b=1"),
        ("HTTPS://Example.TEST/Path", "https://example.test/Path"),
        ("https://example.test/a extra words", "https://example.test/a"),
        ("Acronymix", None),
        ("not a web page", None),
        ("javascript:alert(1)", None),
        ("https://user:pw@example.test/", None),
        ("https://example.test:8443/", None),
        ("ftp://example.test/", None),
        ("", None),
        (None, None),
    ],
)
def test_https_url(value, expected):
    assert https_url(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Privacy@Example.test", "privacy@example.test"),
        ("mailto:optout@example.test", "optout@example.test"),
        ("privacy@example.test;", "privacy@example.test"),
        ("not-an-address", None),
        ("a@b", None),
        ("two@at@example.test", None),
        ("a..b@example.test", None),
        ("privacy@example.test\nBcc: x@y.test", None),
        ("", None),
    ],
)
def test_clean_email(value, expected):
    assert clean_email(value) == expected


def test_choose_email_prefers_a_role_address_on_the_own_domain():
    assert (
        choose_email([("ca", "jo.smith@acme.test"), ("tx", "privacy@acme.test")], "acme.test")
        == "privacy@acme.test"
    )
    # A role address elsewhere loses to one on the broker's own domain.
    assert (
        choose_email([("ca", "privacy@parent.test"), ("or", "dsar@acme.test")], "acme.test")
        == "dsar@acme.test"
    )
    # Two alike: Oregon's opt-out address (upstream's rule), then the first listed.
    assert (
        choose_email([("ca", "privacy@acme.test"), ("or", "optout@acme.test")], "acme.test")
        == "optout@acme.test"
    )
    assert choose_email([], "acme.test") is None


def test_a_shared_mail_domain_is_never_a_broker_domain():
    doc = {
        "brokers": {
            "ca-1": {"name": "Free Mail Broker", "email": "somebroker@gmail.com", "website": ""},
            "ca-2": {
                "name": "Platform Form Broker",
                "email": "",
                "website": "",
                "rights_url": "https://privacyportal.onetrust.com/webform/x",
            },
            "ca-3": {"name": "Own Site", "email": "privacy@gmail.com", "website": "own.test"},
        }
    }
    built = {b["id"]: b for b in build_registry(doc).brokers}
    assert set(built) == {"ca-3"}
    assert built["ca-3"]["domain"] == "own.test"


def test_slugs_are_catalog_ids():
    assert slug("or-data-00266") == "or-data-00266"
    assert slug("more-Thryv Data (formerly)") == "more-thryv-data-formerly"
    assert len(slug("more-" + "x" * 100)) <= 63


def test_names_are_printable():
    doc = {"brokers": {"ca-9": {"name": "Bad\x1b[2JName\u202e Inc", "email": "p@x.test"}}}
    (b,) = build_registry(doc).brokers
    assert b["name"] == "Bad [2JName Inc"


def test_the_upstream_file_must_have_its_shape():
    with pytest.raises(ImportError_):
        build_registry({"brokers": []})
    with pytest.raises(ImportError_):
        build_registry([])  # type: ignore[arg-type]


def test_render_yaml_has_the_credit_and_loads_as_a_catalog():
    brokers, more = _docs()
    result = build_registry(brokers, more)
    text = render_yaml(result, COMMIT)
    assert "https://github.com/gary23w/f-ck_data_brokers" in text
    assert f"commit {COMMIT}" in text
    assert "MIT. Copyright (c) 2026 The fuck_data_brokers contributors" in text
    assert "California Privacy Protection Agency data broker registry" in text
    assert "THIRD_PARTY_NOTICES.md" in text
    loaded = parse_catalog(text)
    assert [b.id for b in loaded] == sorted(b.id for b in loaded)
    assert render_yaml(build_registry(brokers, more), COMMIT) == text  # deterministic


def test_the_cli_writes_the_registry_file(tmp_path, capsys):
    out = tmp_path / "registry.yaml"
    args = ["catalog", "import", "--brokers", str(UPSTREAM / "brokers.json")]
    args += ["--more", str(UPSTREAM / "more_brokers.json"), "--out", str(out)]
    assert main([*args, "--upstream-commit", COMMIT]) == 0
    printed = capsys.readouterr().out
    assert "catalog import: 8 brokers" in printed and "outside_us 1" in printed
    assert len(parse_catalog(out.read_text())) == 8


def test_the_cli_refuses_a_bad_commit_and_a_missing_file(tmp_path, capsys):
    out = tmp_path / "registry.yaml"
    args = ["catalog", "import", "--brokers", str(UPSTREAM / "brokers.json"), "--out", str(out)]
    assert main([*args, "--upstream-commit", "main; rm -rf"]) == 2
    assert "commit" in capsys.readouterr().err and not out.exists()
    missing = ["catalog", "import", "--brokers", str(tmp_path / "none.json"), "--out", str(out)]
    assert main([*missing, "--upstream-commit", COMMIT]) == 2
    with pytest.raises(ImportError_):
        import_catalog(UPSTREAM / "brokers.json", None, out, "xyz")


# --- the bundled registry file ------------------------------------------------------------


def _bundled_registry_text() -> str:
    return resources.files("dbr.catalog").joinpath("registry.yaml").read_text("utf-8")


def test_the_bundled_registry_names_its_source_and_holds_only_checked_values():
    text = _bundled_registry_text()
    assert f"commit {COMMIT}" in text
    assert "The fuck_data_brokers contributors" in text
    brokers = parse_catalog(text)
    assert len(brokers) > 500
    domains = [b.domain for b in brokers]
    assert len(domains) == len(set(domains))  # one broker per domain
    for b in brokers:
        assert b.kind is BrokerKind.REGISTERED_BROKER
        assert not b.id.startswith(("app-", "tel-")), b.id
        assert b.id.startswith(("ca-", "or-", "tx-", "more-")), b.id
        assert b.privacy_email or b.opt_out_url, b.id
        if b.privacy_email:
            assert clean_email(b.privacy_email) == b.privacy_email, b.id
        if b.opt_out_url:
            assert https_url(b.opt_out_url) == b.opt_out_url, b.id
        assert re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", b.domain), b.id
        assert set(b.states) <= ALL_STATES and len(b.states) < len(ALL_STATES)


def test_the_search_flows_stay_empty():
    text = resources.files("dbr.catalog").joinpath("search_flows.yaml").read_text("utf-8")
    assert re.search(r"^flows: \[\]$", text, re.MULTILINE)


# --- the merged catalog -------------------------------------------------------------------


def test_seeds_win_and_take_the_registry_contact_on_their_domain():
    seeds = [
        Broker(id="spokeo", name="Spokeo", domain="spokeo.test", kind="people_search"),
        Broker(
            id="own",
            name="Own",
            domain="own.test",
            kind="people_search",
            privacy_email="mine@own.test",
        ),
    ]
    registry = [
        Broker(
            id="ca-1",
            name="Spokeo, Inc.",
            domain="spokeo.test",
            kind="registered_broker",
            privacy_email="privacy@spokeo.test",
            opt_out_url="https://www.spokeo.test/privacy",
        ),
        Broker(
            id="ca-2",
            name="Own Inc",
            domain="own.test",
            kind="registered_broker",
            privacy_email="privacy@own.test",
        ),
        Broker(id="ca-3", name="Other", domain="other.test", kind="registered_broker"),
    ]
    merged = {b.id: b for b in merge_catalogs(seeds, registry)}
    assert set(merged) == {"spokeo", "own", "ca-3"}
    assert merged["spokeo"].kind is BrokerKind.PEOPLE_SEARCH
    assert merged["spokeo"].privacy_email == "privacy@spokeo.test"
    assert merged["spokeo"].opt_out_url == "https://www.spokeo.test/privacy"
    assert merged["own"].privacy_email == "mine@own.test"  # its own address is kept


def test_the_bundled_catalog_gives_seeds_their_registry_addresses():
    brokers = {b.id: b for b in load_catalog()}
    assert brokers["spokeo"].kind is BrokerKind.PEOPLE_SEARCH
    assert brokers["spokeo"].privacy_email and brokers["spokeo"].privacy_email.endswith(
        "@spokeo.com"
    )
    assert brokers["acxiom"].kind is BrokerKind.REGISTERED_BROKER
    assert brokers["acxiom"].privacy_email.endswith("@acxiom.com")
    domains = [b.domain for b in brokers.values()]
    assert len(domains) == len(set(domains))
    assert load_catalog() == load_catalog()  # cached, but each call gets its own list
    assert load_catalog() is not load_catalog()


def test_a_custom_catalog_file_loads_alone():
    brokers = load_catalog(FIXTURES / "catalog.yaml")
    assert [b.id for b in brokers] == ["spokeo", "whitepages", "radaris"]


def test_a_privacy_address_shared_by_two_brokers_gets_one_letter():
    from dbr.catalog import load_catalog

    brokers = load_catalog()
    emails = [b.privacy_email.lower() for b in brokers if b.privacy_email]
    assert len(emails) == len(set(emails))
