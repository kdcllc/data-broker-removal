"""Opening one confirmation link from a broker's mail, and nothing more.

No browser: no JavaScript runs, no form is filled, nothing on the page is clicked. The
client makes plain GET requests with the standard library, verifies certificates
(``ssl.create_default_context()``), and reads at most ``MAX_BODY`` bytes, in chunks.
One attempt, every redirect hop included, has ``TOTAL_S`` in all: connecting and each
read are checked against that deadline with ``time.monotonic()`` (the socket timeout is
``TIMEOUT_S`` or the time left, whichever is less), so a server that drips its answer
cannot hold the run; past it the attempt is ``failed`` ("timed out").
It never follows a redirect by itself: each ``Location`` is resolved
by hand, checked with ``link_allowed`` against the broker's domain *before* any request
is made to it, and at most ``MAX_REDIRECTS`` are followed. A redirect anywhere else ends
the attempt as ``failed`` without contacting that host. Every URL, the first one and each
hop, must also pass ``url_ok`` (by default: no ``BAD_WORDS`` in its percent-decoded path,
query or fragment), or the attempt is ``failed`` before that URL is requested.

``BAD_WORDS`` and ``has_bad_words`` are shared with the inbox agent: a word is found
however it is split (spaces, punctuation, tags, zero-width or soft-hyphen characters),
because the check runs on the text with every non-word character removed.
"""

from __future__ import annotations

import asyncio
import re
import ssl
import time
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import unquote, urljoin, urlsplit

from dbr.models import LinkStatus
from dbr.search.flows import host_allowed

TIMEOUT_S = 20  # per socket operation
TOTAL_S = 30  # one attempt in all: connects, reads and redirect hops
MAX_BODY = 256 * 1024
CHUNK = 16 * 1024
MAX_REDIRECTS = 3
USER_AGENT = "dbr-inbox/1"
_REDIRECTS = frozenset({301, 302, 303, 307, 308})

# A mail or a page that says any of these is not a plain "confirm your request".
BAD_WORDS = (
    "undo",
    "restore",
    "reinstate",
    "relist",
    "republish",
    "repost",
    "reactivate",
    "re-activate",
    "reenable",
    "re-enable",
    "unhide",
    "revert",
    "keep",
    "reject",
    "withdraw",
    "revoke",
    "cancel",
    "unsubscribe",
    "stop",
    "object",
    "deactivate",
    "opt back",
    "opt in",
    "not you",
    "didn't request",
    "did not request",
    "did not make",
    "account",
    "login",
    "log in",
    "signin",
    "sign in",
    "password",
    "delete account",
    "put it back",
    "back online",
    "show my",
)
_NON_WORD = re.compile(r"[\W_]+")


def normalise_text(text: str) -> str:
    """NFKC, format characters (zero-width, soft hyphen, joiners) dropped, casefolded."""
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf").casefold()


def _squash(text: str) -> str:
    return _NON_WORD.sub("", text)


_BAD_SQUASHED = tuple(_squash(w) for w in BAD_WORDS)


def has_bad_words(text: str) -> bool:
    """A bad word anywhere in the text, however split: "un do", "un-do" and "un<b>do"
    all read "undo". Fail-closed: "first opt-out" reads "stop" too."""
    squashed = _squash(normalise_text(text))
    return any(w in squashed for w in _BAD_SQUASHED)


def decode_url(text: str) -> str:
    """Percent-decoded (and ``+`` read as a space) until it no longer changes."""
    for _ in range(10):
        decoded = unquote(text.replace("+", " "))
        if decoded == text:
            break
        text = decoded
    return text


def url_words(url: str) -> str:
    """The decoded path, query and fragment of a URL; "" when it does not parse."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    return decode_url(f"{parts.path} {parts.query} {parts.fragment}")


def url_has_bad_words(url: str) -> bool:
    try:
        urlsplit(url)
    except ValueError:
        return True
    return has_bad_words(url_words(url))


def url_ok(url: str) -> bool:
    """The default hop check: no ``BAD_WORDS`` in the decoded path, query or fragment."""
    return not url_has_bad_words(url)


def link_allowed(url: str, domain: str) -> bool:
    """https, no userinfo, port absent or 443, host the broker's domain or a subdomain."""
    if not host_allowed(url, domain):  # https, no userinfo, plain host on the domain
        return False
    try:
        port = urlsplit(url).port
    except ValueError:
        return False
    return port is None or port == 443


@dataclass(frozen=True)
class LinkResponse:
    status: int
    location: str | None = None


class LinkTransport(Protocol):
    def get(self, url: str, deadline: float) -> LinkResponse:
        """One GET, no redirect followed, raising ``TimeoutError`` once
        ``time.monotonic()`` passes ``deadline``. Blocking; run in a worker thread."""
        ...


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("link deadline passed")
    return left


def _read_capped(resp: object, deadline: float) -> None:
    """Up to ``MAX_BODY`` bytes, one chunk at a time, checking the deadline before each."""
    read = getattr(resp, "read1", None) or resp.read  # type: ignore[attr-defined]
    total = 0
    while total < MAX_BODY:
        _left(deadline)
        chunk = read(min(CHUNK, MAX_BODY - total))
        if not chunk:
            return
        total += len(chunk)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never builds a follow-up request: the 3xx surfaces as an ``HTTPError``."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


class UrllibTransport:
    """``LinkTransport`` over ``urllib.request``. GET only, no automatic redirects."""

    def __init__(self) -> None:
        context = ssl.create_default_context()
        self.opener = urllib.request.build_opener(
            _NoRedirect(), urllib.request.HTTPSHandler(context=context)
        )

    def get(self, url: str, deadline: float) -> LinkResponse:
        req = urllib.request.Request(  # noqa: S310 - the caller checked https and the host
            url, method="GET", headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"}
        )
        try:
            with self.opener.open(req, timeout=min(TIMEOUT_S, _left(deadline))) as resp:
                status = int(resp.getcode())
                _read_capped(resp, deadline)
                return LinkResponse(status)
        except urllib.error.HTTPError as err:
            location = err.headers.get("Location") if err.headers is not None else None
            err.close()
            return LinkResponse(int(err.code), str(location) if location else None)


def _timed_out(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", None) if isinstance(exc, urllib.error.URLError) else None
    return isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)


class ConfirmLinkClient:
    """Opens one confirmation link, following on-domain redirects by hand only."""

    def __init__(
        self,
        transport: LinkTransport | None = None,
        url_ok: Callable[[str], bool] = url_ok,
    ) -> None:
        self.transport = transport or UrllibTransport()
        self.url_ok = url_ok

    async def open(self, url: str, domain: str) -> tuple[LinkStatus, str]:
        current = url
        if not link_allowed(current, domain):
            return LinkStatus.FAILED, "link is not on the broker's domain"
        if not self.url_ok(current):
            return LinkStatus.FAILED, "link to an unexpected page"
        deadline = time.monotonic() + TOTAL_S
        for hop in range(MAX_REDIRECTS + 1):
            if time.monotonic() >= deadline:
                return LinkStatus.FAILED, "timed out"
            try:
                resp = await asyncio.to_thread(self.transport.get, current, deadline)
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                if _timed_out(exc):
                    return LinkStatus.FAILED, "timed out"
                return LinkStatus.FAILED, type(exc).__name__
            if 200 <= resp.status < 300:
                return LinkStatus.OPENED, f"http {resp.status}"
            if resp.status not in _REDIRECTS or not resp.location:
                return LinkStatus.FAILED, f"http {resp.status}"
            if hop == MAX_REDIRECTS:
                break
            try:
                current = urljoin(current, resp.location.strip())
            except ValueError:
                return LinkStatus.FAILED, "redirect off broker domain"
            if not link_allowed(current, domain):
                return LinkStatus.FAILED, "redirect off broker domain"
            if not self.url_ok(current):
                return LinkStatus.FAILED, "redirect to an unexpected page"
        return LinkStatus.FAILED, "too many redirects"
