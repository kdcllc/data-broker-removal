"""Block reasons on visible text, not markup: one helper for the searcher and capture."""

import pytest

from dbr.catalog import load_catalog
from dbr.models import SearchStatus
from dbr.search import BrowserSearcher, SavedPageFetcher, SearchFlow, Selectors, load_flows
from dbr.search.capture import CaptureStatus, capture, verify
from dbr.search.extract import BLOCK_STATUSES, block_reason, markup_marker

from .conftest import FIXTURES
from .test_capture import BROKER as CBROKER
from .test_capture import FLOW as CFLOW
from .test_capture import NOW, PERSON, FakeFetcher

MARKERS = ["captcha", "verify you are human", "cf-challenge"]
SCRIPT = '<script src="https://x.test/recaptcha/api.js"></script><div data-x="captcha"></div>'
CARD = (
    '<div class="result-card"><h2 class="name">Avery Example</h2><span class="age">46</span></div>'
)


@pytest.fixture
def search_brokers():
    return {b.id: b for b in load_catalog(FIXTURES / "search_catalog.yaml")}


@pytest.fixture
def flows(search_brokers):
    return load_flows(FIXTURES / "search_flows.yaml", list(search_brokers.values()))


def page(body: str, head: str = "") -> str:
    return f"<html><head><title>T</title>{head}</head><body>{body}</body></html>"


def test_statuses():
    assert {403, 429} == BLOCK_STATUSES
    assert block_reason(403, "", MARKERS, None) == "http 403"
    assert block_reason(429, "", MARKERS, 3) == "http 429"


def test_markup_only_marker_with_cards_is_not_blocked():
    html = page(CARD + SCRIPT)
    assert block_reason(200, html, MARKERS, 3) is None
    assert block_reason(200, html, MARKERS, None) is None
    assert block_reason(200, html, MARKERS, 0) == 'marker "captcha" (markup)'


def test_visible_and_title_markers():
    assert block_reason(200, page("<p>Verify you are human</p>"), MARKERS, 5) == (
        'marker "verify you are human"'
    )
    html = "<html><head><title>Captcha check</title></head><body>hi</body></html>"
    assert block_reason(200, html, MARKERS, 5) == 'marker "captcha"'


def test_visible_marker_beyond_the_model_text_cap():
    html = page("<p>" + "word " * 5000 + "captcha</p>")
    assert block_reason(200, html, MARKERS, 5) == 'marker "captcha"'


def test_cf_challenge_in_markup_needs_zero_cards():
    html = page("<p>hi</p>", head='<div class="cf-challenge"></div>')
    assert block_reason(200, html, MARKERS, 0) == 'marker "cf-challenge" (markup)'
    assert block_reason(200, html, MARKERS, 1) is None
    assert markup_marker(html, MARKERS) == "cf-challenge"
    assert markup_marker("<p>ok</p>", MARKERS) is None


# --- searcher -----------------------------------------------------------------------


async def search(search_brokers, flows, household, tmp_path, html):
    (tmp_path / "peoplefinder.example.test.html").write_text(html)
    fetcher = SavedPageFetcher(tmp_path)
    report = await BrowserSearcher(fetcher, flows).search(
        household.id, search_brokers["peoplefinder-example"], household.member("parent-1")
    )
    return report.outcome.status


async def test_searcher_results_page_with_recaptcha_script_is_found(
    search_brokers,
    flows,
    household,
    tmp_path,
):
    got = await search(search_brokers, flows, household, tmp_path, page(CARD + SCRIPT))
    assert got is SearchStatus.FOUND


@pytest.mark.parametrize(
    "html",
    [
        page("<p>Please verify you are human</p>"),
        page("<p>hi</p>", head='<div class="cf-challenge"></div>'),
    ],
)
async def test_searcher_blocks_challenge_pages(
    search_brokers,
    flows,
    household,
    tmp_path,
    html,
):
    got = await search(search_brokers, flows, household, tmp_path, html)
    assert got is SearchStatus.BLOCKED


# --- capture / verify ---------------------------------------------------------------


async def cap(fetcher, tmp_path, **kw):
    return await capture(fetcher, kw.get("flow", CFLOW), CBROKER, PERSON, "home", tmp_path, NOW)


class Boom(SearchFlow):
    def build_url(self, person):
        raise ValueError("John Smith at 100 Oak Rd")


@pytest.mark.parametrize(
    ("fetcher", "flow", "status", "reason"),
    [
        (FakeFetcher(status=403), CFLOW, CaptureStatus.BLOCKED, "http 403"),
        (FakeFetcher(status=429), CFLOW, CaptureStatus.BLOCKED, "http 429"),
        (
            FakeFetcher(html=page("<p>Verify you are human</p>")),
            CFLOW,
            CaptureStatus.BLOCKED,
            'marker "verify you are human"',
        ),
        (FakeFetcher(status=404), CFLOW, CaptureStatus.ERROR, "http 404"),
        (FakeFetcher(fail=True), CFLOW, CaptureStatus.ERROR, "fetch failed (RuntimeError)"),
        (
            FakeFetcher(),
            Boom(broker_id="records-example", url_template=CFLOW.url_template),
            CaptureStatus.ERROR,
            "url template failed (ValueError)",
        ),
        (
            FakeFetcher(url="https://elsewhere.example.test/x"),
            CFLOW,
            CaptureStatus.OFF_DOMAIN,
            "redirected off domain",
        ),
        (
            FakeFetcher(),
            SearchFlow(
                broker_id="records-example",
                url_template="https://elsewhere.example.test/s?q={full}",
                selectors=CFLOW.selectors,
            ),
            CaptureStatus.OFF_DOMAIN,
            "url off domain",
        ),
    ],
)
async def test_capture_reasons(tmp_path, fetcher, flow, status, reason):
    res = await cap(fetcher, tmp_path, flow=flow)
    assert res.status is status and res.reason == reason
    for bad in ("Smith", "John", "Oak", "elsewhere", "http://", "https://"):
        assert bad not in res.reason


async def test_capture_write_failure_reason(tmp_path, monkeypatch):
    def fail(*a, **k):
        raise PermissionError("/home/john/secret")

    monkeypatch.setattr("dbr.search.capture._write_private", fail)
    res = await cap(FakeFetcher(), tmp_path)
    assert res.status is CaptureStatus.ERROR and res.reason == "write failed (PermissionError)"


async def test_capture_saved_without_marker_has_no_reason(tmp_path):
    res = await cap(FakeFetcher(), tmp_path)
    assert res.status is CaptureStatus.SAVED and res.reason is None


async def test_capture_saved_with_cards_and_markup_marker(tmp_path):
    html = page(CARD.replace("Avery Example", "John Smith") + SCRIPT)
    res = await cap(FakeFetcher(html=html), tmp_path)
    assert res.status is CaptureStatus.SAVED
    assert res.reason == 'marker "captcha" in markup only - check the skeleton'


async def test_capture_markup_marker_and_no_cards_is_blocked(tmp_path):
    res = await cap(FakeFetcher(html=page("<p>none</p>" + SCRIPT)), tmp_path)
    assert res.status is CaptureStatus.BLOCKED and res.reason == 'marker "captcha" (markup)'


def test_verify_names_the_marker():
    sel = Selectors(card="div.result-card", name="h2.name")
    flow = SearchFlow(broker_id="records-example", url_template=CFLOW.url_template, selectors=sel)
    ok = verify(page(CARD + SCRIPT), flow, PERSON)
    assert ok.blocked is False and ok.block_marker is None and ok.cards == 1
    bad = verify(page("<p>Verify you are human</p>"), flow, PERSON)
    assert bad.blocked is True and bad.block_marker == "verify you are human"


async def test_challenge_page_never_reaches_the_model_extractor(
    search_brokers, flows, household, tmp_path
):
    class Agent:
        calls = 0

        async def run(self, *a, **k):
            Agent.calls += 1
            raise AssertionError("extractor must not run")

    (tmp_path / "peoplefinder.example.test.html").write_text(
        page("<p>Please verify you are human</p>")
    )
    flow = flows["peoplefinder-example"].model_copy(update={"selectors": None})
    report = await BrowserSearcher(
        SavedPageFetcher(tmp_path), {flow.broker_id: flow}, Agent()
    ).search(household.id, search_brokers["peoplefinder-example"], household.member("parent-1"))
    assert report.outcome.status is SearchStatus.BLOCKED and Agent.calls == 0
