"""Capture and verify, offline: fake fetchers, fictional people, files under tmp_path."""

import json
import re
import stat
from datetime import UTC, datetime, timedelta, timezone

import pytest
from bs4 import BeautifulSoup

from dbr.models import Address, Broker, BrokerKind, Consent, PersonProfile
from dbr.search import FetchedPage, SearchFlow, Selectors
from dbr.search.capture import (
    CaptureStatus,
    capture,
    capture_dir,
    latest_capture,
    sensitive_tokens,
    skeleton,
    verify,
)

from .conftest import FIXTURES

CAPTURES = FIXTURES / "capture"
RESULTS = (CAPTURES / "results.html").read_text()
BLOCKED = (CAPTURES / "blocked.html").read_text()
URL = "https://records.example.test/search?first=John&last=Smith"
NOW = datetime(2026, 5, 4, 9, 30, 15, tzinfo=UTC)
SELECTORS = Selectors(
    card="div.result-card",
    name="h2.name",
    age="span.age",
    location="li.location",
    phone="li.phone",
    relative="li.relative",
    link="a.profile",
)
FLOW = SearchFlow(
    broker_id="records-example",
    url_template="https://records.example.test/search?first={first}&last={last}",
    selectors=SELECTORS,
)
BROKER = Broker(
    id="records-example",
    name="Records",
    domain="records.example.test",
    kind=BrokerKind.PEOPLE_SEARCH,
)
PERSON = PersonProfile(
    id="parent-1",
    full_name="John Smith",
    other_names=["Johnny Smith"],
    addresses=[Address(city="Raleigh", state="NC", street="100 Oak Rd", postal_code="27601")],
    phones=["(555) 010-0142"],
    emails=["john.smith@mail.example.test"],
    relatives=["Mary Smith", "Li Wen"],
    consent=Consent.SELF,
)


class FakeFetcher:
    def __init__(self, status=200, html=RESULTS, url=URL, fail=False):
        self.status, self.html, self.url, self.fail = status, html, url, fail
        self.calls: list[tuple[str, str | None]] = []

    async def fetch(self, url: str, domain: str | None = None) -> FetchedPage:
        self.calls.append((url, domain))
        if self.fail:
            raise RuntimeError("reset while loading John Smith at 100 Oak Rd")
        return FetchedPage(url=self.url, status=self.status, html=self.html)


async def run(fetcher, tmp_path, flow=FLOW, person=PERSON, now=NOW):
    return await capture(fetcher, flow, BROKER, person, "home", tmp_path, now)


def class_of(html: str, tag: str) -> str:
    return " ".join(BeautifulSoup(html, "html.parser").find(tag).get("class", []))


# ------------------------------------------------------------------ skeleton


def test_skeleton_of_the_fixture_removes_everything_personal():
    out = skeleton(RESULTS, sensitive_tokens(PERSON))
    low = out.lower()
    for leaked in (
        "john", "smith", "smyth", "jane", "mary", "wen", "oak", "raleigh", "durham", "cary",
        "0142", "0177", "98765", "12345", "profile/", '="/', "?src", 'title="t',
        "var user", "color: red", "needs scripts", "internal note", "<!--",
    ):  # fmt: skip
        assert leaked not in low, leaked
    assert "data-testid" in out and 'itemprop="x"' not in out  # kept names, kept values


def test_skeleton_keeps_the_card_count_for_the_flow_selectors():
    raw = len(BeautifulSoup(RESULTS, "html.parser").select(SELECTORS.card))
    out = skeleton(RESULTS, sensitive_tokens(PERSON))
    assert raw == 3
    assert len(BeautifulSoup(out, "html.parser").select(SELECTORS.card)) == raw
    assert len(BeautifulSoup(out, "html.parser").select("h2.name")) == 2


def test_skeleton_removes_script_style_and_comments_but_may_keep_the_element():
    html = (
        "<p><!-- John --><script>alert(1)</script><style>a{}</style>"
        '<template><b>x</b></template><noscript><b class="n">x</b></noscript>hi</p>'
    )
    out = skeleton(html, [])
    assert out == (
        "<p><script></script><style></style><template></template><noscript></noscript>T</p>"
    )


def test_skeleton_masks_tokens_that_hold_personal_data():
    tokens = sensitive_tokens(PERSON)
    cases = {
        "john": "x", "smith": "x", "mary": "x", "li": "x", "raleigh": "x", "oak": "x",
        "27601": "x", "12345": "x", "johnsmith-profile": "x", "johnSmithProfile": "x",
        "mail": "x", "p12345": "x", "5550100142": "x", "oakView": "x",
    }  # fmt: skip
    for token, expected in cases.items():
        assert class_of(skeleton(f'<i class="{token}"></i>', tokens), "i") == expected, token
    mailer = PERSON.model_copy(update={"emails": ["jqpub@mail.example.test"]})
    assert class_of(skeleton('<i class="jqpub"></i>', sensitive_tokens(mailer)), "i") == "x"


def test_skeleton_keeps_structural_tokens_even_with_short_street_types_and_relatives():
    tokens = sensitive_tokens(PERSON)  # street ends in "Rd"; a relative is "Li"
    assert {"rd", "dr"}.isdisjoint(tokens) and "li" in tokens
    for ok in ("result-card", "address", "list", "link", "card", "person-row"):
        assert class_of(skeleton(f'<i class="{ok}"></i>', tokens), "i") == ok, ok
    out = skeleton('<i data-testid="person-row" itemtype="https://schema.test/Person">', tokens)
    assert 'data-testid="person-row"' in out
    assert 'itemtype="https://schema.test/Person"' in out
    assert class_of(skeleton('<i class="a-dr b-rd">', {"dr", "rd"}), "i") == "x x"  # control


def test_skeleton_masks_a_word_not_the_whole_value():
    out = skeleton('<i class="result-card john">', {"john"})
    assert class_of(out, "i") == "result-card x"


def test_skeleton_masks_other_attribute_values_and_any_four_digit_run():
    out = skeleton('<a href="/p/1" title="t" data-id="7" class="n2024"></a>', [])
    assert 'href="x"' in out and 'title="x"' in out and 'data-id="x"' in out
    assert 'class="x"' in out


def test_sensitive_tokens_cover_every_field_and_drop_stop_words():
    tokens = sensitive_tokens(PERSON)
    assert {"john", "smith", "johnny", "mary", "wen", "li", "oak", "raleigh", "27601"} <= tokens
    assert {"mail", "example", "5550100142"} <= tokens
    assert tokens.isdisjoint({"rd", "100", "test", "com"} - {"100"}) and "100" in tokens


# ------------------------------------------------------------------ capture


def modes(path):
    return stat.S_IMODE(path.stat().st_mode)


async def test_saved_capture_writes_three_private_files_and_id_only_metadata(tmp_path):
    fetcher = FakeFetcher()
    res = await run(fetcher, tmp_path)
    assert res.status is CaptureStatus.SAVED and res.http_status == 200
    assert (res.household_id, res.broker_id, res.person_id) == (
        "home",
        "records-example",
        "parent-1",
    )
    folder = capture_dir(tmp_path, "home", "records-example")
    assert folder == tmp_path / "captures" / "home" / "records-example"
    files = sorted(p.name for p in folder.iterdir())
    assert files == [
        "20260504T093015Z.html",
        "20260504T093015Z.json",
        "20260504T093015Z.skeleton.html",
    ]
    assert res.page_path == folder / files[0] and res.skeleton_path == folder / files[2]
    for p in folder.iterdir():
        assert modes(p) == 0o600
    for d in (folder, folder.parent, folder.parent.parent):
        assert modes(d) == 0o700
    assert res.page_path.read_text() == RESULTS
    assert "Smith" not in res.skeleton_path.read_text()
    meta_text = (folder / files[1]).read_text()
    assert json.loads(meta_text) == {
        "household_id": "home",
        "broker_id": "records-example",
        "person_id": "parent-1",
        "captured_at": "2026-05-04T09:30:15+00:00",
        "http_status": 200,
        "final_host": "records.example.test",
    }
    for leaked in ("John", "Smith", "search", "first=", "/"):
        assert leaked not in meta_text.replace("2026-05-04T09:30:15+00:00", "").replace(
            "records.example.test", ""
        ), leaked
    assert fetcher.calls == [(URL, "records.example.test")]


async def test_capture_names_files_in_utc_whatever_the_zone_of_now(tmp_path):
    local = datetime(2026, 5, 4, 5, 30, 15, tzinfo=timezone(timedelta(hours=-4)))
    res = await run(FakeFetcher(), tmp_path, now=local)
    assert res.page_path.name == "20260504T093015Z.html"


async def test_capture_dirs_become_private_even_under_a_loose_umask(tmp_path):
    import os

    old = os.umask(0)
    try:
        res = await run(FakeFetcher(), tmp_path)
    finally:
        os.umask(old)
    assert modes(res.page_path) == 0o600 and modes(res.page_path.parent) == 0o700


@pytest.mark.parametrize(
    ("fetcher", "status", "http"),
    [
        (FakeFetcher(status=403), CaptureStatus.BLOCKED, 403),
        (FakeFetcher(status=429), CaptureStatus.BLOCKED, 429),
        (FakeFetcher(html=BLOCKED), CaptureStatus.BLOCKED, 200),
        (FakeFetcher(status=500), CaptureStatus.ERROR, 500),
        (FakeFetcher(status=404), CaptureStatus.ERROR, 404),
        (FakeFetcher(fail=True), CaptureStatus.ERROR, None),
        (FakeFetcher(url="https://elsewhere.example.test/x"), CaptureStatus.OFF_DOMAIN, 200),
        (FakeFetcher(url="http://records.example.test/x"), CaptureStatus.OFF_DOMAIN, 200),
    ],
)
async def test_failed_pages_save_nothing_and_fetch_once(tmp_path, fetcher, status, http):
    res = await run(fetcher, tmp_path)
    assert res.status is status and res.http_status == http
    assert res.page_path is None and res.skeleton_path is None
    assert list(tmp_path.rglob("*")) == []
    assert len(fetcher.calls) == 1
    assert "Smith" not in repr(res)


async def test_a_flow_off_the_broker_domain_is_off_domain_without_a_fetch(tmp_path):
    flow = SearchFlow(
        broker_id="records-example",
        url_template="https://elsewhere.example.test/s?q={full}",
        selectors=SELECTORS,
    )
    fetcher = FakeFetcher()
    res = await run(fetcher, tmp_path, flow=flow)
    assert res.status is CaptureStatus.OFF_DOMAIN
    assert fetcher.calls == [] and list(tmp_path.rglob("*")) == []


async def test_a_flow_that_cannot_build_a_url_is_an_error_without_a_fetch(tmp_path):
    class Broken(SearchFlow):
        def build_url(self, person):
            raise ValueError("John Smith")

    flow = Broken(broker_id="records-example", url_template=FLOW.url_template)
    fetcher = FakeFetcher()
    res = await run(fetcher, tmp_path, flow=flow)
    assert res.status is CaptureStatus.ERROR and fetcher.calls == []
    assert "John" not in repr(res)


async def test_naive_now_is_refused(tmp_path):
    with pytest.raises(ValueError):
        await run(FakeFetcher(), tmp_path, now=datetime(2026, 5, 4))


# ------------------------------------------------------------------ latest


def test_latest_capture_is_the_newest_raw_page_by_name(tmp_path):
    folder = capture_dir(tmp_path, "home", "records-example")
    assert latest_capture(tmp_path, "home", "records-example") is None
    folder.mkdir(parents=True)
    assert latest_capture(tmp_path, "home", "records-example") is None
    # created out of order; a newer skeleton and metadata must not win
    for name in (
        "20260301T000000Z.html",
        "20260504T093015Z.html",
        "20260102T000000Z.html",
        "20260504T093015Z.skeleton.html",
        "20260601T000000Z.skeleton.html",
        "20260601T000000Z.json",
    ):
        (folder / name).write_text("x")
    assert latest_capture(tmp_path, "home", "records-example") == folder / "20260504T093015Z.html"


def test_latest_capture_with_only_a_skeleton_is_none(tmp_path):
    folder = capture_dir(tmp_path, "home", "records-example")
    folder.mkdir(parents=True)
    (folder / "20260504T093015Z.skeleton.html").write_text("x")
    assert latest_capture(tmp_path, "home", "records-example") is None


# ------------------------------------------------------------------ verify


def test_verify_counts_cards_fields_and_masks_rows():
    report = verify(RESULTS, FLOW, PERSON)
    assert report.has_selectors and not report.blocked
    assert report.cards == 3  # one card has no name element
    assert report.fields == {
        "name": 2, "age": 2, "location": 2, "phone": 2, "relative": 1, "link": 2,
    }  # fmt: skip
    assert report.cards > report.fields["name"]
    first, second = report.rows
    assert first.name == "J*** S****" and first.age == "4x"
    assert first.location == "R****** NC"
    assert first.phones == ["***-***-**42"]
    assert first.relatives == ["M*** S****", "L* W**"]
    assert first.link == "https://records.example.test/…"
    assert first.matches is True
    assert second.name == "J*** S****" and second.age == "3x" and second.matches is False
    assert second.location == "D***** NC" and second.phones == ["***-***-**77"]


def test_verify_output_holds_no_unmasked_text():
    text = repr(verify(RESULTS, FLOW, PERSON))
    for leaked in ("John", "Smith", "Smyth", "Raleigh", "0142", "profile/", "98765", "44"):
        assert leaked not in text, leaked


def test_verify_matches_only_the_persons_own_names_normalized():
    html = (
        '<div class="result-card"><h2 class="name">  JOHNNY   smith </h2></div>'
        '<div class="result-card"><h2 class="name">John Smithson</h2></div>'
    )
    rows = verify(html, FLOW, PERSON).rows
    assert [r.matches for r in rows] == [True, False]


def test_verify_without_selectors_reports_none():
    flow = SearchFlow(broker_id="records-example", url_template=FLOW.url_template)
    report = verify(RESULTS, flow, PERSON)
    assert report == type(report)(False, 0, {}, [], False)


def test_verify_flags_a_block_page_and_caps_cards():
    assert verify(BLOCKED, FLOW, PERSON).blocked is True
    cards = '<div class="result-card"><h2 class="name">A B</h2></div>' * 40
    assert verify(cards, FLOW, PERSON).cards == 25


def test_verify_masks_links_and_missing_values():
    html = (
        '<div class="result-card"><h2 class="name">A B</h2>'
        '<a class="profile" href="https://other.example.test/p/9">x</a></div>'
        '<div class="result-card"><h2 class="name">C D</h2></div>'
    )
    a, b = verify(html, FLOW, PERSON).rows
    assert a.link == "https://other.example.test/…" and b.link == "-"
    assert b.age == "-" and b.location == "-" and b.phones == [] and b.relatives == []


def test_fixture_urls_stay_on_reserved_hosts():
    for text in (RESULTS, BLOCKED):
        for host in re.findall(r"https?://([\w.-]+)", text):
            assert host.endswith(".test")


# ------------------------------------------------------------------ amendment (AC 2a)

JOSE = PERSON.model_copy(update={"full_name": "José Nguyễn", "other_names": []})


def test_element_and_attribute_names_holding_a_name_are_masked():
    tokens = sensitive_tokens(PERSON)
    out = skeleton("<div data-john-smith></div><john-smith>hi</john-smith>", tokens)
    assert out == '<div data-x="x"></div><x-x>T</x-x>'
    assert skeleton('<div data-testid="a" class="b"></div>', tokens) == (
        '<div class="b" data-testid="a"></div>'
    )


def test_a_four_letter_name_inside_an_element_name_is_masked_by_substring():
    assert skeleton("<johnsmith></johnsmith>", sensitive_tokens(PERSON)) == "<x-x></x-x>"
    assert 'data-x="x"' in skeleton('<i data-johnsmith-id="7"></i>', sensitive_tokens(PERSON))


def test_unicode_names_are_matched_and_card_survives():
    tokens = sensitive_tokens(JOSE)
    assert {"jose", "nguyen"} <= tokens
    for cls, expected in (
        ("jose-card", "x"),
        ("josé-card", "x"),
        ("jose card", "x card"),
        ("José", "x"),
        ("JOSÉ", "x"),
        ("nguyễnfan", "x"),
        ("card", "card"),
    ):
        assert class_of(skeleton(f'<i class="{cls}"></i>', tokens), "i") == expected, cls
    zoe = PERSON.model_copy(update={"full_name": "Zoë Ng", "other_names": []})
    assert class_of(skeleton('<i class="zoë-card"></i>', sensitive_tokens(zoe)), "i") == "x"


@pytest.mark.parametrize("bad", ["Home", "../x", "a/b", "", "a b", "x" * 80])
async def test_a_non_slug_household_id_raises_before_any_fetch(tmp_path, bad):
    fetcher = FakeFetcher()
    with pytest.raises(ValueError):
        await capture(fetcher, FLOW, BROKER, PERSON, bad, tmp_path, NOW)
    with pytest.raises(ValueError):
        capture_dir(tmp_path, bad, "records-example")
    with pytest.raises(ValueError):
        capture_dir(tmp_path, "home", bad)
    assert fetcher.calls == [] and list(tmp_path.rglob("*")) == []


async def test_any_exception_from_build_url_is_an_error_not_a_crash(tmp_path):
    class Broken(SearchFlow):
        def build_url(self, person):
            raise RuntimeError("John Smith")

    flow = Broken(broker_id="records-example", url_template=FLOW.url_template)
    fetcher = FakeFetcher()
    res = await run(fetcher, tmp_path, flow=flow)
    assert res.status is CaptureStatus.ERROR and fetcher.calls == []


def test_non_latin_names_and_sharp_s_are_matched():
    ivan = PERSON.model_copy(update={"full_name": "Иван Петров", "other_names": []})
    assert class_of(skeleton('<i class="иван-card"></i>', sensitive_tokens(ivan)), "i") == "x"
    assert class_of(skeleton('<i class="card"></i>', sensitive_tokens(ivan)), "i") == "card"
    strauss = PERSON.model_copy(update={"full_name": "Maria Strauss", "other_names": []})
    assert class_of(skeleton('<i class="Strauß"></i>', sensitive_tokens(strauss)), "i") == "x"
