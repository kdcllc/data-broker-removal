"""Confirmation links: a strict host check and a stdlib client that never follows a
redirect by itself. No network: a fake transport, or a patched ``OpenerDirector.open``."""

import io
import ssl
import urllib.error
import urllib.request
from email.message import Message

import pytest

import dbr.mail.links as links_mod
from dbr.mail.links import (
    MAX_BODY,
    MAX_REDIRECTS,
    TOTAL_S,
    USER_AGENT,
    ConfirmLinkClient,
    LinkResponse,
    UrllibTransport,
    link_allowed,
)
from dbr.models import LinkStatus

DOMAIN = "peoplefinder.example.test"
LINK = "https://peoplefinder.example.test/optout/confirm?token=fict-0001"


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        (LINK, True),
        ("https://www.peoplefinder.example.test/c", True),
        ("https://peoplefinder.example.test:443/c", True),
        ("https://peoplefinder.example.test:8443/c", False),
        ("https://peoplefinder.example.test:0/c", False),
        ("https://peoplefinder.example.test:99999/c", False),
        ("http://peoplefinder.example.test/c", False),
        ("https://user@peoplefinder.example.test/c", False),
        ("https://user:pw@peoplefinder.example.test/c", False),
        ("https://peoplefinder.example.test.evil.test/c", False),
        ("https://evilpeoplefinder.example.test/c", False),
        ("https://peoplefinder.example.test\\@evil.test/c", False),
        ("javascript:alert(1)", False),
        ("", False),
    ],
)
def test_link_allowed_is_strict(url, ok):
    assert link_allowed(url, DOMAIN) is ok


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requested: list[str] = []
        self.deadlines: list[float] = []

    def get(self, url: str, deadline: float) -> LinkResponse:
        self.requested.append(url)
        self.deadlines.append(deadline)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def client(*responses) -> tuple[ConfirmLinkClient, FakeTransport]:
    t = FakeTransport(responses)
    return ConfirmLinkClient(transport=t), t


async def test_2xx_is_opened():
    c, t = client(LinkResponse(200))
    assert await c.open(LINK, DOMAIN) == (LinkStatus.OPENED, "http 200")
    assert t.requested == [LINK]


async def test_on_domain_redirects_are_followed_by_hand():
    c, t = client(
        LinkResponse(302, "/optout/done"),
        LinkResponse(301, "https://www.peoplefinder.example.test/thanks"),
        LinkResponse(204),
    )
    assert await c.open(LINK, DOMAIN) == (LinkStatus.OPENED, "http 204")
    assert t.requested == [
        LINK,
        "https://peoplefinder.example.test/optout/done",
        "https://www.peoplefinder.example.test/thanks",
    ]


@pytest.mark.parametrize(
    "location",
    [
        "https://elsewhere.test/x",
        "//elsewhere.test/x",
        "http://peoplefinder.example.test/x",
        "https://peoplefinder.example.test:8443/x",
        "https://u@peoplefinder.example.test/x",
    ],
)
async def test_redirect_off_the_broker_domain_is_never_requested(location):
    c, t = client(LinkResponse(302, location))
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "redirect off broker domain")
    assert t.requested == [LINK]


@pytest.mark.parametrize(
    "location",
    [
        "/account/undo",
        "https://peoplefinder.example.test/optout/restore?t=1",
        "/x?next=%252Faccount%252Flogin",  # percent-encoded twice
        "/l/re-activate",
        "/l?do=keep",
    ],
)
async def test_a_redirect_to_a_page_with_bad_words_is_never_requested(location):
    c, t = client(LinkResponse(302, location))
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "redirect to an unexpected page")
    assert t.requested == [LINK]


async def test_a_start_link_with_bad_words_is_never_requested():
    c, t = client(LinkResponse(200))
    bad = "https://peoplefinder.example.test/c?t=%2575ndo"
    assert await c.open(bad, DOMAIN) == (LinkStatus.FAILED, "link to an unexpected page")
    assert t.requested == []


async def test_the_url_check_can_be_given():
    t = FakeTransport([LinkResponse(302, "/optout/done")])
    c = ConfirmLinkClient(transport=t, url_ok=lambda url: "done" not in url)
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "redirect to an unexpected page")
    assert t.requested == [LINK]


async def test_too_many_redirects():
    hops = [LinkResponse(302, f"/hop{i}") for i in range(MAX_REDIRECTS + 1)]
    c, t = client(*hops)
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "too many redirects")
    assert len(t.requested) == MAX_REDIRECTS + 1 == 4


async def test_errors_and_bad_statuses_fail():
    c, _ = client(LinkResponse(404))
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "http 404")
    c, _ = client(LinkResponse(302, None))
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "http 302")
    c, _ = client(TimeoutError("slow"))
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "timed out")
    c, _ = client(urllib.error.URLError(TimeoutError("slow")))
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "timed out")
    c, _ = client(ConnectionResetError("x"))
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "ConnectionResetError")


async def test_off_domain_start_is_never_requested():
    c, t = client(LinkResponse(200))
    status, _ = await c.open("https://elsewhere.test/c", DOMAIN)
    assert status is LinkStatus.FAILED and t.requested == []


# --- the real urllib transport, against a patched OpenerDirector.open ------------------


class FakeResponse(io.BytesIO):
    def __init__(self, status: int, body: bytes = b"ok"):
        super().__init__(body)
        self.status = status
        self.reads: list[int] = []
        self.got = 0

    def getcode(self):
        return self.status

    def read(self, n=-1):
        self.reads.append(n)
        data = super().read(n)
        self.got += len(data)
        return data

    read1 = read


def _headers(**kw) -> Message:
    m = Message()
    for k, v in kw.items():
        m[k] = v
    return m


@pytest.fixture
def opened(monkeypatch):
    calls: list[tuple] = []
    plan: list = []

    def fake_open(self, req, data=None, timeout=None):
        calls.append((self, req, timeout))
        item = plan.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    return calls, plan


async def test_urllib_transport_makes_one_plain_get(opened):
    calls, plan = opened
    resp = FakeResponse(200, b"x" * (MAX_BODY + 10))
    plan.append(resp)
    c = ConfirmLinkClient(transport=UrllibTransport())
    assert await c.open(LINK, DOMAIN) == (LinkStatus.OPENED, "http 200")
    ((opener, req, timeout),) = calls
    assert req.get_method() == "GET" and req.data is None
    assert req.full_url == LINK
    assert req.get_header("User-agent") == USER_AGENT == "dbr-inbox/1"
    assert timeout == 20
    assert resp.got == sum(resp.reads) == MAX_BODY == 256 * 1024  # never past the cap
    assert len(resp.reads) > 1 and max(resp.reads) <= 16 * 1024  # in chunks
    https = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    ctx = https[0]._context
    assert ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname


async def test_urllib_transport_never_follows_a_redirect_by_itself(opened):
    calls, plan = opened
    plan.append(
        urllib.error.HTTPError(
            LINK, 302, "Found", _headers(Location="https://elsewhere.test/x"), io.BytesIO()
        )
    )
    c = ConfirmLinkClient(transport=UrllibTransport())
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "redirect off broker domain")
    assert len(calls) == 1


def test_the_redirect_handler_refuses_to_build_a_redirect():
    t = UrllibTransport()
    (handler,) = [h for h in t.opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    req = urllib.request.Request(LINK)
    assert handler.redirect_request(req, None, 302, "Found", {}, "https://elsewhere.test/") is None


async def test_urllib_transport_records_http_errors(opened):
    _, plan = opened
    plan.append(urllib.error.HTTPError(LINK, 500, "err", _headers(), io.BytesIO()))
    c = ConfirmLinkClient(transport=UrllibTransport())
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "http 500")


# --- one deadline for the whole attempt: connect, read and every redirect --------------


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(links_mod.time, "monotonic", lambda: now[0])
    return now


class SlowResponse(FakeResponse):
    """Drips one byte per read, each read taking ten seconds."""

    def __init__(self, now, status=200):
        super().__init__(status, b"x" * 1000)
        self.now = now

    def read(self, n=-1):
        self.now[0] += 10
        self.reads.append(n)
        return io.BytesIO.read(self, 1)

    read1 = read


async def test_a_slow_body_hits_the_total_deadline(opened, clock):
    assert TOTAL_S == 30
    _, plan = opened
    resp = SlowResponse(clock)
    plan.append(resp)
    c = ConfirmLinkClient(transport=UrllibTransport())
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "timed out")
    assert len(resp.reads) <= 4  # stopped at the deadline, not at the end of the body


async def test_a_slow_connect_hits_the_total_deadline(monkeypatch, clock):
    def slow_open(self, req, data=None, timeout=None):
        clock[0] += 31
        return FakeResponse(200)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", slow_open)
    c = ConfirmLinkClient(transport=UrllibTransport())
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "timed out")


async def test_the_socket_timeout_never_outlasts_the_deadline(opened, clock):
    calls, plan = opened
    plan.append(FakeResponse(200))
    t = UrllibTransport()
    t.get(LINK, clock[0] + 5)
    assert calls[0][2] == 5


async def test_redirect_hops_share_one_deadline(clock):
    class Hops:
        requested: list[str] = []

        def get(self, url, deadline):
            self.requested.append(url)
            clock[0] += 12
            return LinkResponse(302, f"/hop{len(self.requested)}")

    t = Hops()
    c = ConfirmLinkClient(transport=t)
    assert await c.open(LINK, DOMAIN) == (LinkStatus.FAILED, "timed out")
    assert len(t.requested) == 3  # 0 s, 12 s, 24 s; the fourth would start at 36 s
