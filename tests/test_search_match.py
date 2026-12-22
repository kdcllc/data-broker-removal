from __future__ import annotations

import pytest

from dbr.models import Address, Broker, MatchLabel, PersonProfile
from dbr.search import SearchHit
from dbr.search.match import broker_for_host, match_hit, queries_for

YEAR = 2026


def broker(id_: str, domain: str, kind: str = "people_search", aliases=()) -> Broker:
    return Broker(id=id_, name=id_, domain=domain, kind=kind, aliases=list(aliases))


BROKERS = [
    broker("whitepages", "whitepages.com", aliases=["pages.whitepages.test"]),
    broker("radaris", "radaris.com", aliases=["radaris.test"]),
    broker("lexisnexis", "lexisnexis.com", kind="registered_broker"),
    broker("lexisrisk", "risk.lexisnexis.com", kind="registered_broker"),
]

PERSON = PersonProfile(
    id="avery",
    full_name='Avery "Ave" Quillfeather',
    other_names=["Avery Q Stonebrook"],
    birth_year=1980,
    addresses=[
        Address(city="Springfield", state="IL", street="12 Elm Street", postal_code="62701"),
        Address(city="Shelbyville", state="IN", street="98 Oak Lane"),
    ],
    phones=["555-0101"],
    emails=["avery@example.test"],
    relatives=["Jordan Quillfeather"],
)


def hit(url="https://www.whitepages.com/p/1", title="", content="", raw=None) -> SearchHit:
    return SearchHit(url=url, title=title, content=content, raw_content=raw)


def test_queries_carry_only_name_city_state():
    queries = queries_for(PERSON, BROKERS)
    assert [q.text for q in queries] == [
        '"Avery Ave Quillfeather" Springfield IL',
        '"Avery Ave Quillfeather" IL',
        '"Avery Ave Quillfeather" Springfield IL',
    ]
    assert queries[0].include_domains == () and queries[1].include_domains == ()
    assert queries[2].include_domains == (
        "whitepages.com",
        "radaris.com",
        "pages.whitepages.test",
        "radaris.test",
    )
    for q in queries:
        for secret in ("555", "example.test", "Elm", "62701", "1980", "Stonebrook", "Jordan"):
            assert secret not in q.text


def test_queries_domain_cut_keeps_primaries():
    many = [broker(f"b{i}", f"b{i}.test", aliases=[f"alias{i}.test"]) for i in range(15)]
    domains = queries_for(PERSON, many)[2].include_domains
    assert len(domains) == 20
    assert domains[:15] == tuple(f"b{i}.test" for i in range(15))
    assert domains[15:] == tuple(f"alias{i}.test" for i in range(5))


def test_no_address_no_queries():
    assert queries_for(PERSON.model_copy(update={"addresses": []}), BROKERS) == []


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("whitepages.com", "whitepages"),
        ("WWW.WhitePages.com", "whitepages"),
        ("property.whitepages.com", "whitepages"),
        ("radaris.test", "radaris"),
        ("x.radaris.test", "radaris"),
        ("evilwhitepages.com", None),
        ("whitepages.com.evil.test", None),
        ("elsewhere.test", None),
        ("risk.lexisnexis.com", "lexisrisk"),
        ("a.risk.lexisnexis.com", "lexisrisk"),
        ("lexisnexis.com", "lexisnexis"),
        ("", None),
    ],
)
def test_host_mapping(host, expected):
    assert broker_for_host(host, BROKERS) == expected


def label(h: SearchHit) -> tuple[MatchLabel, str] | None:
    got = match_hit(h, PERSON, BROKERS, YEAR)
    return None if got is None else (got.label, got.reason)


def test_confirmed():
    h = hit(
        title="Avery Quillfeather, age 46",
        content="Lives at 12 Elm Street, Springfield, IL. Related to Jordan Quillfeather.",
    )
    assert label(h) == (MatchLabel.CONFIRMED, "name,street,city,age,relative")


def test_likely_name_plus_city():
    h = hit(title="Avery Q Quillfeather", content="Springfield, IL")
    assert label(h) == (MatchLabel.LIKELY, "name,city")


def test_likely_address_page_without_name():
    h = hit(url="https://www.whitepages.com/address/12-Elm-Street/Springfield-IL/AVx")
    assert label(h) == (MatchLabel.LIKELY, "street,city")


def test_name_in_url_tokens_and_other_name():
    assert label(hit(url="https://radaris.com/p/Avery-Quillfeather/")) == (
        MatchLabel.POSSIBLE,
        "name",
    )
    assert label(hit(content="Avery Stonebrook of nowhere")) == (MatchLabel.POSSIBLE, "name")


def test_not_me_on_age_conflict():
    h = hit(title="Avery Quillfeather, age 71", content="12 Elm Street, Springfield, IL")
    got = match_hit(h, PERSON, BROKERS, YEAR)
    assert got is not None and got.label is MatchLabel.NOT_ME
    assert got.broker_id == "whitepages"


def test_age_within_one_counts_two_away_is_neither():
    assert label(hit(content="Avery Quillfeather aged 45")) == (MatchLabel.LIKELY, "name,age")
    got = match_hit(hit(content="Avery Quillfeather 48 years old"), PERSON, BROKERS, YEAR)
    assert got is not None and got.label is MatchLabel.POSSIBLE
    got = match_hit(hit(content="Avery Quillfeather age 49"), PERSON, BROKERS, YEAR)
    assert got is not None and got.label is MatchLabel.NOT_ME


def test_none_cases():
    assert (
        label(hit(url="https://other.test/p", title="Avery Quillfeather Springfield, IL")) is None
    )
    assert label(hit(url="ftp://whitepages.com/x", title="Avery Quillfeather")) is None
    assert (
        label(hit(url="https://whitepages.com/" + "a" * 2100, title="Avery Quillfeather")) is None
    )
    assert label(hit(url="https://", title="Avery Quillfeather")) is None
    assert label(hit(title="nothing relevant")) is None


def test_directory_page_with_apart_names_is_not_a_name():
    h = hit(
        url="https://www.whitepages.com/white-pages/springfield-il",
        raw="Residents: Avery Jones, Sam Smith, Pat Quillfeather, Lee Brown. Springfield, IL",
    )
    assert label(h) is None


def test_street_needs_number_and_word_in_sequence():
    assert label(hit(content="Elm Street 12 Springfield, IL")) is None
    assert label(hit(content="Avery Quillfeather 12 Oak Street")) == (MatchLabel.POSSIBLE, "name")


def test_age_read_only_right_after_the_name():
    relative = "Avery Quillfeather, age 46; son Jordan Quillfeather, age 71"
    assert relative.index("age 71") - len("Avery Quillfeather") == 35
    got = match_hit(hit(content=relative), PERSON, BROKERS, YEAR)
    assert got is not None and got.label is not MatchLabel.NOT_ME
    assert "age" in got.reason.split(",")

    notice = "Avery Quillfeather age 46 | You must be 18 years old to use this site"
    got = match_hit(hit(content=notice), PERSON, BROKERS, YEAR)
    assert got is not None and got.label is not MatchLabel.NOT_ME
    assert "age" in got.reason.split(",")

    far = "Avery Quillfeather lives here. " + "x" * 60 + " age 71"
    got = match_hit(hit(content=far), PERSON, BROKERS, YEAR)
    assert got is not None and got.label is not MatchLabel.NOT_ME
    assert "age" not in got.reason.split(",")

    got = match_hit(
        hit(content="Avery Quillfeather, 12 Elm Street, Springfield, IL"), PERSON, BROKERS, YEAR
    )
    assert got is not None and got.label is not MatchLabel.NOT_ME

    edge = "Avery Quillfeather " + "x" * 38 + " age 71"
    assert match_hit(hit(content=edge), PERSON, BROKERS, YEAR).label is MatchLabel.NOT_ME
    past = "Avery Quillfeather " + "x" * 39 + " age 71"
    assert match_hit(hit(content=past), PERSON, BROKERS, YEAR).label is MatchLabel.POSSIBLE
    got = match_hit(hit(content="Springfield, IL, age 71, 12 Elm Street"), PERSON, BROKERS, YEAR)
    assert got is not None and got.label is not MatchLabel.NOT_ME


@pytest.mark.parametrize(
    "url", ["https://evil.test\\@whitepages.com/x", "https://user@whitepages.com/x"]
)
def test_netloc_with_backslash_or_at_is_refused(url):
    assert label(hit(url=url, title="Avery Quillfeather")) is None


def test_uppercase_scheme_url_is_refused():
    assert label(hit(url="HTTPS://www.whitepages.com/p/1", title="Avery Quillfeather")) is None
