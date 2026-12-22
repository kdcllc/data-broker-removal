"""Command line: check the setup, or run one removal cycle for a household.

    dbr check --household ~/.local/share/dbr/household.yaml
    dbr run --household ~/.local/share/dbr/household.yaml   # one cycle of direct letters
    dbr letters --household ...                             # one letters pass (due letters)
    dbr inbox --household ...                               # read broker replies (IMAP)
    dbr inbox --household ... --mailbox-dir DIR             # read saved .eml files
    dbr scheduled --household ...                           # the 15-minute check (main job)
    dbr web --local                                         # the owner's web UI, loopback only

Output shows ids and counts, never names or contact details.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from dbr.agents.request import RequestAgent
from dbr.catalog import load_catalog
from dbr.config import Settings
from dbr.evidence import EvidenceLog
from dbr.followups import letters_pass
from dbr.gate import LiveGate, LiveSearchGate, SendGate, fingerprint_for, load_gate, search_gate
from dbr.household_settings import (
    REQUEST_TTL,
    HouseholdSettings,
    Schedule,
    SettingsError,
    Work,
    claim_work,
    default_off_ids,
    load_settings,
    record_finish,
)
from dbr.ledger import Ledger, LedgerError, MessageStatus, Thread, ThreadState
from dbr.locks import LockHeld, exclusive
from dbr.mail import MailError
from dbr.mail.smtp import from_settings as smtp_from_settings
from dbr.mail.vault import (
    KeyVaultSecretStore,
    MailVaultError,
    Side,
    load_mail_settings,
    store_for,
)
from dbr.models import (
    ActionStatus,
    Broker,
    Consent,
    CycleRequest,
    Household,
    LetterKind,
    MatchLabel,
    ReplyKind,
    inbox_counts,
)
from dbr.outbox import Outbox
from dbr.profiles import ProfileError, load_household
from dbr.search import SearchClient, SearchError
from dbr.search.match import broker_for_host, match_hit, queries_for
from dbr.search.tavily import TavilyClient
from dbr.sightings import SightingsError, SightingStore
from dbr.sightings import status as sighting_status
from dbr.workflow import build_workflow, clear_checkpoints, run_cycle


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dbr", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="check the household file, catalog and data directory")
    check.add_argument(
        "--household", type=Path, help="household YAML (default $DBR_HOUSEHOLD_FILE)"
    )
    check.add_argument(
        "--catalog", type=Path, help="broker catalog YAML (default $DBR_CATALOG_FILE, else bundled)"
    )
    check.add_argument(
        "--data-dir", type=Path, help="evidence and checkpoints (default $DBR_DATA_DIR)"
    )
    run = sub.add_parser("run", help="run one removal cycle")
    _cycle_arguments(run)
    scheduled = sub.add_parser(
        "scheduled",
        help="the main job's check: read the inbox and run a cycle when the schedule or "
        "a request from the web UI's Run page says so",
    )
    _cycle_arguments(scheduled)
    scheduled.add_argument(
        "--mailbox-dir",
        type=Path,
        help="read saved *.eml files from this directory instead of IMAP",
    )
    inbox = sub.add_parser("inbox", help="read broker replies in the alias mailbox")
    inbox.add_argument(
        "--household", type=Path, help="household YAML (default $DBR_HOUSEHOLD_FILE)"
    )
    inbox.add_argument(
        "--catalog", type=Path, help="broker catalog YAML (default $DBR_CATALOG_FILE, else bundled)"
    )
    inbox.add_argument(
        "--data-dir", type=Path, help="evidence and inbox state (default $DBR_DATA_DIR)"
    )
    inbox.add_argument(
        "--mailbox-dir",
        type=Path,
        help="read saved *.eml files from this directory instead of IMAP",
    )
    letters = sub.add_parser("letters", help="one letters pass: send the letters that are due")
    letters.add_argument(
        "--household", type=Path, help="household YAML (default $DBR_HOUSEHOLD_FILE)"
    )
    letters.add_argument(
        "--catalog", type=Path, help="broker catalog YAML (default $DBR_CATALOG_FILE, else bundled)"
    )
    letters.add_argument(
        "--data-dir", type=Path, help="evidence and request ledger (default $DBR_DATA_DIR)"
    )
    sightings = sub.add_parser(
        "sightings", help="listings seen by the search step: ids, labels and dates only"
    )
    sightings.add_argument(
        "--household", type=Path, help="household YAML (default $DBR_HOUSEHOLD_FILE)"
    )
    sightings.add_argument(
        "--data-dir", type=Path, help="where the sightings are kept (default $DBR_DATA_DIR)"
    )
    web = sub.add_parser(
        "web", help="the owner's web UI (needs the web extra: uv sync --extra web)"
    )
    web.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to bind (default 127.0.0.1; the container app passes 0.0.0.0)",
    )
    web.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    web.add_argument(
        "--local",
        action="store_true",
        help="no sign-in, loopback only (127.0.0.1, ::1 or localhost)",
    )
    return p


def _cycle_arguments(p: argparse.ArgumentParser) -> None:
    """The options of one cycle, shared by ``run`` and ``scheduled``."""
    p.add_argument("--household", type=Path, help="household YAML (default $DBR_HOUSEHOLD_FILE)")
    p.add_argument(
        "--catalog", type=Path, help="broker catalog YAML (default $DBR_CATALOG_FILE, else bundled)"
    )
    p.add_argument("--data-dir", type=Path, help="evidence and checkpoints (default $DBR_DATA_DIR)")


def _load(args: argparse.Namespace, settings: Settings) -> Household | None:
    household_file = args.household or settings.household_file
    if household_file is None:
        print("dbr: give --household or set DBR_HOUSEHOLD_FILE", file=sys.stderr)
        return None
    try:
        return load_household(household_file)
    except ValidationError as exc:
        # Never echo input values: they are personal data.
        for err in exc.errors():
            where = ".".join(str(x) for x in err["loc"])
            print(f"dbr: household file: {where}: {err['msg']}", file=sys.stderr)
    except ProfileError as exc:
        print(f"dbr: {exc}", file=sys.stderr)
    return None


def _household_settings(
    settings: Settings, data_dir: Path, household: Household, brokers: list[Broker]
) -> tuple[SendGate, HouseholdSettings | None]:
    """The send gate (both keys, and the letters' fingerprint) and the household's
    settings; see ``dbr.gate.load_gate``. Without readable settings the cycle uses the
    defaults (every broker, no own words)."""
    return load_gate(settings.sending_enabled, data_dir, household, brokers)


def _live_gate(
    settings: Settings,
    data_dir: Path,
    household: Household,
    brokers: list[Broker],
    stored: HouseholdSettings | None,
) -> LiveGate:
    """The gate the outbox and the link opener ask before each action: read again from
    the settings file and the environment, against the fingerprint of the letters this
    run composes (from ``stored``, read at its start)."""
    return LiveGate(
        azure=settings.sending_enabled,
        data_dir=data_dir,
        household_id=household.id,
        fingerprint=fingerprint_for(household, brokers, stored),
    )


def _off_ids(stored: HouseholdSettings | None, brokers: list[Broker]) -> set[str]:
    """The brokers that are off: the owner's choices and the default-off ones."""
    return stored.brokers_off(brokers) if stored else default_off_ids(brokers)


def _ledger_error(exc: LedgerError, *, may_have_sent: bool = False) -> int:
    """Exit 2. "Nothing was sent" only when no letter could have gone yet; a ledger that
    fails once letters may be on their way is rebuilt from the evidence log."""
    tail = (
        "letters may have been sent; the ledger will be rebuilt from the evidence log"
        if may_have_sent
        else "nothing was sent"
    )
    print(f"dbr: request ledger: {exc}; {tail}", file=sys.stderr)
    return 2


# The words the Brokers page uses for where a request stands (dbr.web.status, STATUS_LABELS);
# tests/test_cli.py keeps this copy equal to them.
_CLOSED_WORDS = {
    ThreadState.CONFIRMED: "confirmed",
    ThreadState.NO_RECORD: "no record",
    ThreadState.NO_ANSWER: "no answer",
    ThreadState.REFUSED: "refused",
    ThreadState.UNRESOLVED: "unresolved",
}
_OPEN_WORDS = {
    ThreadState.QUEUED: "queued",
    ThreadState.SENDING: "being sent",
    ThreadState.UNCERTAIN: "not certain it was sent",
    ThreadState.FAILED: "failed",
}


def _thread_word(t: Thread) -> str:
    """One request's state in the Brokers page's words."""
    if t.state in _CLOSED_WORDS:
        return _CLOSED_WORDS[t.state]
    if t.state is ThreadState.SENT:
        for kind, word in (
            (LetterKind.FINAL_NOTICE, "final notice sent"),
            (LetterKind.REMINDER, "reminder sent"),
        ):
            if any(
                m.kind is kind and m.epoch == t.epoch and m.status is MessageStatus.SENT
                for m in t.messages
            ):
                return word
        return "waiting for reply"
    return _OPEN_WORDS[t.state]


def _sending_line(gate: SendGate) -> str:
    return f"Sending: {gate.label}"


def _check(args: argparse.Namespace, settings: Settings) -> int:
    """Validate the setup without contacting any broker. Prints ids and counts only."""
    household = _load(args, settings)
    if household is None:
        return 2
    try:
        brokers = load_catalog(args.catalog or settings.catalog_file)
    except (OSError, ValueError) as exc:
        print(f"dbr: catalog: {type(exc).__name__}", file=sys.stderr)
        return 2
    data_dir = args.data_dir or settings.data_dir
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".dbr-write-check"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        print(f"dbr: data directory is not writable ({type(exc).__name__})", file=sys.stderr)
        return 2
    with_consent = sum(1 for m in household.members if m.may_act)
    print(f"household {household.id}: {len(household.members)} members, {with_consent} may act")
    gate, stored = _household_settings(settings, data_dir, household, brokers)
    off = _off_ids(stored, brokers)
    turned_off = sum(1 for b in brokers if b.id in off)
    print(
        f"catalog: {len(brokers)} brokers, {len(brokers) - turned_off} on, "
        f"{turned_off} off for this household"
    )
    try:
        threads = Ledger(data_dir, household.id).threads()
    except LedgerError as exc:
        print(f"dbr: request ledger: {exc}", file=sys.stderr)
        return 2
    by_state: dict[str, int] = {}
    for t in threads:
        word = _thread_word(t)
        by_state[word] = by_state.get(word, 0) + 1
    print(
        "open requests: "
        + (" · ".join(f"{k} {v}" for k, v in sorted(by_state.items())) if by_state else "none")
    )
    print("data directory: writable")
    print(_sending_line(gate))
    return 0


def _with_mail(settings: Settings, side: Side) -> tuple[Settings | None, str, int]:
    """One side of the mailbox settings, from the environment or the mail Key Vault.

    ``dbr run`` asks for ``smtp`` (only while sending is on) and ``dbr inbox`` for
    ``imap``: the inbox reads untrusted mail, so it never fetches the SMTP document.
    Returns (settings, source, 0), or (None, "", exit code) after printing why. A
    stored document that is not valid leaves the side unset, with a one-line note."""
    try:
        loaded, source, problem = load_mail_settings(
            settings, side, lambda: store_for(settings, os.environ.get("AZURE_CLIENT_ID"))
        )
    except ImportError as exc:
        print(
            f"dbr: mail vault unavailable ({exc.name or 'missing package'}). "
            "Install with: uv sync --extra azure",
            file=sys.stderr,
        )
        return None, "", 2
    except MailVaultError as exc:
        print(f"dbr: {exc}", file=sys.stderr)
        return None, "", 1
    if problem:
        # Names the secret and the error's class, never the content.
        print(f"dbr: mail settings: {problem}", file=sys.stderr)
    return loaded, source, 0


async def _run(args: argparse.Namespace, settings: Settings) -> int:
    household = _load(args, settings)
    if household is None:
        return 2
    data_dir = args.data_dir or settings.data_dir
    # One cycle at a time per household: `dbr run` by hand, a Run-page request and a
    # scheduled check share the checkpoints and the cycle's evidence, so a second cycle
    # steps aside instead of running alongside. Not waited for.
    try:
        with exclusive(cycle_lock_path(data_dir, household.id), wait=0, keep_fresh=True):
            return await _run_locked(args, settings, household)
    except LockHeld:
        print("run: another cycle is running for this household; nothing run")
        return 0


async def _run_locked(args: argparse.Namespace, settings: Settings, household: Household) -> int:
    try:
        brokers = load_catalog(args.catalog or settings.catalog_file)
    except (OSError, ValueError) as exc:
        print(f"dbr: catalog: {type(exc).__name__}", file=sys.stderr)
        return 2
    data_dir = args.data_dir or settings.data_dir
    gate, stored = _household_settings(settings, data_dir, household, brokers)
    for note in stored.notes if stored else []:
        print(f"dbr: settings: {note}", file=sys.stderr)
    if gate.on:
        # The SMTP settings are needed only to send: read them only with the gate on.
        loaded, _, code = await asyncio.to_thread(_with_mail, settings, "smtp")
        if loaded is None:
            return code
        settings = loaded
    elif settings.mail_vault_uri and not settings.smtp_host:
        print("dbr: sending is off: mail settings not read, no email transport", file=sys.stderr)
    evidence = EvidenceLog(data_dir, household.id)
    ledger = Ledger(data_dir, household.id)
    try:
        ledger.threads()  # an unreadable ledger stops the run before anything is queued
    except LedgerError as exc:
        return _ledger_error(exc)

    notes: list[str] = []
    checkpoints = data_dir / "checkpoints" / household.id
    # Checkpoints hold the household's personal data and nothing resumes from them:
    # any left by a killed run go now, and this cycle's go in the finally below,
    # whether the cycle finished or failed.
    clear_checkpoints(checkpoints)
    outbox = Outbox(
        # Both keys (the Azure switch and the household's own, for these
        # letters), read again before each send.
        gate=_live_gate(settings, data_dir, household, brokers, stored),
        evidence=evidence,
        # Given to the Outbox when configured; the send gate still decides.
        email=smtp_from_settings(settings, household),
        reply_to=household.contact_email,
        ledger=ledger,
    )
    workflow = build_workflow(
        requester=RequestAgent(stored.wording if stored else None),
        outbox=outbox,
        evidence=evidence,
        checkpoint_dir=checkpoints,
        ledger=ledger,
        notes=notes,
    )
    request = CycleRequest(
        household=household,
        brokers=brokers,
        disabled_brokers=sorted(_off_ids(stored, brokers)),
    )
    args.cycle_started = True  # from here on a letter may have gone out
    try:
        report = await run_cycle(workflow, request)
    except LedgerError as exc:
        return _ledger_error(exc, may_have_sent=True)
    finally:
        # A failed clear must not replace the cycle's own error (or its result).
        try:
            clear_checkpoints(checkpoints)
        except OSError as exc:
            print(f"dbr: could not clear checkpoints ({type(exc).__name__})", file=sys.stderr)
    print("\n".join(report.summary_lines()))
    if report.waiting:
        print(f"letters waiting for a later day: {report.waiting}")
    for note in notes:
        print(note)
    print(_sending_line(gate))
    return 1 if outbox.evidence_failed else 0


async def _letters(args: argparse.Namespace, settings: Settings) -> int:
    """One letters pass (``dbr letters``): the due follow-ups, then queued first letters,
    within the daily limit. Gate off: prints the sending line and does nothing. Prints
    ids and counts only. Exit codes as ``dbr run``; non-zero when an evidence line
    could not be written."""
    household = _load(args, settings)
    if household is None:
        return 2
    try:
        brokers = load_catalog(args.catalog or settings.catalog_file)
    except (OSError, ValueError) as exc:
        print(f"dbr: catalog: {type(exc).__name__}", file=sys.stderr)
        return 2
    data_dir = args.data_dir or settings.data_dir
    gate, stored = _household_settings(settings, data_dir, household, brokers)
    for note in stored.notes if stored else []:
        print(f"dbr: settings: {note}", file=sys.stderr)
    if not gate.on:
        print(f"household {household.id} · letters: nothing done")
        print(_sending_line(gate))
        return 0
    loaded, _, code = await asyncio.to_thread(_with_mail, settings, "smtp")
    if loaded is None:
        return code
    settings = loaded
    evidence = EvidenceLog(data_dir, household.id)
    ledger = Ledger(data_dir, household.id)
    outbox = Outbox(
        gate=_live_gate(settings, data_dir, household, brokers, stored),
        evidence=evidence,
        email=smtp_from_settings(settings, household),
        reply_to=household.contact_email,
        ledger=ledger,
    )
    off = _off_ids(stored, brokers)
    try:
        result = await letters_pass(
            household=household,
            brokers_on=[b for b in brokers if b.id not in off],
            ledger=ledger,
            outbox=outbox,
            requester=RequestAgent(stored.wording if stored else None),
            now=datetime.now(UTC),
            evidence=evidence,
        )
    except LedgerError as exc:
        return _ledger_error(exc, may_have_sent=True)
    counts: dict[str, int] = {}
    for a in result.actions:
        counts[str(a.status)] = counts.get(str(a.status), 0) + 1
    sent = counts.get(str(ActionStatus.SENT), 0)
    print(
        f"household {household.id} · letters: sent {sent} · held "
        f"{counts.get(str(ActionStatus.HELD), 0)} · failed "
        f"{counts.get(str(ActionStatus.FAILED), 0)} · closed {len(result.closed)} · "
        f"waiting {result.waiting}"
    )
    for note in result.notes:
        print(note)
    print(_sending_line(gate))
    return 1 if (result.failed or outbox.evidence_failed) else 0


def _inbox_model(settings: Settings) -> Any | None:
    if not settings.azure_openai_endpoint:
        return None
    try:
        from dbr.llm import build_inbox_agent

        return build_inbox_agent(settings)
    except ImportError as exc:
        print(
            f"dbr: model unavailable ({exc.name or 'missing package'}); "
            "using rules only. Install with: uv sync --extra azure",
            file=sys.stderr,
        )
        return None


async def _inbox(args: argparse.Namespace, settings: Settings) -> int:
    """Read broker replies. Prints counts by kind and link status only."""
    from dbr.agents.inbox import InboxAgent, InboxState, InboxStateError, LinkOpener, run_inbox
    from dbr.mail.imap import DirectoryMailbox, ImapReader, MailboxReader

    household = _load(args, settings)
    if household is None:
        return 2
    try:
        brokers = load_catalog(args.catalog or settings.catalog_file)
    except (OSError, ValueError) as exc:
        print(f"dbr: catalog: {type(exc).__name__}", file=sys.stderr)
        return 2
    reader: MailboxReader | None
    if args.mailbox_dir is not None:
        if not args.mailbox_dir.is_dir():
            print("dbr: --mailbox-dir is not a directory", file=sys.stderr)
            return 2
        reader = DirectoryMailbox(args.mailbox_dir)
    else:
        loaded, source, code = await asyncio.to_thread(_with_mail, settings, "imap")
        if loaded is None:
            return code
        settings = loaded
        reader = ImapReader.from_settings(settings)
        if reader is None and source == "vault":
            # The inbox job always exists; until the mailbox is saved it reads nothing.
            print("dbr: the mailbox is not set up yet (save it on the web UI's Mailbox page)")
            print("inbox: nothing read")
            return 0
    if reader is None:
        print(
            "dbr: IMAP is not configured: set DBR_IMAP_HOST and the mailbox login, "
            "or give --mailbox-dir",
            file=sys.stderr,
        )
        return 2
    data_dir = args.data_dir or settings.data_dir
    gate, stored = _household_settings(settings, data_dir, household, brokers)
    # Confirmation links are opened with a plain GET (dbr.mail.links), never a browser,
    # and only with the send gate on: both keys, read again before each link.
    opener = LinkOpener(gate=_live_gate(settings, data_dir, household, brokers, stored))
    inbox_agent = InboxAgent(
        brokers, opener, _inbox_model(settings), authserv_id=settings.imap_authserv_id
    )
    ledger = Ledger(data_dir, household.id)
    try:
        # Messages left `sending` by a crash become uncertain before any reply is read;
        # skipped when a letters pass holds the lock (it recovers itself).
        try:
            with ledger.pass_lock():
                ledger.recover(datetime.now(UTC))
        except LockHeld:
            print("inbox: a letters pass is running; recovery skipped")
    except LedgerError as exc:
        print(f"dbr: request ledger: {exc}", file=sys.stderr)
        return 2
    # One inbox read at a time per household: `dbr inbox` by hand, the inbox job and the
    # scheduled check all write the same InboxState. Not waited for: the other read is
    # doing the same work.
    try:
        with exclusive(inbox_lock_path(data_dir, household.id), wait=0, keep_fresh=True):
            run = await run_inbox(
                household.id,
                reader,
                inbox_agent,
                EvidenceLog(data_dir, household.id),
                InboxState(data_dir, household.id),
                ledger,
            )
    except LockHeld:
        print("inbox: another inbox read is running for this household; nothing read")
        return 0
    except MailError as exc:
        print(f"dbr: mailbox: {exc}", file=sys.stderr)
        return 1
    except InboxStateError as exc:
        print(f"dbr: inbox: {exc}", file=sys.stderr)
        return 2
    results = run.results
    kinds, links = inbox_counts(results)
    unverified = kinds.pop(str(ReplyKind.UNVERIFIED_CONFIRMED))
    rechecked = sum(r.rechecked for r in results)
    print(f"household {household.id} · inbox {len(results)} read ({rechecked} rechecked)")
    print("replies " + " · ".join(f"{k} {v}" for k, v in kinds.items()))
    print(f"unverified (not counted as confirmed): confirmed {unverified}")
    print("links " + " · ".join(f"{k} {v}" for k, v in links.items()))
    if run.reset:
        print("mailbox renumbered (UIDVALIDITY changed): read again from the start")
    if run.dropped:
        print(f"rechecks dropped: {run.dropped} (pending limit or failed fetches)")
    if run.ledger_failed:
        try:
            ledger.threads()
        except LedgerError as exc:
            print(f"dbr: request ledger: {exc}; replies not applied", file=sys.stderr)
            return 2
        print("inbox: the request ledger was busy; that mail stays unread until the next read")
    if run.skipped:
        print(f"skipped {len(run.skipped)} mail(s) the server failed to return three times")
    if run.stopped_at is not None:
        print("stopped at a mail the server did not return; it is read again next run")
    if settings.imap_authserv_id:
        print("sender checks: on")
    else:
        print("sender checks: off (set DBR_IMAP_AUTHSERV_ID); broker mail is unverified")
    print(_sending_line(gate))
    return 0


def cycle_lock_path(data_dir: Path, household_id: str) -> Path:
    """The lock held while a cycle runs for the household."""
    return data_dir / "cycles" / f"{household_id}.lock"


def inbox_lock_path(data_dir: Path, household_id: str) -> Path:
    """The lock held while an inbox read writes the household's InboxState."""
    return data_dir / "inbox" / f"{household_id}.lock"


def _now() -> datetime:
    """The clock ``dbr scheduled`` reads (tests replace it)."""
    return datetime.now(UTC)


def _when(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _cycle_not_due(stored: HouseholdSettings, now: datetime) -> None:
    if stored.schedule is Schedule.OFF:
        print("cycle: not due (the schedule is off)")
        return
    next_on = stored.next_cycle_on(now)
    print(f"cycle: not due{f'; next on or after {next_on.isoformat()}' if next_on else ''}")


async def _scheduled(args: argparse.Namespace, settings: Settings) -> int:
    """The main job's check, every 15 minutes. Reads the household's settings file (see
    ``dbr.household_settings``) and, in this order:

    - drops a Run-page request older than ``REQUEST_TTL``, or one too far ahead of this
      clock to be valid (one line says so);
    - reads the inbox, as ``dbr inbox`` does, when the Run page asked for it, or when
      the schedule is weekly or monthly and today's (UTC) read has not started yet; the
      IMAP side only (the cycle's SMTP settings are read after, and only while sending
      is on, so the step that reads untrusted mail never holds them); skipped, with a
      note, when no mailbox is configured;
    - runs one cycle, as ``dbr run`` does, when the Run page asked for one or the
      schedule is due.

    A request is honoured whatever the schedule, ``off`` included; with ``off`` and no
    request nothing runs. The work is decided from the first read and then claimed, with
    the honoured (and dropped) requests cleared, in one locked write
    (``claim_work``): work another check claimed meanwhile is dropped, and only the
    claimed work runs. If that write fails nothing runs, so a check that cannot record
    its work never repeats it every 15 minutes. Each step's end (time and exit code) is
    recorded after it, also when it fails; an inbox step that raises is reported by its
    error's class name and the cycle still runs. Prints ids, dates and counts only."""
    household = _load(args, settings)
    if household is None:
        return 2
    data_dir = args.data_dir or settings.data_dir
    try:
        stored = load_settings(data_dir, household.id)
    except SettingsError as exc:
        print(f"dbr: settings: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"dbr: settings file could not be read ({type(exc).__name__})", file=sys.stderr)
        return 2
    now = _now()
    print(f"household {household.id} · schedule {stored.schedule}")
    stale = stored.stale_requests(now)
    hours = int(REQUEST_TTL.total_seconds() // 3600)
    for work in stale:
        at = stored.requested_at(work)
        assert at is not None
        why = (
            "not valid: ahead of this clock"
            if stored.request(work, now) == "invalid"
            else f"older than {hours} hours"
        )
        print(f"{work}: the request of {_when(at)} was dropped ({why})")
    inbox_reason = stored.inbox_reason(now)
    cycle_reason = stored.cycle_reason(now)
    letters_reason = stored.letters_reason(now)
    mail = bool(args.mailbox_dir is not None or settings.imap_host or settings.mail_vault_uri)
    if inbox_reason is not None and not mail:
        print("inbox: skipped (no mailbox is configured)")
    # The requests this check honours or drops, by the value it saw: a newer request
    # written meanwhile is kept for the next check.
    clear: list[Work] = list(stale)
    if inbox_reason == "requested":
        clear.append("inbox")
    if cycle_reason == "requested":
        clear.append("cycle")
    start: list[Work] = []
    if inbox_reason is not None and mail:
        start.append("inbox")
    if cycle_reason is not None:
        start.append("cycle")
    if letters_reason is not None:
        start.append("letters")
    if not clear and not start:
        if stored.schedule is Schedule.OFF:
            print("not due: the schedule is off and nothing was requested")
        else:
            if inbox_reason is None:
                print("inbox: not due (already read today)")
            _cycle_not_due(stored, now)
            print("letters: not due (already done today)")
        _search_step(args, settings, household, data_dir, stored, now)
        return 0
    try:
        claimed = claim_work(data_dir, household.id, stored, start, clear, now=now)
    except (SettingsError, OSError) as exc:
        reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
        print(f"dbr: settings file not written ({reason}); nothing was run", file=sys.stderr)
        return 2
    for work in start:
        if work not in claimed:
            print(f"{work}: not started (another check started it first)")

    def finished(work: Work, code: int) -> None:
        try:
            record_finish(data_dir, household.id, work, now, code, now=_now())
        except (SettingsError, OSError) as exc:
            reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
            print(f"dbr: {work} end not recorded ({reason})", file=sys.stderr)

    codes: list[int] = []
    if "inbox" in claimed:
        print(f"inbox: starting ({inbox_reason})")
        inbox_args = argparse.Namespace(
            household=args.household,
            catalog=args.catalog,
            data_dir=args.data_dir,
            mailbox_dir=args.mailbox_dir,
        )
        code = 1  # recorded if the step is cut short
        try:
            code = await _inbox(inbox_args, settings)
        except Exception as exc:  # noqa: BLE001 - the claimed cycle still runs
            print(f"dbr: inbox step failed: {type(exc).__name__}", file=sys.stderr)
            code = 1
        finally:
            finished("inbox", code)
        codes.append(code)
    cycle_code: int | None = None
    cycle_started = False
    if "cycle" not in claimed:
        if cycle_reason is None:
            _cycle_not_due(stored, now)
    else:
        cycle_code, cycle_started = await _scheduled_cycle(args, settings, cycle_reason, finished)
        codes.append(cycle_code)
    if "letters" in claimed:
        code = 1
        try:
            if cycle_code is not None and cycle_started:
                if cycle_code == 0:
                    print("letters: done by the cycle in this check")
                else:
                    # The cycle began its pass and ended badly: no second pass.
                    print(f"letters: not run (cycle ended with code {cycle_code})")
                code = cycle_code
            else:
                # No cycle in this check, or it stopped before it started: the daily pass.
                why = "cycle failed" if cycle_code is not None else letters_reason
                print(f"letters: starting ({why})")
                letters_args = argparse.Namespace(
                    household=args.household, catalog=args.catalog, data_dir=args.data_dir
                )
                code = await _letters(letters_args, settings)
        except Exception as exc:  # noqa: BLE001 - recorded, reported by class name
            print(f"dbr: letters step failed: {type(exc).__name__}", file=sys.stderr)
            code = 1
        finally:
            finished("letters", code)
        codes.append(code)
    elif letters_reason is not None:
        print("letters: not started (another check started it first)")
    _search_step(args, settings, household, data_dir, stored, now)
    return max(codes, default=0)


SEARCH_KEY_SECRET = "dbr-tavily-key"  # noqa: S105 - a secret name, not a value


def _search_client(api_key: str) -> SearchClient:
    """The search client of the check (tests replace this hook)."""
    return TavilyClient(api_key)


def _app_vault(vault_uri: str, client_id: str | None) -> Any:
    """The main Key Vault's secret store (tests replace this hook)."""
    return KeyVaultSecretStore(vault_uri, client_id)


def _catalog_broker(url: str, brokers: list[Broker]) -> str | None:
    """The catalog broker a result's host belongs to; None for a bad URL or another site."""
    try:
        host = urlparse(url).hostname
    except ValueError:
        return None
    return broker_for_host(host, brokers) if host else None


def _search_step(
    args: argparse.Namespace,
    settings: Settings,
    household: Household,
    data_dir: Path,
    stored: HouseholdSettings,
    now: datetime,
) -> None:
    """The last step of every check; never changes the exit code, never writes the
    settings file. Prints one ``search:`` line, counts only."""
    try:
        _search_pass(args, settings, household, data_dir, stored, now)
    except Exception as exc:  # noqa: BLE001 - reported by class name
        print(f"search: error {type(exc).__name__}")


def _search_pass(
    args: argparse.Namespace,
    settings: Settings,
    household: Household,
    data_dir: Path,
    stored: HouseholdSettings,
    now: datetime,
) -> None:
    adults = [m for m in household.members if m.consent in (Consent.SELF, Consent.AGREED)]
    store = SightingStore(data_dir, household.id)
    store.forget({m.id for m in adults})
    gate = search_gate(settings.search_enabled, stored)
    if not gate.on:
        print(f"search: {gate.label}")
        return
    people = [m for m in adults if m.addresses]
    due = [m for m in people if store.due(m.id, now)]
    if not due:
        print("search: nothing due")
        return
    api_key = settings.tavily_api_key
    if not api_key and settings.app_vault_uri:
        api_key = _app_vault(settings.app_vault_uri, os.environ.get("AZURE_CLIENT_ID")).get(
            SEARCH_KEY_SECRET
        )
    if not api_key:
        print("search: no key")
        return
    brokers = load_catalog(args.catalog or settings.catalog_file)
    client = _search_client(api_key)
    live = LiveSearchGate(
        azure=settings.search_enabled,
        data_dir=data_dir,
        household_id=household.id,
        max_age=0.0,
    )
    try:
        threads = Ledger(data_dir, household.id).threads()
    except LedgerError:
        threads = []  # no letter times: nothing is marked gone
    sent: dict[str, dict[str, datetime]] = {}
    for t in threads:
        if t.sent_at is not None:
            mine = sent.setdefault(t.person_id, {})
            if t.broker_id not in mine or t.sent_at < mine[t.broker_id]:
                mine[t.broker_id] = t.sent_at
    totals = {"people": 0, "queries": 0, "new": 0, "seen": 0, "gone": 0, "back": 0, "other": 0}
    failed = 0
    for person in due:
        if not live.on:
            break
        if not store.claim(person.id, now):
            continue
        hits = []
        other = 0
        queries = 0
        ok = True
        closed = False
        for query in queries_for(person, brokers):
            if not live.on:
                closed = True
                break
            queries += 1
            try:
                results = client.search(query)
            except SearchError:
                ok = False
                break
            for result in results:
                matched = match_hit(result, person, brokers, now.year)
                if matched is None:
                    if _catalog_broker(result.url, brokers) is None:
                        other += 1
                elif matched.label is MatchLabel.NOT_ME:
                    other += 1
                else:
                    hits.append(matched)
        totals["queries"] += queries
        if closed:
            break
        if not ok:
            failed += 1
            continue
        result_counts = store.record_pass(person.id, hits, sent.get(person.id, {}), now)
        totals["people"] += 1
        totals["other"] += other
        for key in ("new", "seen", "gone", "back"):
            totals[key] += getattr(result_counts, key)
    line = (
        f"search: {totals['people']} people · {totals['queries']} queries · "
        f"new {totals['new']} · seen {totals['seen']} · gone {totals['gone']} · "
        f"back {totals['back']} · other {totals['other']}"
    )
    if failed:
        line += f" · failed {failed}"
    print(line)


def _sightings(args: argparse.Namespace, settings: Settings) -> int:
    """Print what the search step has seen: ids, labels, dates and counts. No URL, name
    or query."""
    household = _load(args, settings)
    if household is None:
        return 2
    data_dir = args.data_dir or settings.data_dir
    try:
        data = SightingStore(data_dir, household.id).load()
    except SightingsError as exc:
        print(f"dbr: sightings: {exc}", file=sys.stderr)
        return 2
    print(f"household {household.id}")
    if not data.people and not data.sightings:
        print("no sightings yet")
        return 0

    def day(at: datetime | None) -> str:
        return at.astimezone(UTC).strftime("%Y-%m-%d") if at else "-"

    counts = {"seen": 0, "gone": 0, "back": 0}
    for person in data.people:
        print(
            f"{person.person_id}: last searched {day(person.last_searched_at)} · "
            f"last attempt {day(person.last_attempt_at)} · passes {person.passes}"
        )
        for s in data.sightings:
            if s.person_id != person.person_id:
                continue
            word = sighting_status(s)
            counts[word] += 1
            print(
                f"  {s.broker_id}: {s.label} · {word} · first seen {day(s.first_seen)} · "
                f"last seen {day(s.last_seen)} · gone since {day(s.gone_since)} · "
                f"back at {day(s.back_at)}"
            )
    print(
        f"totals: {len(data.sightings)} sightings · seen {counts['seen']} · "
        f"gone {counts['gone']} · back {counts['back']}"
    )
    return 0


async def _scheduled_cycle(
    args: argparse.Namespace, settings: Settings, reason, finished
) -> tuple[int, bool]:
    print(f"cycle: starting ({reason})")
    run_args = argparse.Namespace(
        household=args.household,
        catalog=args.catalog,
        data_dir=args.data_dir,
    )
    run_args.cycle_started = False  # set by `_run` once the cycle itself begins
    code = 1  # recorded if the cycle raises or is cut short
    try:
        code = await _run(run_args, settings)
    finally:
        finished("cycle", code)
    return code, run_args.cycle_started


def _web(args: argparse.Namespace, settings: Settings) -> int:
    """Serve the web UI. It never sends, searches or opens links; of the send gate it
    sets only the household's key (its Sending page), never the Azure switch."""
    from dbr.web.settings import WebSettings, WebSettingsError

    host = args.host
    if not 0 < args.port < 65536:
        print("dbr: --port must be a port number", file=sys.stderr)
        return 2
    try:
        web = WebSettings.from_env(local=args.local)
        web.check_host(host)
    except WebSettingsError as exc:
        print(f"dbr: web: {exc}", file=sys.stderr)
        return 2
    try:
        import uvicorn

        from dbr.web.app import create_app
    except ImportError as exc:
        print(
            f"dbr: web UI unavailable ({exc.name or 'missing package'}). "
            "Install with: uv sync --extra web",
            file=sys.stderr,
        )
        return 2
    print(
        f"dbr web: {web.auth} mode on {host}:{args.port}; Azure switch: "
        + ("on" if settings.sending_enabled else "off")
        + " (each household's own switch is on its Sending page)"
    )
    uvicorn.run(
        create_app(settings, web),
        host=host,
        port=args.port,
        access_log=False,  # no paths, queries or client addresses in the log
        server_header=False,
        proxy_headers=False,
        log_level="warning",
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        # The message names the variable, never its value.
        print(f"dbr: settings: {str(exc).splitlines()[0]}", file=sys.stderr)
        return 2
    if args.command == "check":
        return _check(args, settings)
    if args.command == "inbox":
        return asyncio.run(_inbox(args, settings))
    if args.command == "web":
        return _web(args, settings)
    if args.command == "sightings":
        return _sightings(args, settings)
    if args.command == "letters":
        return asyncio.run(_letters(args, settings))
    if args.command == "scheduled":
        return asyncio.run(_scheduled(args, settings))
    return asyncio.run(_run(args, settings))


if __name__ == "__main__":
    raise SystemExit(main())
