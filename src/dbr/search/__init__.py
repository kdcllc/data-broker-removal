"""Live search worker for the Scout agent.

``BrowserSearcher`` loads one broker results page per person per broker per cycle,
through a ``PageFetcher`` (saved pages or headless Chromium), and extracts listings with
the broker's verified ``SearchFlow``. It never follows links, never solves a CAPTCHA and
never retries a block: a bot check is recorded as ``blocked`` and left alone.
"""

from dbr.search.fetch import FetchedPage, PageFetcher, PlaywrightFetcher, SavedPageFetcher
from dbr.search.flows import (
    SearchFlow,
    Selectors,
    SkippedBroker,
    SkipReason,
    load_flows,
    load_skipped,
)
from dbr.search.rescan import RescanPolicy, rescan_days
from dbr.search.searcher import BrowserSearcher

__all__ = [
    "BrowserSearcher",
    "FetchedPage",
    "PageFetcher",
    "PlaywrightFetcher",
    "SavedPageFetcher",
    "RescanPolicy",
    "SearchFlow",
    "Selectors",
    "SkipReason",
    "SkippedBroker",
    "load_flows",
    "load_skipped",
    "rescan_days",
]
