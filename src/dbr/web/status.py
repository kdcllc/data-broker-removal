"""What the web UI shows, read from the evidence log. Ids, statuses and counts only.

The evidence log (``dbr.evidence``) is append-only, one JSON line per step, so file
order is time order. Inbox lines carry no person: a reply is tied to a person through
its ``ref`` (the first ten characters of a listing key), matched against the
household's own ``outbox`` lines for the same broker.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dbr.models import LinkStatus, ReplyKind

CYCLE_STEPS = frozenset({"search", "scout", "match", "outbox", "consent"})
INBOX_STEPS = frozenset({"inbox", "inbox_dropped", "inbox_reset", "inbox_skipped"})
SEARCH_PROBLEMS = frozenset({"blocked", "no_flow", "error"})
# Replies that move a request on. Auto replies, unknown and suspicious mail do not.
REPLY_STATES = frozenset(
    {
        str(ReplyKind.CONFIRMED),
        str(ReplyKind.UNVERIFIED_CONFIRMED),
        str(ReplyKind.NEEDS_INFO),
        str(ReplyKind.NEEDS_CONFIRMATION),
        str(ReplyKind.REJECTED),
    }
)
# The only fields the History page shows: ids, statuses and counts. Anything else in a
# line is left out, whatever it is.
HISTORY_FIELDS = (
    "cycle_id",
    "person_id",
    "broker_id",
    "listing_key",
    "message_key",
    "ref",
    "status",
    "kind",
    "link_status",
    "decision",
    "decided_by",
    "score",
    "count",
    "channel",
    "legal_basis",
    "uid",
    "pending",
    "failures",
    "broker_ids",
)
PAGE_SIZE = 50


def read_evidence(path: Path, household_id: str) -> tuple[list[dict[str, Any]], int]:
    """The household's evidence lines, oldest first, and how many lines were unreadable."""
    if not path.exists():
        return [], 0
    lines: list[dict[str, Any]] = []
    bad = 0
    with path.open(encoding="utf-8") as fh:
        for text in fh:
            if not text.strip():
                continue
            try:
                line = json.loads(text)
            except ValueError:
                bad += 1
                continue
            if isinstance(line, dict) and line.get("household_id") == household_id:
                lines.append(line)
    return lines, bad


def _outbox_state(status: str, reason: str) -> str:
    if status == "sent":
        return "sent"
    if status == "held":
        # Held by the send gate, or written and waiting for a channel to carry it.
        return "held" if reason == "sending is off" else "requested"
    return status or "requested"  # skipped, failed, deferred (held back for a later day)


@dataclass
class PersonCounts:
    listings_found: int = 0
    requests_written: int = 0
    sent: int = 0
    confirmed: int = 0
    waiting: int = 0
    blocked_skipped: int = 0


@dataclass
class InboxCounts:
    kinds: Counter[str] = field(default_factory=Counter)
    links: Counter[str] = field(default_factory=Counter)

    @property
    def total(self) -> int:
        return sum(self.kinds.values())


@dataclass
class Status:
    """Everything the pages need, computed in one pass over the evidence log."""

    people: dict[str, PersonCounts]
    cells: dict[tuple[str, str], str]  # (person id, broker id) -> latest status
    inbox: dict[str, InboxCounts]  # broker id ("" for mail from no catalog broker)
    last_cycle_at: str | None
    last_inbox_at: str | None
    unreadable_lines: int


def build_status(lines: list[dict[str, Any]], unreadable: int = 0) -> Status:
    listings: dict[str, set[str]] = defaultdict(set)
    requests: dict[str, set[str]] = defaultdict(set)
    sent: dict[str, set[str]] = defaultdict(set)
    request_state: dict[str, tuple[str, str]] = {}  # listing key -> (person, outbox state)
    reply_state: dict[str, str] = {}  # listing key -> latest reply kind
    by_ref: dict[tuple[str, str], tuple[str, str]] = {}  # (broker, ref) -> (person, key)
    last_search: dict[tuple[str, str], str] = {}
    cell_request: dict[tuple[str, str], str] = {}
    inbox_latest: dict[str, dict[str, Any]] = {}  # message key -> latest inbox line
    last_cycle: str | None = None
    last_inbox: str | None = None

    for line in lines:
        step = str(line.get("step") or "")
        at = str(line.get("at") or "") or None
        person = str(line.get("person_id") or "")
        broker = str(line.get("broker_id") or "")
        if step in CYCLE_STEPS and at:
            last_cycle = max(last_cycle or at, at)
        if step in INBOX_STEPS and at:
            last_inbox = max(last_inbox or at, at)
        if step == "search" and person and broker:
            last_search[(person, broker)] = str(line.get("status") or "")
        elif step == "scout" and person and line.get("listing_key"):
            listings[person].add(str(line["listing_key"]))
        elif step == "outbox" and person and broker and line.get("listing_key"):
            key = str(line["listing_key"])
            state = _outbox_state(str(line.get("status") or ""), str(line.get("status_reason")))
            requests[person].add(key)
            if state == "sent":
                sent[person].add(key)
            elif key in sent[person]:
                # A request once sent stays sent: a later cycle's line for it (the
                # outbox's "already sent within 45 days") does not undo that.
                state = "sent"
            request_state[key] = (person, state)
            by_ref[(broker, key[:10].lower())] = (person, key)
            cell_request[(person, broker)] = state
        elif step == "inbox":
            message = str(line.get("message_key") or "")
            if message:
                inbox_latest[message] = line
            kind = str(line.get("kind") or "")
            ref = str(line.get("ref") or "").lower()
            target = by_ref.get((broker, ref)) if ref else None
            if target is not None and kind in REPLY_STATES:
                person_id, key = target
                reply_state[key] = kind
                cell_request[(person_id, broker)] = kind

    people: dict[str, PersonCounts] = defaultdict(PersonCounts)
    for person, keys in listings.items():
        people[person].listings_found = len(keys)
    for person, keys in requests.items():
        counts = people[person]
        counts.requests_written = len(keys)
        counts.sent = len(sent[person])
        confirmed = {k for k in keys if reply_state.get(k) == str(ReplyKind.CONFIRMED)}
        closed = confirmed | {k for k in keys if reply_state.get(k) == str(ReplyKind.REJECTED)}
        failed = {k for k in keys if request_state[k][1] in {"skipped", "failed"}}
        counts.confirmed = len(confirmed)
        counts.waiting = len(keys - closed - failed)
        counts.blocked_skipped += len(failed - closed)
    for (person, _broker), status in last_search.items():
        if status in SEARCH_PROBLEMS:
            people[person].blocked_skipped += 1

    cells: dict[tuple[str, str], str] = dict(last_search)
    cells.update(cell_request)  # a request's state outranks a later re-scan of the page

    inbox: dict[str, InboxCounts] = defaultdict(InboxCounts)
    for line in inbox_latest.values():
        counts = inbox[str(line.get("broker_id") or "")]
        counts.kinds[str(line.get("kind") or str(ReplyKind.UNKNOWN))] += 1
        if line.get("link_status"):
            counts.links[str(line["link_status"])] += 1

    return Status(
        people=dict(people),
        cells=cells,
        inbox=dict(inbox),
        last_cycle_at=last_cycle,
        last_inbox_at=last_inbox,
        unreadable_lines=unreadable,
    )


REPLY_KINDS = [str(k) for k in ReplyKind]
LINK_STATUSES = [str(s) for s in LinkStatus]


def history_rows(lines: list[dict[str, Any]], page: int) -> tuple[list[dict[str, Any]], int]:
    """One page of the log, newest first, whitelisted fields only. Returns (rows, pages)."""
    pages = max(1, -(-len(lines) // PAGE_SIZE))
    page = min(max(1, page), pages)
    newest = list(reversed(lines))[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    rows = []
    for line in newest:
        fields = {k: line[k] for k in HISTORY_FIELDS if line.get(k) not in (None, "")}
        rows.append({"at": str(line.get("at") or ""), "step": str(line.get("step")), **fields})
    return rows, pages
