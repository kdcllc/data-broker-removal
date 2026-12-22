#!/usr/bin/env python3
"""Turn upstream's ``brokers.json`` into the bundled US broker registry.

Offline and repeatable: reads one local file (never the network) and writes one YAML file;
the same input gives byte-identical output. Standard library plus PyYAML only. The upstream
data is treated as data: only role mailboxes and https pages on the broker's own domain
are kept, nothing is guessed. The seed brokers in ``brokers.yaml`` are left out of the
output; the channels found for them are printed so they can be written there by hand.

    python scripts/import_brokers.py --source brokers.json [--out us_registry.yaml]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "src" / "dbr" / "catalog" / "us_registry.yaml"
DEFAULT_SEEDS = ROOT / "src" / "dbr" / "catalog" / "brokers.yaml"

UPSTREAM = "gary23w/f-ck_data_brokers (MIT), data/brokers.json"
UPSTREAM_COMMIT = "26930d3a5a6e4f106cdb40789b8dee218d26d287"
REGISTRIES = "California (CPPA), Oregon (DFR), Texas (SOS)"

# Curated: people-search companies, and the largest registered brokers. Each list holds only
# domains present in the pinned source (``missing_curated`` reports any that are not). Sites
# that share a company with a seed (anywho, thatsthem, ussearch, peoplelooker ...) are covered
# by the seed's entry and are not listed.
PEOPLE_SEARCH_DOMAINS = frozenset(
    {
        "beenverified.com",
        "checkpeople.com",
        "familytreenow.com",
        "fastpeoplesearch.com",
        "infotracer.com",
        "instantcheckmate.com",
        "intelius.com",
        "mylife.com",
        "nuwber.com",
        "peekyou.com",
        "peoplefinders.com",
        "spokeo.com",
        "truepeoplesearch.com",
        "truthfinder.com",
        "whitepages.com",
    }
)
LARGEST_DOMAINS = frozenset(
    {
        "acxiom.com",
        "dnb.com",
        "epsilon.com",
        "equifax.com",
        "experian.com",
        "lexisnexis.com",
        "liveramp.com",
        "risk.lexisnexis.com",
        "nielsen.com",
        "thomsonreuters.com",
        "transunion.com",
        "zoominfo.com",
    }
)

# Hosts that are never a broker's website, domain, merge key or page: privacy-portal vendors
# (one host serves many companies) and shared hosts of individuals' own pages.
PORTAL_HOSTS = frozenset({"onetrust.com", "trustsuperset.com", "dporganizer.com"})
SHARED_PERSONAL_HOSTS = frozenset({"agents.farmers.com"})  # each page is one agent's, by name
EXCLUDED_HOSTS = PORTAL_HOSTS | SHARED_PERSONAL_HOSTS
# Query parameters a page needs to open (peopledatalabs: ?name=privacy-policy); all others go.
KEEP_QUERY_PARAMS = frozenset({"name"})
# Mailbox hosts known to be a typo of the company's own domain upstream (intentsify.io).
BAD_MAIL_HOSTS = frozenset({"intentisfy.io"})
# Hosts under a seed's domain that belong to a different company: they get their own entry.
SEPARATE_FROM_SEED = frozenset({"risk.lexisnexis.com"})
# Shown instead of a subsidiary's legal name for the people-search and largest tiers.
DISPLAY_NAMES = {
    "checkpeople.com": "CheckPeople", "familytreenow.com": "FamilyTreeNow",
    "instantcheckmate.com": "Instant Checkmate", "nuwber.com": "Nuwber",
    "peekyou.com": "PeekYou", "peoplefinders.com": "PeopleFinders",
    "truthfinder.com": "TruthFinder", "dnb.com": "Dun & Bradstreet",
    "epsilon.com": "Epsilon", "equifax.com": "Equifax", "experian.com": "Experian",
    "liveramp.com": "LiveRamp", "nielsen.com": "Nielsen",
    "risk.lexisnexis.com": "LexisNexis Risk Solutions",
    "thomsonreuters.com": "Thomson Reuters", "transunion.com": "TransUnion",
    "zoominfo.com": "ZoomInfo",
}  # fmt: skip

FREE_MAIL = frozenset(
    {
        "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "rocketmail.com",
        "hotmail.com", "outlook.com", "live.com", "msn.com", "aol.com", "icloud.com",
        "me.com", "mac.com", "proton.me", "protonmail.com", "pm.me", "gmx.com", "gmx.net",
        "mail.com", "yandex.com", "zoho.com", "comcast.net", "att.net", "sbcglobal.net",
        "verizon.net", "bellsouth.net", "cox.net", "earthlink.net", "charter.net",
        "optonline.net", "hotmail.co.uk", "yahoo.co.uk", "qq.com", "163.com", "126.com",
    }
)  # fmt: skip

# Role mailboxes. A local part is split on . _ - and every part must be made of these words;
# at least one must be a role word. Rank: 0 privacy-like, 1 legal, 2 general.
_ROLE_WORDS = {
    0: [
        "privacy", "dpo", "dataprotection", "optout", "ccpa", "cpra", "dsar", "gdpr",
        "datarequests?", "datasubjectrequests?", "dsr", "donotsell", "remove", "removals?",
        "consumer",
    ],
    1: ["legal", "compliance"],
    2: [
        "support", "info", "contact(?:us)?", "customercare", "customerservices?",
        "customersupport", "help(?:desk)?",
    ],
}  # fmt: skip
_MODIFIERS = [
    "team", "office", "officer", "requests?", "inquiries", "inquiry", "rights", "policy",
    "notices?", "department", "dept", "desk", "center", "centre", "us", "usa", "ca",
    "california", "data", "mailbox", "questions", "general", "documents", "services?",
    "operations", "ops", "group", "inbox", "online", "web", "mail", "email", "choices",
    "choice", "care", "ask", "member", "members", "americas", "enquiries",
]  # fmt: skip
_ALL_WORDS = "|".join(
    sorted([w for ws in _ROLE_WORDS.values() for w in ws] + _MODIFIERS, key=len, reverse=True)
)
_TOKEN_RE = re.compile(rf"(?:{_ALL_WORDS})+")
_RANK_RES = {r: re.compile("|".join(ws)) for r, ws in _ROLE_WORDS.items()}

_HOST_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$"
)
_LOCAL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SLUG_JUNK = re.compile(r"[^a-z0-9-]+")


def role_rank(local: str) -> int | None:
    """0 privacy-like, 1 legal, 2 general; None when the local part is not a role name."""
    if not _LOCAL_RE.fullmatch(local):
        return None
    ranks: list[int] = []
    local = re.sub(r"opt[._-]out", "optout", local)
    for token in re.split(r"[._-]+", local):
        if not token or not _TOKEN_RE.fullmatch(token):
            return None
        for rank, rx in _RANK_RES.items():
            if rx.search(token):
                ranks.append(rank)
    return min(ranks) if ranks else None


def under(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def clean_host(raw: str) -> str | None:
    text = raw.strip().strip("\"'<>()[]").lower()
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", text)
    host = re.split(r"[/?#\s]", text, maxsplit=1)[0].split("@")[-1].split(":")[0].strip(".;,")
    host = host.removeprefix("www.")
    return host if _HOST_RE.fullmatch(host) else None


def excluded(host: str) -> bool:
    return any(under(host, x) for x in EXCLUDED_HOSTS)


def websites(raw: str) -> list[str]:
    hosts: list[str] = []
    for part in re.split(r"[;,\s]+", raw or ""):
        host = clean_host(part) if part else None
        if host and not excluded(host) and host not in hosts:
            hosts.append(host)
    return hosts


def split_emails(raw: str) -> list[str]:
    out = []
    for part in re.split(r"[;,\s]+", raw or ""):
        part = part.strip().strip("<>\"'()[].").lower().removeprefix("mailto:")
        if part and part not in out:
            out.append(part)
    return out


def classify_email(addr: str) -> tuple[str, int] | None:
    """(address, rank) when a role mailbox at a company host; None when it must be dropped."""
    local, _, host = addr.partition("@")
    if (
        not host
        or "@" in host
        or not _HOST_RE.fullmatch(host)
        or host in FREE_MAIL
        or host in BAD_MAIL_HOSTS
    ):
        return None
    rank = role_rank(local)
    return None if rank is None else (addr, rank)


def clean_url(raw: str, domain: str) -> str | None:
    """An https page whose host is the broker's domain or under it; else None."""
    first = re.split(r"[;\s,]+", (raw or "").strip().strip("\"'<>()[]"), maxsplit=1)[0]
    first = first.rstrip(";,.)'\"")
    if not first.lower().startswith("https://") or len(first) > 300:
        return None
    if any(ord(c) < 33 or ord(c) > 126 for c in first):
        return None
    parts = urlsplit(first)
    try:
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if parts.username or parts.password or port not in (None, 443) or not _HOST_RE.fullmatch(host):
        return None
    if not under(host.removeprefix("www."), domain) or excluded(host):
        return None
    # Fragments and tracking or preview parameters are never needed to open the page.
    keys = {k for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    query = parts.query if keys and keys <= KEEP_QUERY_PARAMS else ""
    return urlunsplit(parts._replace(query=query, fragment=""))


@dataclass
class Cand:
    """One upstream company: a ``same_as`` group of source entries."""

    ids: list[str]
    name: str
    hosts: list[str]  # every valid website of every member, primary member's first
    domain: str | None
    emails: dict[str, int] = field(default_factory=dict)  # role mailbox -> rank
    pages: list[str] = field(default_factory=list)  # raw page candidates, primary's first

    def mail_hosts(self) -> set[str]:
        """Hosts of its role mailboxes that are not its own domain or under it."""
        assert self.domain
        return {a.split("@")[1] for a in self.emails if not under(a.split("@")[1], self.domain)}


def us_entry(e: dict) -> bool:
    only = e.get("only")
    return (not only or "california" in only) and not str(e.get("source", "")).startswith(
        "platform"
    )


def build_cands(brokers: dict[str, dict], stats: Counter) -> list[Cand]:
    us = {k: e for k, e in brokers.items() if us_entry(e)}
    parent = {k: k for k in us}

    def find(k: str) -> str:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for k, e in us.items():
        t = e.get("same_as")
        if t in us:
            parent[find(k)] = find(t)
    groups: dict[str, list[str]] = {}
    for k in us:
        groups.setdefault(find(k), []).append(k)

    rejected: set[str] = set()
    cands = []
    for ids in sorted(groups.values(), key=min):
        ids.sort()
        hosts: list[str] = []
        emails: dict[str, int] = {}
        pages: list[str] = []
        for k in ids:
            e = us[k]
            for part in re.split(r"[;,\s]+", e.get("website", "") or ""):
                h = clean_host(part) if part else None
                if h and excluded(h):
                    stats["excluded_hosts"] += 1
            for h in websites(e.get("website", "")):
                if h not in hosts:
                    hosts.append(h)
            for addr in split_emails(e.get("email", "")):
                got = classify_email(addr)
                if got:
                    emails[got[0]] = got[1]
                else:
                    rejected.add(addr)
            for raw in (e.get("delete_url", ""), e.get("rights_url", "")):
                first = re.split(r"[;\s,]+", (raw or "").strip(), maxsplit=1)[0]
                if first.lower().startswith("https://") and excluded(
                    (urlsplit(first).hostname or "").lower()
                ):
                    stats["excluded_hosts"] += 1
                pages.append(raw)
        primary = next((k for k in ids if websites(us[k].get("website", ""))), ids[0])
        primary_hosts = websites(us[primary].get("website", ""))
        name = " ".join(str(us[primary].get("name", "")).split())
        if primary_hosts:
            domain = primary_hosts[0]
        elif emails:  # only portal sites: the role mailbox's host stands in
            domain = min(emails, key=lambda a: (emails[a], a)).split("@")[1]
            hosts.append(domain)
            stats["domain_from_mailbox"] += 1
        else:
            domain = None
        cands.append(Cand(ids, name, hosts, domain, emails, pages))
    stats["emails_dropped"] = len(rejected)
    stats["us_entries"] = len(us)
    return cands


def best_email(emails: dict[str, int], domain: str) -> str | None:
    if not emails:
        return None
    return min(
        emails,
        key=lambda a: (
            emails[a],
            not under(a.split("@")[1], domain),
            len(a.split("@")[0]),
            a,
        ),
    )


def best_page(pages: list[str], domain: str) -> str | None:
    for raw in pages:
        url = clean_url(raw, domain)
        if url:
            return url
    return None


def channels_for(cands: list[Cand], domain: str) -> tuple[str | None, str | None]:
    """Mailbox and page found among ``cands`` for a broker at ``domain`` (a seed)."""
    emails: dict[str, int] = {}
    for c in cands:
        for a, r in c.emails.items():
            emails[a] = min(r, emails.get(a, r))
    pages = [p for c in cands for p in c.pages]
    return best_email(emails, domain), best_page(pages, domain)


def merge_pool(pool: list[Cand]) -> list[list[Cand]]:
    parent = list(range(len(pool)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        parent[find(i)] = find(j)

    by_key: dict[tuple[str, str], int] = {}
    by_domain: dict[str, int] = {}
    for i, c in enumerate(pool):
        assert c.domain
        keys = [("d", c.domain)] + [("m", a) for a in c.emails]
        keys += [("h", h) for h in c.mail_hosts()]
        for key in keys:
            if key in by_key:
                union(i, by_key[key])
            else:
                by_key[key] = i
        by_domain.setdefault(c.domain, i)
    for i, c in enumerate(pool):
        for host in c.mail_hosts():
            labels = host.split(".")
            for n in range(len(labels) - 1):  # the host itself, then each parent domain
                j = by_domain.get(".".join(labels[n:]))
                if j is not None:
                    union(i, j)
    clusters: dict[int, list[Cand]] = {}
    for i, c in enumerate(pool):
        clusters.setdefault(find(i), []).append(c)
    return [clusters[k] for k in sorted(clusters, key=lambda k: min(c.ids[0] for c in clusters[k]))]


def pick_primary(members: list[Cand]) -> Cand:
    """The member others point their mail at; else the first by id."""
    targeted = [c for c in members if any(
        under(h, c.domain or "") for o in members if o is not c for h in o.mail_hosts()
    )]  # fmt: skip
    pool = targeted or members
    return min(pool, key=lambda c: c.ids[0])


def slug_for(domain: str, used: set[str]) -> str:
    base = _SLUG_JUNK.sub("-", domain.replace(".", "-")).strip("-")[:63] or "broker"
    slug = base
    n = 2
    while slug in used:
        suffix = f"-{n}"
        slug = base[: 63 - len(suffix)] + suffix
        n += 1
    used.add(slug)
    return slug


def build(
    source: dict,
    seeds: list[dict],
    people_search: frozenset[str] = PEOPLE_SEARCH_DOMAINS,
    largest: frozenset[str] = LARGEST_DOMAINS,
) -> tuple[list[dict], dict[str, tuple[str | None, str | None]], Counter]:
    """(imported entries sorted by id, seed channels by id, counts)."""
    stats: Counter = Counter()
    cands = build_cands(source.get("brokers", {}), stats)
    seed_domains = {s["id"]: s["domain"] for s in seeds}
    seed_aliases = {s["id"]: list(s.get("aliases") or []) for s in seeds}
    used_ids = {s["id"] for s in seeds}

    stats["no_domain"] = sum(1 for c in cands if not c.domain)
    cands = [c for c in cands if c.domain]

    # A company that has a seed's site, or mails from a seed's domain, fills the seed.
    absorbed: dict[str, list[Cand]] = {sid: [] for sid in seed_domains}
    pool: list[Cand] = []
    for c in cands:
        owner = next(
            (
                sid
                for sid, d in seed_domains.items()
                if any(
                    under(h, x)
                    for x in (d, *seed_aliases[sid])
                    for h in c.hosts
                    if h not in SEPARATE_FROM_SEED
                )
                or any(under(a.split("@")[1], x) for x in (d, *seed_aliases[sid]) for a in c.emails)
            ),
            None,
        )
        (absorbed[owner] if owner else pool).append(c)
    seed_channels = {sid: channels_for(cs, seed_domains[sid]) for sid, cs in absorbed.items()}
    seed_mailboxes = {m for m, _ in seed_channels.values() if m}
    kept = []
    for c in pool:
        if seed_mailboxes & set(c.emails):
            stats["absorbed_by_seed_mailbox"] += 1
        else:
            kept.append(c)
    stats["absorbed_by_seed"] = len(cands) - len(kept)

    entries: list[dict] = []
    for members in merge_pool(kept):
        primary = pick_primary(members)
        domain = primary.domain
        assert domain
        emails: dict[str, int] = {}
        for c in members:
            for a, r in c.emails.items():
                emails[a] = min(r, emails.get(a, r))
        pages = list(primary.pages) + [p for c in members if c is not primary for p in c.pages]
        mailbox = best_email(emails, domain)
        page = best_page(pages, domain)
        if not mailbox and not page:
            stats["no_channel"] += 1
            continue
        if domain in people_search:
            kind, tier = "people_search", "people_search"
        elif domain in largest:
            kind, tier = "registered_broker", "largest"
        else:
            kind, tier = "registered_broker", "other"
        name = DISPLAY_NAMES.get(domain) if tier != "other" else None
        entry: dict = {"id": domain, "name": name or primary.name or domain, "domain": domain}
        entry["kind"] = kind
        if tier == "largest":
            entry["tier"] = "largest"
        if mailbox:
            entry["privacy_email"] = mailbox
            host = mailbox.split("@")[1]
            if not under(host, domain):
                entry["mail_domain"] = host
        if page:
            entry["opt_out_url"] = page
        if tier == "other":
            entry["default_off"] = True
        entries.append(entry)
        stats[f"tier_{tier}"] += 1
        stats["with_mailbox"] += bool(mailbox)
    entries.sort(key=lambda e: e["domain"])
    for e in entries:
        e["id"] = slug_for(e["domain"], used_ids)
    entries.sort(key=lambda e: e["id"])
    stats["imported"] = len(entries)
    return entries, seed_channels, stats


def missing_curated(source: dict) -> list[str]:
    """Curated domains that no upstream US entry lists as a website."""
    have: set[str] = set()
    for e in source.get("brokers", {}).values():
        if us_entry(e):
            have.update(websites(e.get("website", "")))
    return sorted((PEOPLE_SEARCH_DOMAINS | LARGEST_DOMAINS) - have)


def render(entries: list[dict], stats: Counter) -> str:
    head = [
        "# US broker registry, generated by scripts/import_brokers.py. Do not edit by hand.",
        f"# Source: {UPSTREAM}, commit {UPSTREAM_COMMIT}.",
        f"# Registries: {REGISTRIES}. Upstream is MIT licensed: see THIRD_PARTY_NOTICES.md.",
        "# Only role mailboxes (privacy, legal, support ...) and https pages on the broker's own",
        "# domain are kept; nothing is guessed. People-search sites and the largest registered",
        "# brokers are on; every other entry is default_off.",
        f"# US source entries read: {stats['us_entries']}.",
        f"# Imported: {stats['imported']} "
        f"(people_search {stats['tier_people_search']}, largest {stats['tier_largest']}, "
        f"other {stats['tier_other']}); with a role mailbox: {stats['with_mailbox']}.",
        f"# Email addresses dropped (not a role mailbox, or a free mail provider): "
        f"{stats['emails_dropped']}.",
        f"# Companies dropped: no valid domain {stats['no_domain']}; "
        f"neither a role mailbox nor an https page {stats['no_channel']}.",
        f"# Portal and shared-person hosts skipped as a website or page: "
        f"{stats['excluded_hosts']}; domain taken from the mailbox host: "
        f"{stats['domain_from_mailbox']}.",
        f"# Companies folded into a seed broker: {stats['absorbed_by_seed']}.",
        "brokers:",
    ]
    lines = []
    for e in entries:
        flow = yaml.safe_dump(
            e, default_flow_style=True, sort_keys=False, allow_unicode=True, width=10**6
        ).strip()
        lines.append(f"  - {flow}")
    return "\n".join(head + lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", required=True, type=Path, help="upstream brokers.json (local)")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--seeds", type=Path, default=DEFAULT_SEEDS)
    args = ap.parse_args(argv)
    source = json.loads(args.source.read_text("utf-8"))
    seeds = (yaml.safe_load(args.seeds.read_text("utf-8")) or {}).get("brokers", [])
    entries, seed_channels, stats = build(source, seeds)
    args.out.write_text(render(entries, stats), "utf-8")
    for sid in sorted(seed_channels):
        mailbox, page = seed_channels[sid]
        print(f"seed {sid}: privacy_email={mailbox} opt_out_url={page}")
    for d in missing_curated(source):
        print(f"curated domain not in source: {d}", file=sys.stderr)
    print(f"wrote {args.out}: {stats['imported']} brokers")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
