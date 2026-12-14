"""Page fetchers: one results page in, its final URL, HTTP status and HTML out.

``SavedPageFetcher`` reads saved pages from disk (tests and dry runs, no network).
``PlaywrightFetcher`` loads the page in headless Chromium. It loads exactly the URL it is
given, waits a polite delay between requests to the same host, blocks images, fonts and
media, and never solves, clicks or waits out a bot check: the searcher reads a check as
``blocked`` and moves on.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from dbr.search.flows import HOST_RE, host_allowed

PLAYWRIGHT_HINT = (
    "the browser searcher needs Playwright: uv sync --extra browser "
    "then uv run playwright install chromium"
)
BLOCKED_RESOURCES = frozenset({"image", "font", "media"})
_HOST = HOST_RE


@dataclass(frozen=True)
class FetchedPage:
    url: str  # the final URL, after any redirect
    status: int
    html: str


class PageFetcher(Protocol):
    async def fetch(self, url: str, domain: str | None = None) -> FetchedPage:
        """Load one page. With ``domain``, navigation off that domain is refused."""
        ...


class SavedPageFetcher:
    """Serves ``<directory>/<host>.html`` for any URL on that host; 404 when missing."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.requested: list[str] = []

    async def fetch(self, url: str, domain: str | None = None) -> FetchedPage:
        self.requested.append(url)
        host = (urlsplit(url).hostname or "").lower()
        if not _HOST.match(host):
            return FetchedPage(url=url, status=404, html="")
        path = self.directory / f"{host}.html"
        if not path.is_file():
            return FetchedPage(url=url, status=404, html="")
        return FetchedPage(url=url, status=200, html=path.read_text(encoding="utf-8"))


@dataclass
class HostThrottle:
    """Keeps at least ``min_delay`` seconds between two requests to the same host."""

    min_delay: float = 5.0
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    _last: dict[str, float] = field(default_factory=dict)

    async def wait(self, host: str) -> None:
        last = self._last.get(host)
        if last is not None:
            remaining = self.min_delay - (self.clock() - last)
            if remaining > 0:
                await self.sleep(remaining)
        self._last[host] = self.clock()


def import_playwright() -> Any:
    """``async_playwright``, imported only when the browser searcher is used."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise ImportError(PLAYWRIGHT_HINT, name="playwright") from exc
    return async_playwright


class PlaywrightFetcher:
    """Headless Chromium, started once per fetcher. Use as ``async with``.

    Each fetch gets a fresh browser context, so no cookies carry over between family
    members' searches. It sends Chromium's own user agent, waits for the page's HTML
    only, and never clicks or solves anything. Navigation to another site is aborted; an
    HTTP redirect off the domain may still load, and the searcher then records ``error``
    from the final URL.
    """

    def __init__(
        self,
        *,
        min_delay: float = 5.0,
        timeout_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.timeout_ms = int(timeout_s * 1000)
        self.throttle = HostThrottle(min_delay=min_delay, clock=clock, sleep=sleep)
        self._pw: Any = None
        self._browser: Any = None

    async def __aenter__(self) -> PlaywrightFetcher:
        async_playwright = import_playwright()
        self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.launch(headless=True)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        browser, pw = self._browser, self._pw
        self._browser = self._pw = None
        try:
            if browser is not None:
                await browser.close()
        finally:
            if pw is not None:
                await pw.stop()

    @staticmethod
    def route_handler(domain: str | None) -> Callable[[Any], Awaitable[None]]:
        """Block images, fonts and media, and any navigation off ``domain``."""

        async def handle(route: Any) -> None:
            request = route.request
            if request.resource_type in BLOCKED_RESOURCES or (
                domain is not None
                and request.is_navigation_request()
                and not host_allowed(request.url, domain)
            ):
                await route.abort()
            else:
                await route.continue_()

        return handle

    async def fetch(self, url: str, domain: str | None = None) -> FetchedPage:
        if self._browser is None:
            raise RuntimeError("PlaywrightFetcher is not started; use 'async with'")
        await self.throttle.wait((urlsplit(url).hostname or "").lower())
        context = await self._browser.new_context()
        try:
            context.set_default_timeout(self.timeout_ms)
            await context.route("**/*", self.route_handler(domain))
            page = await context.new_page()
            response = await page.goto(url, wait_until="domcontentloaded")
            status = response.status if response is not None else 0
            return FetchedPage(url=page.url, status=status, html=await page.content())
        finally:
            await context.close()
