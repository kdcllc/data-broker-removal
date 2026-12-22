"""Judge search hits against a person with fixed, rule-based signals (no model).

Everything in a hit is untrusted text: it is only compared as a string, never followed.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from dbr.models import Broker, BrokerKind, MatchedHit, MatchLabel, PersonProfile
from dbr.search import Query, SearchHit

MAX_URL_LENGTH = 2048
MAX_DOMAINS = 20
AGE_WINDOW = 40
_TOKEN_SPLIT = re.compile(r"/|-|_|\+|\.|%20")
_WORD = re.compile(r"[a-z0-9']+")
_AGE_AFTER = re.compile(r"(?<![a-z0-9])aged?\s*:?\s*(\d{1,3})(?!\d)")
_AGE_YEARS_OLD = re.compile(r"(?<![0-9])(\d{1,3})\s+years?\s+old")


def queries_for(person: PersonProfile, brokers: list[Broker]) -> list[Query]:
    """Three queries: name + city + state, name + state, and the first again limited to
    the people-search domains. Only name, city and state are ever sent."""
    if not person.addresses:
        return []
    name = " ".join(person.full_name.replace('"', "").split())
    if not name:
        return []
    address = person.addresses[0]
    first = f'"{name}" {address.city} {address.state}'
    second = f'"{name}" {address.state}'
    people = [b for b in brokers if b.kind is BrokerKind.PEOPLE_SEARCH]
    domains: list[str] = []
    for host in [b.domain for b in people] + [a for b in people for a in b.aliases]:
        if host not in domains:
            domains.append(host)
    return [
        Query(text=first),
        Query(text=second),
        Query(text=first, include_domains=tuple(domains[:MAX_DOMAINS])),
    ]


def _clean_host(host: str) -> str:
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def broker_for_host(host: str, brokers: list[Broker]) -> str | None:
    """The broker whose domain or alias is the host or a dot-suffix of it (longest wins)."""
    host = _clean_host(host)
    if not host:
        return None
    best: tuple[int, str] | None = None
    for broker in brokers:
        for candidate in (broker.domain, *broker.aliases):
            if (host == candidate or host.endswith("." + candidate)) and (
                best is None or len(candidate) > best[0]
            ):
                best = (len(candidate), broker.id)
    return best[1] if best else None


def _words(value: str) -> list[str]:
    return _WORD.findall(value.lower())


def _phrase(words: list[str]) -> str:
    return r"\s+".join(re.escape(w) for w in words)


def _name_pattern(words: list[str]) -> str:
    first, last = words[0], words[-1]
    return rf"(?<![a-z0-9']){re.escape(first)}(?:\s+[a-z0-9'.]+)?\s+{re.escape(last)}(?![a-z0-9'])"


def _name_signal(names: list[str], text: str, tokens: list[str]) -> bool:
    for name in names:
        words = _words(name.replace('"', ""))
        if len(words) < 2:
            continue
        first, last = words[0], words[-1]
        if re.search(_name_pattern(words), text):
            return True
        for i, token in enumerate(tokens):
            if token != first:
                continue
            if i + 1 < len(tokens) and tokens[i + 1] == last:
                return True
            if i + 2 < len(tokens) and len(tokens[i + 1]) == 1 and tokens[i + 2] == last:
                return True
    return False


def _has_sequence(tokens: list[str], sequence: list[str]) -> bool:
    n = len(sequence)
    return any(tokens[i : i + n] == sequence for i in range(len(tokens) - n + 1))


def _street_signal(person: PersonProfile, text: str, tokens: list[str]) -> bool:
    for address in person.addresses:
        words = _words(address.street or "")
        if len(words) < 2 or not words[0].isdigit():
            continue
        sequence = words[:2]
        if _has_sequence(tokens, sequence) or re.search(
            rf"(?<![a-z0-9']){_phrase(sequence)}(?![a-z0-9'])", text
        ):
            return True
    return False


def _city_signal(person: PersonProfile, text: str, tokens: list[str]) -> bool:
    for address in person.addresses:
        city = _words(address.city)
        state = address.state.lower()
        if not city:
            continue
        if _has_sequence(tokens, [*city, state]):
            return True
        if re.search(rf"(?<![a-z0-9']){_phrase(city)}[\s,.\-]*{state}(?![a-z0-9'])", text):
            return True
    return False


def _ages_near_names(names: list[str], text: str) -> list[int]:
    """The first age expression starting within AGE_WINDOW characters after each name
    phrase; every other age on the page is ignored."""
    found: list[int] = []
    for name in names:
        words = _words(name.replace('"', ""))
        if len(words) < 2:
            continue
        for match in re.finditer(_name_pattern(words), text):
            rest = text[match.end() :]
            first = min(
                (m for m in (_AGE_AFTER.search(rest), _AGE_YEARS_OLD.search(rest)) if m),
                key=lambda m: m.start(),
                default=None,
            )
            if first is not None and first.start() <= AGE_WINDOW:
                n = int(first.group(1))
                if 0 < n <= 120:
                    found.append(n)
    return found


def _relative_signal(person: PersonProfile, text: str) -> bool:
    for relative in person.relatives:
        words = _words(relative)
        if len(words) >= 2 and re.search(rf"(?<![a-z0-9']){_phrase(words)}(?![a-z0-9'])", text):
            return True
    return False


def match_hit(
    hit: SearchHit, person: PersonProfile, brokers: list[Broker], year: int
) -> MatchedHit | None:
    """Label a hit as the person's listing on a catalog broker, or None. A hit whose page
    gives an age more than 2 away comes back labelled ``not_me`` (callers drop it)."""
    url = hit.url
    if not url.startswith(("https://", "http://")) or len(url) > MAX_URL_LENGTH:
        return None
    netloc = url.split("//", 1)[1]
    for stop in "/?#":
        netloc = netloc.split(stop, 1)[0]
    if "\\" in netloc or "@" in netloc:
        return None
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return None
    if not host:
        return None
    broker_id = broker_for_host(host, brokers)
    if broker_id is None:
        return None

    text = " | ".join((hit.title, hit.content, hit.raw_content or "")).lower()
    tokens = [t for t in _TOKEN_SPLIT.split(parsed.path.lower()) if t]

    signals: list[str] = []
    name = _name_signal([person.full_name, *person.other_names], text, tokens)
    if name:
        signals.append("name")
    street = _street_signal(person, text, tokens)
    if street:
        signals.append("street")
    city = _city_signal(person, text, tokens)
    if city:
        signals.append("city")
    age = False
    conflict = False
    if person.birth_year is not None:
        expected = year - person.birth_year
        for found in _ages_near_names([person.full_name, *person.other_names], text):
            if abs(found - expected) > 2:
                conflict = True
            elif abs(found - expected) <= 1:
                age = True
    if age and not conflict:
        signals.append("age")
    if _relative_signal(person, text):
        signals.append("relative")

    if conflict:
        reason = ",".join([*signals, "age_conflict"])
        return MatchedHit(broker_id=broker_id, url=url, label=MatchLabel.NOT_ME, reason=reason)

    others = len(signals) - (1 if name else 0)
    if name and others >= 2:
        label = MatchLabel.CONFIRMED
    elif name and others == 1:
        label = MatchLabel.LIKELY
    elif name:
        label = MatchLabel.POSSIBLE
    elif street and city:
        label = MatchLabel.LIKELY
    else:
        return None
    return MatchedHit(broker_id=broker_id, url=url, label=label, reason=",".join(signals))
