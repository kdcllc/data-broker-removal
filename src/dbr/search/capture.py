"""Capture one broker search page, and check a flow's selectors against a saved capture.

Raw captures hold real personal data (the person's own name, addresses and relatives, as the
broker shows them). They live only in the data directory
(``<data dir>/captures/<household id>/<broker id>/``), outside the repo, in 0700 folders
with 0600 files. Agents and anything that leaves the machine read only the skeleton: the
page's structure with every text node, link and personal token masked. Masking is
best effort by the rules stated on ``skeleton``; it does not claim to catch every personal
token (a name written in a form the rules do not split, or a token shorter than 4
characters glued into a longer word, can survive).

``capture`` makes at most one ``PageFetcher.fetch`` call, saves nothing unless the page
loaded cleanly on the broker's own domain, and never stores or returns exception text.
``verify`` reads a saved page with no network and reports counts and masked rows only.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, NavigableString
from pydantic import TypeAdapter, ValidationError

from dbr.agents.scout import normalize_name, person_names
from dbr.models import Broker, PersonProfile, Slug
from dbr.search.extract import (
    block_reason,
    extract_with_selectors,
    markup_marker,
)
from dbr.search.fetch import PageFetcher
from dbr.search.flows import HOST_RE, SearchFlow, host_allowed

KEPT_ATTRS = frozenset({"class", "id", "data-testid", "itemprop", "itemtype", "role", "type"})
DROPPED_CONTENT = ("script", "style", "noscript", "template")
STOP_TOKENS = frozenset(
    {"st", "rd", "dr", "ave", "av", "ln", "ct", "blvd", "hwy", "pl", "way", "apt", "ste"}
    | {"unit", "n", "s", "e", "w", "ne", "nw", "se", "sw"}
    | {"com", "net", "org", "edu", "gov", "io", "us", "test"}
)
_TLDS = frozenset({"com", "net", "org", "edu", "gov", "io", "us", "test"})
_WORDS = re.compile(r"[^\W_]+")
_SLUG = TypeAdapter(Slug)
_STATE_TAIL = re.compile(r"^(.*?)[\s,]*\b([A-Za-z]{2})$")
_DIGIT_RUN = re.compile(r"\d{4}")


class CaptureStatus(StrEnum):
    SAVED = "saved"
    BLOCKED = "blocked"
    ERROR = "error"
    OFF_DOMAIN = "off_domain"


@dataclass(frozen=True)
class CaptureResult:
    status: CaptureStatus
    household_id: str
    broker_id: str
    person_id: str
    page_path: Path | None = None
    skeleton_path: Path | None = None
    http_status: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class MaskedRow:
    name: str
    age: str
    location: str
    phones: list[str]
    relatives: list[str]
    link: str
    matches: bool


@dataclass(frozen=True)
class VerifyReport:
    has_selectors: bool
    cards: int
    fields: dict[str, int]
    rows: list[MaskedRow]
    blocked: bool
    block_marker: str | None = None


def _check_slugs(household_id: str, broker_id: str) -> None:
    try:
        _SLUG.validate_python(household_id)
        _SLUG.validate_python(broker_id)
    except ValidationError:
        raise ValueError("household_id and broker_id must be slugs") from None


def capture_dir(data_dir: Path, household_id: str, broker_id: str) -> Path:
    _check_slugs(household_id, broker_id)
    return data_dir / "captures" / household_id / broker_id


# ---------------------------------------------------------------- skeleton


def _fold(text: str) -> str:
    """Casefolded with accents removed, so ``José`` and ``jose`` compare equal."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _tokens(text: str) -> list[str]:
    return _WORDS.findall(_fold(text))


def sensitive_tokens(person: PersonProfile) -> set[str]:
    """Lowercase tokens of everything personal about ``person`` that a page could echo."""
    out: set[str] = set()

    def add(text: str | None) -> None:
        out.update(t for t in _tokens(text or "") if len(t) >= 2)

    for name in person_names(person):
        add(name)
    for relative in person.relatives:
        add(relative)
    for address in person.addresses:
        add(address.street)
        add(address.city)
        add(address.postal_code)
    for email in person.emails:
        local, _, domain = email.partition("@")
        add(local)
        for label in domain.lower().split("."):
            if label not in _TLDS:
                add(label)
    for phone in person.phones:
        digits = "".join(c for c in phone if c.isdigit())
        if len(digits) >= 2:
            out.add(digits)
    return out - STOP_TOKENS


def _split_camel(word: str) -> str:
    out: list[str] = []
    for prev, cur in zip(" " + word, word, strict=False):
        if cur.isupper() and (prev.islower() or prev.isdigit()):
            out.append(" ")
        out.append(cur)
    return "".join(out)


def _word_hits(word: str, sensitive: frozenset[str], long_ones: tuple[str, ...]) -> bool:
    subs = set(_WORDS.findall(_fold(_split_camel(word))))
    folded = _fold(word)
    return (
        bool(subs & sensitive)
        or any(tok in folded for tok in long_ones)
        or _DIGIT_RUN.search(word) is not None
    )


def _mask_value(value: str, sensitive: frozenset[str], long_ones: tuple[str, ...]) -> str:
    return " ".join("x" if _word_hits(w, sensitive, long_ones) else w for w in value.split())


def skeleton(html: str, sensitive: Iterable[str]) -> str:
    """The page's structure with text, links and personal tokens masked out.

    Keeps element names, nesting and attribute names. Keeps the values of ``class``,
    ``id``, ``data-testid``, ``itemprop``, ``itemtype``, ``role`` and ``type`` word by word
    (a word that holds a sensitive token, or a run of 4+ digits, becomes ``x``); every other
    attribute value becomes ``x`` and every text node ``T``. An element name or attribute
    name that holds a sensitive token (same word rule) is emitted as ``x-x`` or ``data-x``.
    Splitting and matching are Unicode-aware (casefolded, accents ignored).
    Script, style, noscript and template contents and all comments are removed.
    """
    tokens = frozenset(_fold(t) for t in sensitive)
    long_ones = tuple(t for t in tokens if len(t) >= 4)
    soup = BeautifulSoup(html, "html.parser")
    for el in soup.find_all(DROPPED_CONTENT):
        el.clear()
    for node in list(soup.find_all(string=True)):
        if type(node) is not NavigableString:  # comment, doctype, CDATA, processing
            node.extract()
        elif node.strip():
            node.replace_with("T")
    for tag in soup.find_all(True):
        attrs: dict[str, str] = {}
        for name, value in tag.attrs.items():
            text = " ".join(value) if isinstance(value, list) else str(value or "")
            shown = _mask_value(text, tokens, long_ones) if name in KEPT_ATTRS else "x"
            attrs["data-x" if _word_hits(name, tokens, long_ones) else name] = shown
        tag.attrs = attrs
        if _word_hits(tag.name, tokens, long_ones):
            tag.name = "x-x"
    return soup.decode()


# ---------------------------------------------------------------- capture


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
    finally:
        if fd >= 0:
            os.close(fd)


def _private_dir(data_dir: Path, household_id: str, broker_id: str) -> Path:
    path = data_dir
    for part in ("captures", household_id, broker_id):
        path = path / part
        path.mkdir(mode=0o700, exist_ok=True)
        path.chmod(0o700)
    return path


def _count_cards(html: str, flow: SearchFlow) -> int | None:
    """Card matches (capped at ``max_cards``) when the flow has selectors, else ``None``."""
    if flow.selectors is None:
        return None
    soup = BeautifulSoup(html, "html.parser")
    return min(len(soup.select(flow.selectors.card)), flow.max_cards)


async def capture(
    fetcher: PageFetcher,
    flow: SearchFlow,
    broker: Broker,
    person: PersonProfile,
    household_id: str,
    data_dir: Path,
    now: datetime,
) -> CaptureResult:
    """Fetch one search page and save it (raw, skeleton, id-only metadata) if it loaded."""
    _check_slugs(household_id, broker.id)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    def result(
        status: CaptureStatus,
        http: int | None = None,
        reason: str | None = None,
        **paths: Path,
    ) -> CaptureResult:
        return CaptureResult(
            status, household_id, broker.id, person.id, http_status=http, reason=reason, **paths
        )

    try:
        url = flow.build_url(person)
    except Exception as exc:  # noqa: BLE001 - a flow bug is an outcome; its text may hold names
        return result(CaptureStatus.ERROR, reason=f"url template failed ({type(exc).__name__})")
    if not host_allowed(url, broker.domain):
        return result(CaptureStatus.OFF_DOMAIN, reason="url off domain")
    try:
        page = await fetcher.fetch(url, domain=broker.domain)
    except Exception as exc:  # noqa: BLE001 - a failed load is an outcome; its text may hold names
        return result(CaptureStatus.ERROR, reason=f"fetch failed ({type(exc).__name__})")

    html = page.html or ""
    if not host_allowed(page.url, broker.domain):
        return result(CaptureStatus.OFF_DOMAIN, page.status, "redirected off domain")
    cards = _count_cards(html, flow)
    blocked = block_reason(page.status, html, flow.block_markers, cards)
    if blocked is not None:
        return result(CaptureStatus.BLOCKED, page.status, blocked)
    if not 200 <= page.status < 300:
        return result(CaptureStatus.ERROR, page.status, f"http {page.status}")

    stamp = now.astimezone(UTC)
    base = stamp.strftime("%Y%m%dT%H%M%SZ")
    meta = {
        "household_id": household_id,
        "broker_id": broker.id,
        "person_id": person.id,
        "captured_at": stamp.isoformat(),
        "http_status": page.status,
        "final_host": (urlsplit(page.url).hostname or "").lower(),
    }
    written: list[Path] = []
    try:
        folder = _private_dir(data_dir, household_id, broker_id=broker.id)
        page_path = folder / f"{base}.html"
        skeleton_path = folder / f"{base}.skeleton.html"
        for path, text in (
            (page_path, html),
            (skeleton_path, skeleton(html, sensitive_tokens(person))),
            (folder / f"{base}.json", json.dumps(meta, indent=2) + "\n"),
        ):
            written.append(path)
            _write_private(path, text)
    except OSError as exc:
        for path in written:
            path.unlink(missing_ok=True)
        return result(CaptureStatus.ERROR, page.status, f"write failed ({type(exc).__name__})")
    marker = markup_marker(html, flow.block_markers)
    note = f'marker "{marker}" in markup only - check the skeleton' if marker else None
    return result(
        CaptureStatus.SAVED,
        page.status,
        note,
        page_path=page_path,
        skeleton_path=skeleton_path,
    )


def latest_capture(data_dir: Path, household_id: str, broker_id: str) -> Path | None:
    """The newest raw capture (not a skeleton), by file name; ``None`` when nothing saved."""
    folder = capture_dir(data_dir, household_id, broker_id)
    if not folder.is_dir():
        return None
    pages = sorted(
        p.name
        for p in folder.glob("*.html")
        if p.is_file() and not p.name.endswith(".skeleton.html")
    )
    return folder / pages[-1] if pages else None


# ---------------------------------------------------------------- verify


def mask_name(text: str) -> str:
    """Each word keeps its first character, the rest become ``*``."""
    return " ".join(w[0] + "*" * (len(w) - 1) for w in text.split())


def mask_age(age: int | None) -> str:
    return "-" if age is None else f"{age // 10}x"


def mask_location(text: str) -> str:
    m = _STATE_TAIL.match(text.strip())
    if m and m.group(1):
        return f"{mask_name(m.group(1))} {m.group(2).upper()}"
    return mask_name(text)


def mask_phone(text: str) -> str:
    digits = "".join(c for c in text if c.isdigit())
    return f"***-***-**{digits[-2:]}" if len(digits) >= 2 else "***-***-****"


def mask_link(link: str | None, flow: SearchFlow) -> str:
    if not link:
        return "-"
    try:
        host = (urlsplit(link.strip()).hostname or flow.host).lower()
    except ValueError:
        return "-"
    return f"https://{host}/…" if HOST_RE.match(host) else "-"


def verify(html: str, flow: SearchFlow, person: PersonProfile) -> VerifyReport:
    """Run the flow's selectors on a saved page: counts and masked rows, no network."""
    sel = flow.selectors
    cards = _count_cards(html, flow)
    reason = block_reason(200, html, flow.block_markers, cards)
    blocked = reason is not None
    marker = reason.split('"')[1] if reason else None
    if sel is None:
        return VerifyReport(False, 0, {}, [], blocked, marker)
    extracted = extract_with_selectors(html, flow)
    fields = {"name": sum(1 for r in extracted if r.name)}
    if sel.age:
        fields["age"] = sum(1 for r in extracted if r.age is not None)
    if sel.location:
        fields["location"] = sum(1 for r in extracted if r.locations)
    if sel.phone:
        fields["phone"] = sum(1 for r in extracted if r.phones)
    if sel.relative:
        fields["relative"] = sum(1 for r in extracted if r.relatives)
    if sel.link:
        fields["link"] = sum(1 for r in extracted if r.link)
    wanted = person_names(person)
    rows = [
        MaskedRow(
            name=mask_name(r.name),
            age=mask_age(r.age),
            location="; ".join(mask_location(x) for x in r.locations) or "-",
            phones=[mask_phone(p) for p in r.phones],
            relatives=[mask_name(x) for x in r.relatives],
            link=mask_link(r.link, flow),
            matches=normalize_name(r.name) in wanted,
        )
        for r in extracted
    ]
    return VerifyReport(True, cards or 0, fields, rows, blocked, marker)
