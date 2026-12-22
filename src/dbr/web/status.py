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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dbr.ledger import Ledger, LedgerError, MessageStatus, Thread, ThreadState
from dbr.models import FIRST_LETTERS, LetterKind, LinkStatus, ReplyKind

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
    "letter",
    "outcome",
    "law_state",
    "response_days",
    "detail",
    "verified",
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


# Where a request stands, from the request ledger: the keys of ``STATUS_LABELS``.
CLOSED_LABELS = {
    ThreadState.CONFIRMED: "confirmed",
    ThreadState.NO_RECORD: "no_record",
    ThreadState.NO_ANSWER: "no_answer",
    ThreadState.REFUSED: "refused",
    ThreadState.UNRESOLVED: "unresolved",
}
LEDGER_PROBLEM = (
    "The request ledger could not be read, so these pages show what the evidence log "
    "records and nothing from the ledger. Nothing is sent while the ledger cannot be read."
)


def thread_label(t: Thread) -> str:
    """The state of one request as the pages show it."""
    if t.state in CLOSED_LABELS:
        return CLOSED_LABELS[t.state]
    if t.state is ThreadState.SENT:
        for kind, label in (
            (LetterKind.FINAL_NOTICE, "final_notice_sent"),
            (LetterKind.REMINDER, "reminder_sent"),
        ):
            if any(
                m.kind is kind and m.epoch == t.epoch and m.status is MessageStatus.SENT
                for m in t.messages
            ):
                return label
        return "waiting_reply"
    return {
        ThreadState.QUEUED: "queued",
        ThreadState.SENDING: "sending",
        ThreadState.UNCERTAIN: "uncertain",
        ThreadState.FAILED: "failed",
    }[t.state]


def load_threads(data_dir: Path, household_id: str) -> tuple[list[Thread], str | None]:
    """The ledger's threads, or none and a plain notice when it cannot be read. Reads
    only: nothing is written, and the notice holds nothing from the file."""
    try:
        return Ledger(data_dir, household_id).threads(), None
    except (LedgerError, OSError, ValueError):
        return [], LEDGER_PROBLEM


def _activity(t: Thread) -> datetime:
    times = [x for x in (t.sent_at, t.closed_at, t.last_seen_at) if x is not None]
    times += [m.reserved_at for m in t.messages]
    return max(times, default=datetime.min.replace(tzinfo=UTC))


def _outbox_state(status: str, reason: str) -> str:
    if status == "sent":
        return "sent"
    if status == "held":
        # Held by the send gate, or written and waiting for a channel to carry it.
        return "held" if reason == "sending is off" else "requested"
    return status or "requested"  # skipped, failed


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
    ledger_problem: str | None = None


def build_status(
    lines: list[dict[str, Any]],
    unreadable: int = 0,
    threads: list[Thread] | None = None,
    ledger_problem: str | None = None,
) -> Status:
    """``threads`` are the request ledger's: where it has a request, its state is the one
    shown; the evidence log fills in the rest."""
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
            if str(line.get("letter") or str(LetterKind.LISTING)) not in {
                str(k) for k in FIRST_LETTERS
            }:
                continue  # a follow-up never changes the request's own state
            if request_state.get(key, ("", ""))[1] == "sent":
                continue  # a later held, failed or repeated line never undoes a sent request
            state = _outbox_state(str(line.get("status") or ""), str(line.get("status_reason")))
            requests[person].add(key)
            if state == "sent":
                sent[person].add(key)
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

    ledger_cells: dict[tuple[str, str], Thread] = {}
    for t in threads or []:
        went = t.state in CLOSED_LABELS or t.state is ThreadState.SENT
        requests[t.person_id].add(t.key)
        (sent[t.person_id].add if went else sent[t.person_id].discard)(t.key)
        request_state[t.key] = (
            t.person_id,
            "sent" if went else ("failed" if t.state is ThreadState.FAILED else "requested"),
        )
        if t.state is ThreadState.CONFIRMED:
            reply_state[t.key] = str(ReplyKind.CONFIRMED)
        elif t.state in CLOSED_LABELS:
            reply_state[t.key] = str(ReplyKind.REJECTED)  # closed without a removal
        else:
            reply_state.pop(t.key, None)
        pair = (t.person_id, t.broker_id)
        if pair not in ledger_cells or _activity(t) >= _activity(ledger_cells[pair]):
            ledger_cells[pair] = t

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
    for pair, t in ledger_cells.items():
        cells[pair] = thread_label(t)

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
        ledger_problem=ledger_problem,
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
