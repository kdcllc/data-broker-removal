from __future__ import annotations

import io
import json
import urllib.request
from email.message import Message
from urllib.response import addinfourl

import pytest

from dbr.search import Query, SearchError, tavily
from dbr.search.tavily import TAVILY_URL, TavilyClient

KEY = "tvly-secret-key-0001"
QUERY = Query(text='"Avery Quillfeather" Springfield IL')


def answer(*results) -> bytes:
    return json.dumps({"results": list(results)}).encode()


class Recorder:
    def __init__(self, reply: bytes):
        self.reply = reply
        self.calls: list[tuple] = []

    def __call__(self, url, body, headers, timeout):
        self.calls.append((url, body, headers, timeout))
        return self.reply


def test_request_shape_and_parse():
    rec = Recorder(
        answer(
            {"url": "https://a.test/1", "title": "T", "content": "C", "raw_content": "R" * 30000},
            {"url": "javascript:alert(1)", "title": "bad"},
            {"url": "https://a.test/2"},
            "not a dict",
        )
    )
    client = TavilyClient(KEY, rec)
    hits = client.search(Query(text="q", include_domains=("a.test", "b.test")))
    url, body, headers, timeout = rec.calls[0]
    assert url == TAVILY_URL and timeout == 30
    assert json.loads(body) == {
        "query": "q",
        "search_depth": "basic",
        "max_results": 20,
        "include_raw_content": True,
        "include_domains": ["a.test", "b.test"],
    }
    assert headers == {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}
    assert [h.url for h in hits] == ["https://a.test/1", "https://a.test/2"]
    assert hits[0].title == "T" and len(hits[0].raw_content) == 20000
    assert hits[1].raw_content is None


def test_no_include_domains_key_when_unfiltered():
    rec = Recorder(answer())
    assert TavilyClient(KEY, rec).search(QUERY) == []
    assert "include_domains" not in json.loads(rec.calls[0][1])


def test_key_never_shown():
    client = TavilyClient(KEY)
    assert KEY not in repr(client) and KEY not in str(client)


@pytest.mark.parametrize("reply", [b"<html>", b"[]", b'{"nope": 1}', b'{"results": "x"}'])
def test_bad_answers_raise_clean(reply):
    with pytest.raises(SearchError) as err:
        TavilyClient(KEY, Recorder(reply)).search(QUERY)
    text = str(err.value)
    assert KEY not in text and "Avery" not in text and "html" not in text


def test_transport_error_names_only_class():
    def boom(url, body, headers, timeout):
        raise ConnectionError(f"failed for {KEY} {QUERY.text}")

    with pytest.raises(SearchError) as err:
        TavilyClient(KEY, boom).search(QUERY)
    assert str(err.value) == "ConnectionError"
    assert err.value.__cause__ is None


class Stub(urllib.request.BaseHandler):
    handler_order = 100

    def __init__(self, code: int, body: bytes = b"", location: str | None = None):
        self.code, self.body, self.location = code, body, location
        self.requested: list[str] = []

    def https_open(self, req):
        self.requested.append(req.full_url)
        headers = Message()
        if self.location:
            headers["Location"] = self.location
        resp = addinfourl(io.BytesIO(self.body), headers, req.full_url, code=self.code)
        resp.msg = "stub"
        return resp


def use_stub(monkeypatch, stub: Stub) -> None:
    opener = urllib.request.build_opener(tavily._NoRedirect, stub)
    monkeypatch.setattr(tavily, "urlopen", opener.open)


def test_redirect_is_refused(monkeypatch):
    stub = Stub(302, location="https://evil.test/steal")
    use_stub(monkeypatch, stub)
    with pytest.raises(SearchError) as err:
        TavilyClient(KEY).search(QUERY)
    assert str(err.value) == "HTTP 302"
    assert stub.requested == [TAVILY_URL]


def test_http_error_status_only(monkeypatch):
    use_stub(monkeypatch, Stub(401, b"bad key " + KEY.encode()))
    with pytest.raises(SearchError) as err:
        TavilyClient(KEY).search(QUERY)
    assert str(err.value) == "HTTP 401"


def test_default_transport_success(monkeypatch):
    use_stub(monkeypatch, Stub(200, answer({"url": "https://a.test/1"})))
    assert [h.url for h in TavilyClient(KEY).search(QUERY)] == ["https://a.test/1"]


def test_answer_too_large(monkeypatch):
    big = b'{"results": [], "pad": "' + b"x" * (2 * 1024 * 1024) + b'"}'
    use_stub(monkeypatch, Stub(200, big))
    with pytest.raises(SearchError, match="^answer too large$"):
        TavilyClient(KEY).search(QUERY)


def test_default_opener_is_the_no_redirect_one():
    assert tavily.urlopen is not None
    assert any(isinstance(h, tavily._NoRedirect) for h in tavily._opener.handlers)


def test_uppercase_scheme_result_is_skipped():
    rec = Recorder(answer({"url": "HTTPS://a.test/1"}, {"url": "https://a.test/2"}))
    assert [h.url for h in TavilyClient(KEY, rec).search(QUERY)] == ["https://a.test/2"]
