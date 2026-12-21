"""Build the registry part of the broker catalog from f-ck_data_brokers' broker lists.

Offline only: it reads two JSON files already on disk (``brokers.json`` and, optionally,
``more_brokers.json`` from github.com/gary23w/f-ck_data_brokers, MIT licensed; see
``THIRD_PARTY_NOTICES.md``) and writes ``src/dbr/catalog/registry.yaml``. Nothing is
fetched. Both files are data: their text is never followed as an instruction, and every
value is checked before it is written (names made printable, emails and URLs validated).

What is kept, following the upstream tool's own rules (``registry.py`` ``usable``):

- the official registries (ids ``ca-``, ``or-``, ``tx-``) and the reviewed extra brokers
  (``more-``) whose ``only`` is empty or names a US place; platforms (``app-``), phone
  companies (``tel-``) and work-contact brokers (``business: true``, which upstream
  writes to only when a person turns that on) are left out;
- the corrections in ``more_brokers.json``: ``left_out`` companies (and their ``also``
  keys) are dropped, ``dead`` addresses are never used, ``found`` gives an address or a
  request page where the registries leave none (or ``preferred`` says it wins), and
  ``same`` joins two registrations of one company;
- entries joined by ``same_as`` (one company registered in several places), and entries
  on the same website domain, become one broker, so a reply's domain names one broker;
- an entry is dropped when it has no usable domain, or neither a valid email nor an
  https page to reach it.

Coverage: upstream's ``only`` place names become two-letter US state codes in
``states`` (empty means every state). Upstream's ``us_other`` is every US state (and DC)
that upstream's ``laws.US_PLACES`` does not name on its own.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

UPSTREAM_REPO = "https://github.com/gary23w/f-ck_data_brokers"
UPSTREAM_LICENSE = "MIT"
UPSTREAM_COPYRIGHT = "Copyright (c) 2026 The fuck_data_brokers contributors"

# Sources in upstream's order: an earlier source's entry names a merged company.
PREFIXES = ("ca", "or", "tx", "more")

# Upstream's US place names (src/fuck_data_brokers/laws.py, US_PLACES, at commit
# 77505d6b267a53fdd7393f5c21238133a2e777f6), each with its state code. "us_other" is
# every other US state: ALL_STATES minus these.
US_PLACES: dict[str, str] = {
    "california": "CA",
    "colorado": "CO",
    "connecticut": "CT",
    "delaware": "DE",
    "indiana": "IN",
    "iowa": "IA",
    "kentucky": "KY",
    "maryland": "MD",
    "minnesota": "MN",
    "montana": "MT",
    "nebraska": "NE",
    "new_hampshire": "NH",
    "new_jersey": "NJ",
    "oregon": "OR",
    "rhode_island": "RI",
    "tennessee": "TN",
    "texas": "TX",
    "utah": "UT",
    "virginia": "VA",
}
US_OTHER = "us_other"
# The 50 states and the District of Columbia.
ALL_STATES: frozenset[str] = frozenset(
    {
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
        "DC",
    }
)
OTHER_STATES: frozenset[str] = ALL_STATES - frozenset(US_PLACES.values())

# Domains many companies share (free mail, privacy-request platforms): never a broker's
# own domain, so a reply from one is never taken for a broker's.
SHARED_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "yahoo.com",
        "aol.com",
        "icloud.com",
        "me.com",
        "protonmail.com",
        "proton.me",
        "onetrust.com",
        "trustarc.com",
        "termly.io",
        "osano.com",
        "transcend.io",
        "securiti.ai",
        "ketch.com",
        "datagrail.io",
        "google.com",
        "forms.gle",
    }
)

_EMAIL = re.compile(
    r"^[a-z0-9](?:[a-z0-9._%+-]{0,62}[a-z0-9_%+-])?@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z]{2,24}$"
)
_HOST = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
_BARE_HOST_START = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}(?:[/?#]|$)")
_URL_CHARS = re.compile(r"^[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+$")
_SLUG_BAD = re.compile(r"[^a-z0-9-]+")
# A role mailbox, not a person's: what a request should go to.
_ROLE = re.compile(
    r"privacy|dsar|opt-?out|optout|unsubscribe|legal|dpo|compliance|ccpa|cpra|gdpr|"
    r"request|rights|delet|remov|consumer|data-?protection|donotsell|dnsmpi|suppress"
)
# Another department's mailbox (upstream's ``designated``: account, billing, sales, tax).
_OTHER_DEPT = re.compile(r"account|billing|sales|tax")
_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")


class ImportError_(ValueError):  # noqa: N801 - not the builtin ImportError
    """The upstream files are not in the shape this importer reads."""


def printable(text: Any, limit: int = 200) -> str:
    """Words from the upstream lists, safe to show: control and format characters
    removed (as upstream's ``addresses.printable``), spaces collapsed."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    kept = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in raw)
    return " ".join(kept.split())[:limit]


def clean_email(value: Any) -> str | None:
    """A plain, valid email address (lower-cased), or None."""
    text = str(value or "").strip().lower()
    if text.startswith("mailto:"):
        text = text[len("mailto:") :]
    text = text.rstrip(".;,")
    if len(text) > 254 or ".." in text or not _EMAIL.fullmatch(text):
        return None
    return text


def email_domain(address: str) -> str:
    return address.rpartition("@")[2]


def registrable(host: str) -> str:
    """The name a company registers: ``privacy.atlas.example.com`` is ``example.com``,
    ``shop.example.co.uk`` is ``example.co.uk`` (as upstream's ``registry.domains``)."""
    labels = [x for x in host.split(".") if x]
    size = (
        3
        if len(labels) >= 3
        and len(labels[-1]) == 2
        and labels[-2] in ("co", "com", "org", "net", "ac", "gov")
        else 2
    )
    return ".".join(labels[-size:])


def https_url(value: Any) -> str | None:
    """An https:// URL, or None. A bare ``www.example.com/x`` gets ``https://``, an
    ``http://`` one becomes ``https://``, a trailing ``;`` or ``,`` is dropped. The host
    must be a plain domain name; no user info, no port, no spaces."""
    text = str(value or "").strip().rstrip(";,").strip()
    if not text:
        return None
    if " " in text or not _URL_CHARS.fullmatch(text):
        text = text.split()[0] if text.split() else ""
        if not text or not _URL_CHARS.fullmatch(text):
            return None
    lowered = text.lower()
    if lowered.startswith("http://"):
        text = "https://" + text[len("http://") :]
    elif not lowered.startswith("https://"):
        if not _BARE_HOST_START.match(text):
            return None
        text = "https://" + text
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.username or parts.password or port is not None or not _HOST.fullmatch(host):
        return None
    if len(text) > 500:
        return None
    rest = text[len("https://") + len(parts.netloc) :]
    return f"https://{host}{rest}"


def url_domain(url: str | None) -> str | None:
    if not url:
        return None
    host = (urlsplit(url).hostname or "").lower()
    host = host.removeprefix("www.")
    return host or None


def slug(key: str) -> str:
    """A catalog id from an upstream key: lower case, letters, digits and dashes."""
    text = _SLUG_BAD.sub("-", key.lower()).strip("-")
    text = re.sub(r"-{2,}", "-", text)
    return text[:63].rstrip("-") or "broker"


def states_of(only: Any) -> list[str] | None:
    """Upstream ``only`` as state codes: [] for every state, None when no US place is
    named (the entry is not for anyone in the US)."""
    if not only:
        return []
    if isinstance(only, str):
        only = [only]
    codes: set[str] = set()
    for place in only:
        place = str(place).strip().lower()
        if place == US_OTHER:
            codes |= OTHER_STATES
        elif place in US_PLACES:
            codes.add(US_PLACES[place])
    if not codes:
        return None
    if codes >= ALL_STATES:
        return []
    return sorted(codes)


def role_score(address: str, domain: str) -> tuple[int, int, int]:
    """How good ``address`` is as a request address for a broker on ``domain``: a role
    mailbox, on the broker's own domain, and not another department's."""
    local, _, host = address.partition("@")
    own = host == domain or host.endswith("." + domain) or registrable(host) == domain
    return (
        int(bool(_ROLE.search(local))),
        int(own),
        int(not _OTHER_DEPT.search(local)),
    )


def choose_email(candidates: list[tuple[str, str]], domain: str) -> str | None:
    """One address out of ``candidates`` ((upstream prefix, address), the company's own
    entry first): a role address on the broker's own domain beats a personal-looking
    one; then Oregon's opt-out address (the one a registry asks for as the place to send
    an opt-out, upstream's ``designated``); then the first listed."""
    best: tuple[tuple[int, ...], str] | None = None
    for order, (prefix, address) in enumerate(candidates):
        score = (*role_score(address, domain), int(prefix == "or"), -order)
        if best is None or score > best[0]:
            best = (score, address)
    return best[1] if best else None


@dataclass
class _Entry:
    key: str
    prefix: str
    name: str
    source: str
    email: str | None
    website_domain: str | None
    rights_url: str | None
    delete_url: str | None
    states: list[str]
    email_domain_value: str | None = None

    @property
    def domain(self) -> str | None:
        """The broker's own registrable domain: its website's, else its pages', else its
        email's; never a domain many companies share."""
        for d in (
            self.website_domain,
            url_domain(self.delete_url),
            url_domain(self.rights_url),
            self.email_domain_value,
        ):
            if d and registrable(d) not in SHARED_DOMAINS:
                return registrable(d)
        return None


@dataclass
class ImportResult:
    brokers: list[dict[str, Any]]
    credit: str
    counts: dict[str, int] = field(default_factory=dict)


def _prefix(key: str) -> str:
    return key.split("-", 1)[0]


def _order(key: str) -> tuple[int, str]:
    p = _prefix(key)
    return (PREFIXES.index(p) if p in PREFIXES else len(PREFIXES), key)


class _Groups:
    """Union-find over upstream keys."""

    def __init__(self, keys: list[str]) -> None:
        self.parent = {k: k for k in keys}

    def find(self, k: str) -> str:
        while self.parent[k] != k:
            self.parent[k] = self.parent[self.parent[k]]
            k = self.parent[k]
        return k

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        # The root is the entry upstream would keep: the earliest source, then key.
        if _order(rb) < _order(ra):
            ra, rb = rb, ra
        self.parent[rb] = ra


def _corrections(more: dict[str, Any] | None) -> tuple[set[str], set[str], dict, dict]:
    more = more or {}
    dead = {str(a).strip().lower() for a in (more.get("dead") or {})}
    left: set[str] = set()
    for key, entry in (more.get("left_out") or {}).items():
        left.add(str(key))
        if isinstance(entry, dict):
            left |= {str(x) for x in entry.get("also") or ()}
    found = more.get("found") or {}
    same = more.get("same") or {}
    if not isinstance(found, dict) or not isinstance(same, dict):
        raise ImportError_("more_brokers.json: 'found' and 'same' must be mappings")
    return dead, left, found, same


def build_registry(
    brokers_doc: dict[str, Any], more_doc: dict[str, Any] | None = None
) -> ImportResult:
    """The registry brokers from upstream's ``brokers.json`` (and corrections from
    ``more_brokers.json``), as catalog entries (plain dicts, sorted by id)."""
    if not isinstance(brokers_doc, dict) or not isinstance(brokers_doc.get("brokers"), dict):
        raise ImportError_("brokers.json: expected an object with a 'brokers' mapping")
    raw: dict[str, Any] = brokers_doc["brokers"]
    dead, left, found, same = _corrections(more_doc)
    counts = {"upstream": len(raw)}

    entries: dict[str, _Entry] = {}
    same_as: dict[str, str] = {}
    dropped_with_canonical: set[str] = set()
    for key, value in raw.items():
        key = str(key)
        prefix = _prefix(key)
        if not isinstance(value, dict) or prefix not in PREFIXES:
            counts["dropped_not_a_registry_broker"] = (
                counts.get("dropped_not_a_registry_broker", 0) + 1
            )
            continue
        if key in left:
            counts["dropped_left_out"] = counts.get("dropped_left_out", 0) + 1
            continue
        if value.get("business") is True:
            counts["dropped_business"] = counts.get("dropped_business", 0) + 1
            continue
        states = states_of(value.get("only"))
        if states is None:
            counts["dropped_outside_us"] = counts.get("dropped_outside_us", 0) + 1
            continue
        name = printable(value.get("name"))
        if not name:
            continue
        email = clean_email(value.get("email"))
        if email is not None and email in dead:
            email = None
        website = https_url(value.get("website"))
        entries[key] = _Entry(
            key=key,
            prefix=prefix,
            name=name,
            source=printable(value.get("source"), 80),
            email=email,
            website_domain=url_domain(website),
            rights_url=https_url(value.get("rights_url")),
            delete_url=https_url(value.get("delete_url")),
            states=states,
            email_domain_value=email_domain(email) if email else None,
        )
        target = str(value.get("same_as") or "")
        alias = same.get(key)
        if not target and isinstance(alias, dict) and alias.get("as"):
            target = str(alias["as"])
        if target and target != key:
            same_as[key] = target
            if target in left:
                dropped_with_canonical.add(key)

    for key in dropped_with_canonical:
        # Upstream keeps a company's later registrations only under its first one: when
        # that one is left out, so are they.
        entries.pop(key, None)
        counts["dropped_left_out"] = counts.get("dropped_left_out", 0) + 1

    groups = _Groups(list(entries))
    for key, target in same_as.items():
        if key in entries and target in entries:
            groups.union(key, target)
    by_domain: dict[str, str] = {}
    for key in sorted(entries, key=_order):
        domain = entries[key].domain
        if domain is None:
            continue
        if domain in by_domain:
            groups.union(by_domain[domain], key)
        else:
            by_domain[domain] = key

    members: dict[str, list[_Entry]] = {}
    for key in sorted(entries, key=_order):
        members.setdefault(groups.find(key), []).append(entries[key])

    out: list[dict[str, Any]] = []
    for root, group in members.items():
        head = group[0]
        domain = next((e.domain for e in group if e.domain), None)
        if domain is None:
            counts["dropped_no_domain"] = counts.get("dropped_no_domain", 0) + 1
            continue
        candidates = [(e.prefix, e.email) for e in group if e.email]
        email = choose_email(candidates, domain)
        page = next(
            (u for e in group for u in (e.delete_url, e.rights_url) if u),
            None,
        )
        fix = found.get(root)
        if isinstance(fix, dict):
            email, page = _apply_found(fix, email, page, domain, dead)
        if email is None and page is None:
            counts["dropped_no_channel"] = counts.get("dropped_no_channel", 0) + 1
            continue
        states: list[str] = []
        if all(e.states for e in group):
            states = sorted({s for e in group for s in e.states})
            if set(states) >= ALL_STATES:
                states = []
        sources = sorted({e.source for e in group if e.source})
        entry: dict[str, Any] = {
            "id": slug(root),
            "name": head.name,
            "domain": domain,
            "kind": "registered_broker",
        }
        if email:
            entry["privacy_email"] = email
        if page:
            entry["opt_out_url"] = page
        if states:
            entry["states"] = states
        if sources:
            entry["source"] = "; ".join(sources)
        out.append(entry)

    ids = [b["id"] for b in out]
    if len(ids) != len(set(ids)):
        raise ImportError_("two upstream keys give the same catalog id")
    out.sort(key=lambda b: b["id"])
    counts["brokers"] = len(out)
    counts["with_email"] = sum(1 for b in out if b.get("privacy_email"))
    credit_lines = [
        " ".join(line.split()) for line in str(brokers_doc.get("credit") or "").splitlines()
    ]
    credit = "\n".join(printable(line, 500) for line in credit_lines if line.strip())
    return ImportResult(out, credit, counts)


def _apply_found(
    fix: dict[str, Any], email: str | None, page: str | None, domain: str, dead: set[str]
) -> tuple[str | None, str | None]:
    """Upstream's ``found`` correction for one company: an address or page read on its
    own pages, used when the registries leave none (or ``preferred`` says it wins);
    ``preferred_page`` changes only the page, and only on the company's own domain."""
    new_email = clean_email(fix.get("email"))
    if new_email in dead:
        new_email = None
    new_page = https_url(fix.get("rights_url"))
    if fix.get("preferred_page") is True:
        if new_page and registrable(url_domain(new_page) or "") == registrable(domain):
            page = new_page
        return email, page
    if (email is None or fix.get("preferred") is True) and (new_email or new_page):
        if new_email or fix.get("preferred") is True:
            email = new_email
        if new_page:
            page = new_page
    return email, page


def render_yaml(result: ImportResult, commit: str) -> str:
    """The registry catalog file: a header with the source and credit, one flow-style
    mapping per broker."""
    header = [
        "# GENERATED by `dbr catalog import`. Do not edit by hand; re-run the importer.",
        "#",
        "# Registry brokers ported from f-ck_data_brokers",
        f"#   {UPSTREAM_REPO}",
        f"#   commit {commit}",
        f"#   License: {UPSTREAM_LICENSE}. {UPSTREAM_COPYRIGHT}.",
        "#   Full notice: THIRD_PARTY_NOTICES.md",
        "#",
        "# Upstream credit for its sources:",
        *[f"#   {line}" for line in result.credit.splitlines()],
        "#",
        "# Public business contact data only (names, domains, privacy addresses and request",
        "# pages, as the registries and the companies publish them). `states` lists the US",
        "# states a broker holds data on; no `states` means every state.",
        f"# Brokers: {result.counts.get('brokers', 0)} "
        f"({result.counts.get('with_email', 0)} with a privacy email).",
    ]
    lines = [*header, "brokers:"]
    for broker in result.brokers:
        dumped = yaml.safe_dump(
            broker, default_flow_style=True, sort_keys=False, allow_unicode=True, width=10**6
        ).strip()
        lines.append(f"  - {dumped}")
    return "\n".join(lines) + "\n"


def import_catalog(
    brokers_file: Path, more_file: Path | None, out_file: Path, commit: str
) -> ImportResult:
    """Read the upstream files, write the registry catalog to ``out_file``."""
    if not _COMMIT.fullmatch(commit):
        raise ImportError_("--upstream-commit must be a git commit hash (7 to 40 hex)")
    brokers_doc = json.loads(brokers_file.read_text(encoding="utf-8"))
    more_doc = json.loads(more_file.read_text(encoding="utf-8")) if more_file else None
    if more_doc is not None and not isinstance(more_doc, dict):
        raise ImportError_("more_brokers.json: expected an object")
    result = build_registry(brokers_doc, more_doc)
    text = render_yaml(result, commit)
    # Round-trip check: the file loads as the catalog reads it.
    from dbr.catalog import parse_catalog

    parse_catalog(text)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(text, encoding="utf-8")
    return result
