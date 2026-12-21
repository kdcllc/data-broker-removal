"""Command line: check the setup, or run one removal cycle for a household.

    dbr check --household ~/.local/share/dbr/household.yaml
    dbr run --household ~/.local/share/dbr/household.yaml --fixtures tests/fixtures/search
    dbr run --household ... --searcher saved --pages DIR    # saved results pages
    dbr run --household ... --searcher browser              # headless Chromium
    dbr inbox --household ...                               # read broker replies (IMAP)
    dbr inbox --household ... --mailbox-dir DIR             # read saved .eml files
    dbr scheduled --household ...                           # the 15-minute check (main job)
    dbr web --local                                         # the owner's web UI, loopback only
    dbr catalog import --brokers brokers.json --more more_brokers.json \
        --out src/dbr/catalog/registry.yaml --upstream-commit SHA  # rebuild the registry

Output shows ids and counts, never names or contact details.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from dbr.agents.match import MatchAgent
from dbr.agents.request import RequestAgent
from dbr.agents.scout import FixtureSearcher, ScoutAgent, SiteSearcher
from dbr.catalog import load_catalog
from dbr.config import Settings
from dbr.evidence import EvidenceLog
from dbr.gate import LiveGate, SendGate, fingerprint_for, load_gate
from dbr.household_settings import (
    REQUEST_TTL,
    HouseholdSettings,
    Schedule,
    SettingsError,
    Work,
    claim_work,
    load_settings,
    record_backlog,
    record_finish,
)
from dbr.locks import LockHeld, exclusive
from dbr.mail import MailError
from dbr.mail.smtp import from_settings as smtp_from_settings
from dbr.mail.vault import MailVaultError, Side, load_mail_settings, store_for
from dbr.models import Broker, CycleRequest, Household, ReplyKind, inbox_counts
from dbr.outbox import Outbox
from dbr.profiles import ProfileError, load_household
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
    _cycle_arguments(run, default_searcher="fixtures")
    scheduled = sub.add_parser(
        "scheduled",
        help="the main job's check: read the inbox and run a cycle when the schedule or "
        "a request from the web UI's Run page says so",
    )
    _cycle_arguments(scheduled, default_searcher="browser")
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
    catalog = sub.add_parser("catalog", help="the broker catalog")
    catalog_sub = catalog.add_subparsers(dest="catalog_command", required=True)
    imp = catalog_sub.add_parser(
        "import",
        help="build the registry catalog from f-ck_data_brokers' broker lists (offline: "
        "reads files already downloaded, fetches nothing)",
    )
    imp.add_argument("--brokers", type=Path, required=True, help="upstream brokers.json")
    imp.add_argument(
        "--more", type=Path, help="upstream more_brokers.json (dead, found, left_out, same)"
    )
    imp.add_argument("--out", type=Path, required=True, help="the registry YAML to write")
    imp.add_argument(
        "--upstream-commit",
        required=True,
        help="the upstream commit the files come from (recorded in the file's header)",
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


def _cycle_arguments(p: argparse.ArgumentParser, *, default_searcher: str) -> None:
    """The options of one cycle, shared by ``run`` and ``scheduled``."""
    p.add_argument("--household", type=Path, help="household YAML (default $DBR_HOUSEHOLD_FILE)")
    p.add_argument(
        "--catalog", type=Path, help="broker catalog YAML (default $DBR_CATALOG_FILE, else bundled)"
    )
    p.add_argument(
        "--searcher",
        choices=["fixtures", "saved", "browser"],
        default=default_searcher,
        help="fixtures: saved JSON results; saved: saved results pages; "
        f"browser: headless Chromium (default {default_searcher})",
    )
    p.add_argument("--fixtures", type=Path, help="saved JSON search results (fixtures)")
    p.add_argument("--pages", type=Path, help="saved results pages, <host>.html (saved)")
    p.add_argument("--flows", type=Path, help="search flows YAML (default: bundled)")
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
    off = set(stored.disabled_brokers) if stored else set()
    turned_off = sum(1 for b in brokers if b.id in off)
    print(f"catalog: {len(brokers)} brokers, {turned_off} turned off for this household")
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


def _agents(settings: Settings) -> tuple[Any | None, Any | None]:
    """The match and extract agents, or None each when no model is configured."""
    if not settings.azure_openai_endpoint:
        return None, None
    try:
        from dbr.llm import build_extract_agent, build_match_agent

        return build_match_agent(settings), build_extract_agent(settings)
    except ImportError as exc:
        print(
            f"dbr: model unavailable ({exc.name or 'missing package'}); "
            "using rules only. Install with: uv sync --extra azure",
            file=sys.stderr,
        )
        return None, None


async def _searcher(
    args: argparse.Namespace,
    brokers: list[Broker],
    extract_agent: Any | None,
    stack: AsyncExitStack,
) -> SiteSearcher | None:
    if args.searcher == "fixtures":
        if args.fixtures is None:
            print("dbr: --searcher fixtures needs --fixtures DIR", file=sys.stderr)
            return None
        return FixtureSearcher(args.fixtures)

    from dbr.search import BrowserSearcher, PlaywrightFetcher, SavedPageFetcher, load_flows
    from dbr.search.fetch import PLAYWRIGHT_HINT, import_playwright

    try:
        flows = load_flows(args.flows, brokers)
    except (OSError, ValueError) as exc:
        # Flows are configuration, not personal data: the reason is safe to print.
        print(f"dbr: search flows: {exc}".splitlines()[0], file=sys.stderr)
        return None
    if args.searcher == "saved":
        if args.pages is None:
            print("dbr: --searcher saved needs --pages DIR", file=sys.stderr)
            return None
        return BrowserSearcher(SavedPageFetcher(args.pages), flows, extract_agent)
    try:
        import_playwright()
    except ImportError:
        print(f"dbr: {PLAYWRIGHT_HINT}", file=sys.stderr)
        return None
    try:
        fetcher = await stack.enter_async_context(PlaywrightFetcher())
    except Exception as exc:  # noqa: BLE001 - e.g. Chromium not installed
        print(
            f"dbr: could not start Chromium ({type(exc).__name__}); "
            "run: uv run playwright install chromium",
            file=sys.stderr,
        )
        return None
    return BrowserSearcher(fetcher, flows, extract_agent)


async def _run(args: argparse.Namespace, settings: Settings) -> int:
    household = _load(args, settings)
    if household is None:
        return 2
    data_dir = args.data_dir or settings.data_dir
    # One cycle at a time per household: `dbr run` by hand, a Run-page request and a
    # backlog day share the send history, the daily limit and the checkpoints, so a
    # second cycle could send the same letters twice. Not waited for.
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
    match_agent, extract_agent = _agents(settings)

    async with AsyncExitStack() as stack:
        searcher = await _searcher(args, brokers, extract_agent, stack)
        if searcher is None:
            return 2
        checkpoints = data_dir / "checkpoints" / household.id
        outbox = Outbox(
            # Both keys (the Azure switch and the household's own, for these letters),
            # read again before each send.
            gate=_live_gate(settings, data_dir, household, brokers, stored),
            evidence=evidence,
            # Given to the Outbox when configured; the send gate still decides.
            email=smtp_from_settings(settings, household),
            reply_to=household.contact_email,
            # At most this many emails per UTC day; the rest wait for a later day.
            daily_limit=settings.daily_send_limit,
            clock=_now,
        )
        workflow = build_workflow(
            scout=ScoutAgent(searcher),
            matcher=MatchAgent(match_agent),
            requester=RequestAgent(stored.wording if stored else None),
            outbox=outbox,
            evidence=evidence,
            checkpoint_dir=checkpoints,
        )
        request = CycleRequest(
            household=household,
            brokers=brokers,
            disabled_brokers=stored.disabled_brokers if stored else [],
        )
        report = await run_cycle(workflow, request)
    clear_checkpoints(checkpoints)
    print("\n".join(report.summary_lines()))
    _record_backlog(data_dir, household.id, outbox.deferred, stored)
    print(_sending_line(gate))
    return 0


def _record_backlog(
    data_dir: Path, household_id: str, deferred: int, stored: HouseholdSettings | None
) -> None:
    """Record (or clear) the letters this cycle held back for a later day, so the next
    UTC day's check runs a cycle for them (``dbr.household_settings``). Written only when
    it changes."""
    if deferred:
        print(f"held back for a later day: {deferred} (the daily or the provider's send limit)")
    try:
        current = load_settings(data_dir, household_id)
    except (SettingsError, OSError):
        current = stored
    if not deferred and (current is None or current.send_backlog_at is None):
        return
    try:
        record_backlog(data_dir, household_id, deferred, now=_now())
    except (SettingsError, OSError) as exc:
        reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
        print(f"dbr: backlog not recorded ({reason})", file=sys.stderr)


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
    if not clear and not start:
        if stored.schedule is Schedule.OFF:
            print("not due: the schedule is off and nothing was requested")
        else:
            if inbox_reason is None:
                print("inbox: not due (already read today)")
            _cycle_not_due(stored, now)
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
    if "cycle" not in claimed:
        if cycle_reason is None:
            _cycle_not_due(stored, now)
        return max(codes, default=0)
    print(f"cycle: starting ({cycle_reason})")
    run_args = argparse.Namespace(
        household=args.household,
        catalog=args.catalog,
        searcher=args.searcher,
        fixtures=args.fixtures,
        pages=args.pages,
        flows=args.flows,
        data_dir=args.data_dir,
    )
    code = 1  # recorded if the cycle raises or is cut short
    try:
        code = await _run(run_args, settings)
    finally:
        finished("cycle", code)
    codes.append(code)
    return max(codes)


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


def _catalog_import(args: argparse.Namespace) -> int:
    """Write the registry catalog from the upstream files. Prints counts only."""
    import json

    from dbr.catalog.importer import ImportError_, import_catalog

    try:
        result = import_catalog(args.brokers, args.more, args.out, args.upstream_commit)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        reason = str(exc) if isinstance(exc, ImportError_) else type(exc).__name__
        print(f"dbr: catalog import: {reason}", file=sys.stderr)
        return 2
    counts = result.counts
    print(
        f"catalog import: {counts.get('brokers', 0)} brokers "
        f"({counts.get('with_email', 0)} with a privacy email) from "
        f"{counts.get('upstream', 0)} upstream entries"
    )
    dropped = {k: v for k, v in sorted(counts.items()) if k.startswith("dropped_")}
    if dropped:
        parts = [f"{k.removeprefix('dropped_')} {v}" for k, v in dropped.items()]
        print("left out: " + " · ".join(parts))
    print(f"written: {args.out}")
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
    if args.command == "catalog":
        return _catalog_import(args)
    if args.command == "scheduled":
        return asyncio.run(_scheduled(args, settings))
    return asyncio.run(_run(args, settings))


if __name__ == "__main__":
    raise SystemExit(main())
