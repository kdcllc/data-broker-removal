"""Tavily search client. One POST per query through an injectable transport.

Every field of an answer is untrusted text. Errors name only an error class or an HTTP
status: never the key, the query or the answer.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Protocol

from dbr.search import Query, SearchError, SearchHit

TAVILY_URL = "https://api.tavily.com/search"
TIMEOUT_SECONDS = 30.0
MAX_RESULTS = 20
MAX_ANSWER_BYTES = 2 * 1024 * 1024
MAX_RAW_CONTENT = 20_000


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every 3xx: the default handler would copy the Authorization header to
    wherever the redirect points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


# The only name the default transport calls, so tests can replace it.
_opener = urllib.request.build_opener(_NoRedirect)
urlopen = _opener.open


class Transport(Protocol):
    def __call__(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> bytes: ...


def _default_transport(url: str, body: bytes, headers: dict[str, str], timeout: float) -> bytes:
    if url != TAVILY_URL:
        raise SearchError("unexpected url")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310
            status = getattr(response, "status", None) or response.getcode()
            if 300 <= status < 400:
                raise SearchError(f"HTTP {status}")
            data = response.read(MAX_ANSWER_BYTES + 1)
    except SearchError:
        raise
    except urllib.error.HTTPError as exc:
        raise SearchError(f"HTTP {exc.code}") from None
    except Exception as exc:
        raise SearchError(type(exc).__name__) from None
    if len(data) > MAX_ANSWER_BYTES:
        raise SearchError("answer too large")
    return data


def _http_url(value: object) -> str | None:
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        return value
    return None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


class TavilyClient:
    def __init__(self, api_key: str, transport: Transport | None = None) -> None:
        self._api_key = api_key
        self._transport = transport or _default_transport

    def __repr__(self) -> str:
        return "TavilyClient()"

    __str__ = __repr__

    def search(self, query: Query) -> list[SearchHit]:
        payload: dict[str, object] = {
            "query": query.text,
            "search_depth": "basic",
            "max_results": MAX_RESULTS,
            "include_raw_content": True,
        }
        if query.include_domains:
            payload["include_domains"] = list(query.include_domains)
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        body = json.dumps(payload).encode("utf-8")
        try:
            answer = self._transport(TAVILY_URL, body, headers, TIMEOUT_SECONDS)
        except SearchError:
            raise
        except Exception as exc:
            raise SearchError(type(exc).__name__) from None
        return self._parse(answer)

    @staticmethod
    def _parse(answer: bytes) -> list[SearchHit]:
        try:
            data = json.loads(answer)
        except (ValueError, RecursionError):
            raise SearchError("answer is not JSON") from None
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise SearchError("answer has no results")
        hits: list[SearchHit] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            url = _http_url(item.get("url"))
            if url is None:
                continue
            raw = item.get("raw_content")
            hits.append(
                SearchHit(
                    url=url,
                    title=_text(item.get("title")),
                    content=_text(item.get("content")),
                    raw_content=raw[:MAX_RAW_CONTENT] if isinstance(raw, str) else None,
                )
            )
        return hits
