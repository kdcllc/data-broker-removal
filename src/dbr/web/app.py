"""The owner's web UI: see and steer the agent for the family.

Server-rendered pages (FastAPI and Jinja2, autoescaped), plain HTML forms, no
JavaScript. It reads the same data directory and household file as the job.

What it never does: send anything, search a broker itself, open a link, start a job or
change the Azure switch of the send gate (the jobs' setting in Terraform). It
writes three things: the household file (family members, state of residence and reply
address) and the household's settings file (the schedule, the Run page's requests, the
household's own sending switch, the brokers turned off and the letter wording; see
``dbr.household_settings``), each atomically with a backup of the previous version in
the data directory; and the mailbox settings, to the mail Key Vault only (never to
disk), after a connection check that logs in to the mail servers and leaves without
sending or reading a message. A password is never shown back, logged or kept on disk.
An Outlook.com mailbox is connected with Microsoft's device code sign-in
(``dbr.web.outlook``): the started sign-in is kept in a 0600 file in the data directory
until it finishes, and the refresh token goes to the mail Key Vault only, never shown.

The Sending page sets only the household's key of the two-key send gate
(``dbr.gate.SendGate``): on, after the owner ticks that they read the letter previews
shown above the button (and only for the letters they read: changed letters refuse the
post, checked again under the settings lock, and the letters' fingerprint is stored so
the jobs hold sending if the letters change later); off, at any time. Nothing is sent
until the Azure switch is on as well, and even then only by the jobs, through the
outbox. Changing the letter wording or the
brokers turned off turns the household's key off again, so the owner reads the new
letters before any of them can go.

The Run page's two buttons only write a request (a time, nothing typed) into the
settings file, at most once in ten minutes each. The main job's ``dbr scheduled``
honours it at its next check, within 15 minutes. The web UI holds no Azure role on the
jobs and calls no Azure management API.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

import dbr.mail.oauth as mail_oauth
from dbr.catalog import load_catalog
from dbr.config import Settings
from dbr.evidence import EvidenceLog
from dbr.gate import SendGate, fingerprint_for, load_gate, search_gate, send_gate
from dbr.household_settings import (
    BROKER_FIELDS,
    CHECK_INTERVAL,
    INTERVAL_DAYS,
    JOB_TIMEOUT,
    LETTER_FIELDS,
    REQUEST_FIELD,
    REQUEST_TTL,
    START_INTERVAL,
    HouseholdSettings,
    Schedule,
    SettingsError,
    Work,
    default_off_ids,
    load_settings,
    recent,
    update_settings,
)
from dbr.ledger import DAILY_LIMIT
from dbr.letters import MAX_CHARS, MAX_LINES, LetterWording, check_wording
from dbr.locks import LockHeld, exclusive
from dbr.mail.check import BUSY as CHECK_BUSY
from dbr.mail.check import CheckBusy, CheckResult, check_mailbox
from dbr.mail.check import running as check_running
from dbr.mail.oauth import IMAP_HOST as OUTLOOK_IMAP_HOST
from dbr.mail.oauth import SCOPES, AppFactory, TokenProvider, error_code
from dbr.mail.oauth import SMTP_HOST as OUTLOOK_SMTP_HOST
from dbr.mail.vault import (
    IMAP_SECRET,
    OAUTH_SECRET,
    SMTP_SECRET,
    MailSettingsInvalid,
    MailVaultError,
    OutlookMailbox,
    SecretStore,
    StoredMailbox,
    disconnect_outlook,
    parse_oauth,
    read_stored,
    same_servers,
    save_mailbox,
    save_outlook,
    store_for,
)
from dbr.models import Broker, BrokerTier, Consent, Household, PersonSearch, Sighting
from dbr.preview import build_preview, example_person, sample_letter
from dbr.profiles import ProfileError, load_household, save_household
from dbr.sightings import SightingsError, SightingStore
from dbr.sightings import status as sighting_status
from dbr.web.family import (
    CONSENT_CHOICES,
    LAST_MEMBER,
    HouseholdForm,
    MemberForm,
    apply_household,
    apply_member,
    file_version,
    remove_member,
)
from dbr.web.mailbox import GMAIL, HINTS, MailboxForm, parse_mailbox
from dbr.web.outlook import (
    OUTLOOK_HINTS,
    OutlookForm,
    PendingSignin,
    clear_pending,
    lock_path,
    parse_outlook,
    pending_from_flow,
    read_pending,
    signin_key,
    write_pending,
)
from dbr.web.security import Csrf, Guard, PersonIds
from dbr.web.settings import AuthMode, WebSettings
from dbr.web.status import (
    LINK_STATUSES,
    REPLY_KINDS,
    Status,
    build_status,
    history_rows,
    load_threads,
    read_evidence,
)

HERE = Path(__file__).parent
MAX_FORM_BYTES = 64 * 1024
MAX_FORM_FIELDS = 40

STATUS_LABELS = {
    "requested": "requested",
    "held": "held",
    "sent": "sent",
    "skipped": "skipped",
    "failed": "failed",
    "confirmed": "confirmed",
    "unverified_confirmed": "unverified confirmed",
    "needs_confirmation": "needs confirmation",
    "needs_info": "needs info",
    "rejected": "rejected",
    # Where a request stands in the request ledger.
    "queued": "queued",
    "sending": "being sent",
    "waiting_reply": "waiting for reply",
    "reminder_sent": "reminder sent",
    "final_notice_sent": "final notice sent",
    "no_record": "no record",
    "no_answer": "no answer",
    "refused": "refused",
    "unresolved": "unresolved",
    "uncertain": "not certain it was sent",
}
TIER_GROUPS = (
    (BrokerTier.PEOPLE_SEARCH, "People-search sites"),
    (BrokerTier.LARGEST, "Largest brokers"),
    (BrokerTier.OTHER, "Other brokers"),
)


@dataclass
class Context:
    """What a page reads, loaded fresh for each request."""

    household: Household | None
    household_error: str | None
    brokers: list[Broker]


MailCheck = Callable[..., Awaitable[CheckResult]]
# Shown after Disconnect Outlook. Key Vault keeps the secret's earlier versions, so the
# owner also revokes the app at Microsoft.
DISCONNECTED_NOTE = (
    "Outlook.com is disconnected: the stored sign-in no longer holds a refresh token, and "
    "no mailbox is set up. Also remove the app's access in your Microsoft account "
    "(account.microsoft.com, Privacy, Apps and services): Key Vault keeps earlier "
    "versions of the secret, and that is what ends the sign-in for good."
)
# The variables to set for the mailbox instead, where there is no mail vault (local use).
MAIL_ENV_VARS = [
    "DBR_SMTP_HOST",
    "DBR_SMTP_PORT",
    "DBR_SMTP_USERNAME",
    "DBR_SMTP_PASSWORD",
    "DBR_IMAP_HOST",
    "DBR_IMAP_PORT",
    "DBR_IMAP_USERNAME",
    "DBR_IMAP_PASSWORD",
    "DBR_IMAP_AUTHSERV_ID",
    "DBR_IMAP_FOLDER",
]


def _mail_store(settings: Settings) -> tuple[SecretStore | None, str | None]:
    """The mail vault from ``DBR_MAIL_VAULT_URI``, signed in with the app's own managed
    identity (``AZURE_CLIENT_ID``); or None and why not."""
    if not settings.mail_vault_uri:
        return None, None
    try:
        return store_for(settings, os.environ.get("AZURE_CLIENT_ID")), None
    except ImportError:
        return None, "The Azure packages are missing from this install (the azure extra)."


SCHEDULE_CHOICES = [
    (
        str(Schedule.OFF),
        "Off",
        "No cycle and no inbox read runs by itself. The buttons above still work: the "
        "next check honours a request whatever the schedule.",
    ),
    (
        str(Schedule.WEEKLY),
        "Weekly",
        f"A cycle runs at the first check at least "
        f"{INTERVAL_DAYS[Schedule.WEEKLY]} days (UTC dates) after the last cycle "
        "started; if no cycle has run yet, the first one starts at the next check. The "
        "inbox is read once a day.",
    ),
    (
        str(Schedule.MONTHLY),
        "Monthly",
        f"A cycle runs at the first check at least "
        f"{INTERVAL_DAYS[Schedule.MONTHLY]} days (UTC dates) after the last cycle "
        "started; if no cycle has run yet, the first one starts at the next check. The "
        "inbox is read once a day.",
    ),
]
WORK_LABELS: dict[str, Work] = {"cycle": "cycle", "inbox": "inbox"}
# The works whose last run the Run page shows (the letters pass has no request button).
RUN_WORKS: tuple[Work, ...] = ("cycle", "inbox", "letters")


def channel_label(broker: Broker) -> str:
    """How the catalog says a request reaches ``broker``, in plain words."""
    if broker.privacy_email:
        return "email"
    if broker.opt_out_url:
        return "web form (not built yet)"
    return "none in the catalog yet"


def _when(at: datetime | None) -> str | None:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if at else None


def _when_iso(text: str | None) -> str | None:
    """An evidence line's ISO time in the Run page's format (``None`` if absent or odd)."""
    try:
        at = datetime.fromisoformat(text) if text else None
        return _when(at.replace(tzinfo=UTC) if at and at.tzinfo is None else at)
    except (ValueError, OverflowError):
        return None


def _sighting_status_text(s: Sighting) -> str:
    """A sighting's status in plain words. Gone means the page no longer appears in
    search results, not that the broker confirmed anything."""
    state = sighting_status(s)
    if state == "gone" and s.gone_since is not None:
        return f"gone from search since {s.gone_since.astimezone(UTC):%Y-%m-%d}"
    if state == "back" and s.back_at is not None:
        return f"back since {s.back_at.astimezone(UTC):%Y-%m-%d}"
    return "seen"


def create_app(
    settings: Settings,
    web: WebSettings | None = None,
    *,
    catalog: Path | None = None,
    secret_store: SecretStore | None = None,
    mail_check: MailCheck = check_mailbox,
    clock: Callable[[], datetime] | None = None,
    outlook_app: AppFactory | None = None,
    check_busy: Callable[[], bool] = check_running,
) -> Any:
    """Build the app. ``web`` defaults to ``WebSettings.from_env()``, which refuses to
    start in entra mode without ``DBR_WEB_SECRET``. ``secret_store`` defaults to the
    mail vault named by ``DBR_MAIL_VAULT_URI`` (none without it); ``mail_check`` to the
    real connection check; ``clock`` to the current UTC time; ``outlook_app`` to an msal
    public client for Microsoft sign-in; ``check_busy`` to whether a connection check is
    still running. Tests pass fakes."""
    web = web or WebSettings.from_env()
    # Looked up now, not at import, so a test's replacement of public_app counts.
    microsoft: AppFactory = outlook_app or mail_oauth.public_app
    store_problem: str | None = None
    if secret_store is None:
        secret_store, store_problem = _mail_store(settings)
    now = clock or (lambda: datetime.now(UTC))
    # The same catalog the jobs read (DBR_CATALOG_FILE, else the bundled one), so the
    # previews and the letters' fingerprint match a cycle's letters.
    catalog = catalog or settings.catalog_file
    # One replica (max_replicas 1), so this lock makes the rate limit's read and write
    # one step: a double click cannot write two requests.
    request_lock = asyncio.Lock()
    household_path = settings.household_file or settings.data_dir / "household.yaml"
    backups = settings.data_dir / "backups"
    csrf = Csrf(web)
    ids = PersonIds(web)
    env = Environment(
        loader=FileSystemLoader(str(HERE / "templates")),
        autoescape=True,  # every value is escaped, also in .txt or unnamed templates
    )
    templates = Jinja2Templates(env=env)
    templates.env.globals["status_label"] = lambda s: STATUS_LABELS.get(s, s or "—")

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, title="dbr")
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        titles = {404: "Not found", 405: "Not allowed", 403: "Not allowed"}
        title = titles.get(exc.status_code, "Something went wrong")
        return render(request, "message.html", {"title": title}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def bad_request(request: Request, exc: RequestValidationError) -> Response:
        # FastAPI's default answer echoes the input; this one says nothing about it.
        return render(request, "message.html", {"title": "Bad request"}, status_code=400)

    # --- helpers -------------------------------------------------------------------

    def context() -> Context:
        household, error = None, None
        try:
            household = load_household(household_path)
        except ProfileError:
            error = "The household file was not found, or is not a valid household."
        except (ValidationError, ValueError, OSError):
            error = "The household file could not be read. Check it with `dbr check`."
        try:
            brokers = load_catalog(catalog)
        except (OSError, ValueError):
            brokers = []
        return Context(household, error, brokers)

    def principal(request: Request) -> str:
        return str(request.scope["state"]["principal"])

    def gate_for(ctx: Context) -> SendGate:
        """Both keys of the send gate, as the jobs would read them now."""
        if ctx.household is None:
            return send_gate(settings.sending_enabled, None, "no household file")
        return load_gate(settings.sending_enabled, settings.data_dir, ctx.household, ctx.brokers)[0]

    def render(
        request: Request, template: str, data: dict[str, Any], status_code: int = 200
    ) -> Response:
        who = principal(request)
        cookie = request.cookies.get(csrf.cookie_name)
        token = csrf.token_from_cookie(cookie, who)
        new_cookie = None
        if token is None:
            token, new_cookie = csrf.new_cookie(who)
        gate = data.get("gate")
        if not isinstance(gate, SendGate):
            ctx = data.get("ctx")
            gate = gate_for(ctx if isinstance(ctx, Context) else context())
        page = {
            "csrf_token": token,
            "display_name": request.scope["state"].get("display_name"),
            # Both keys: every page's badge and gate box show the effective state.
            "gate": gate,
            "sending_enabled": gate.on,
            "nav": request.url.path,
            **data,
        }
        response = templates.TemplateResponse(request, template, page, status_code=status_code)
        if new_cookie is not None:
            response.set_cookie(
                csrf.cookie_name,
                new_cookie,
                httponly=True,
                secure=csrf.secure,
                samesite="strict",
                path="/",
            )
        return response

    async def checked_form(request: Request, max_fields: int = MAX_FORM_FIELDS) -> Any:
        """The posted form, after the CSRF check. Refuses with 403 otherwise. A form with
        one field per catalog broker passes a higher ``max_fields``."""
        length = request.headers.get("content-length")
        if length is not None and (
            not (length.isascii() and length.isdigit()) or int(length) > MAX_FORM_BYTES
        ):
            raise StarletteHTTPException(413)
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            raise StarletteHTTPException(400)  # the pages post plain forms only
        # The cap is counted while reading, so a chunked body (no Content-Length) or a
        # Content-Length that understates the body cannot get past it.
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_FORM_BYTES:
                raise StarletteHTTPException(413)
        try:
            pairs = parse_qsl(
                body.decode("utf-8"),
                keep_blank_values=True,
                strict_parsing=False,
                max_num_fields=max_fields,
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise StarletteHTTPException(400) from exc
        form: dict[str, str] = {}
        for key, value in pairs:
            form.setdefault(key, value)  # the first value of a repeated field counts
        submitted = form.get("csrf_token")
        cookie = request.cookies.get(csrf.cookie_name)
        if not csrf.check(
            cookie, principal(request), submitted if isinstance(submitted, str) else None
        ):
            raise StarletteHTTPException(403)
        return form

    def member_by_token(ctx: Context, token: str) -> Any:
        if ctx.household is None:
            raise StarletteHTTPException(404)
        for m in ctx.household.members:
            if ids.token(ctx.household.id, m.id) == token:
                return m
        raise StarletteHTTPException(404)

    def write(household: Household) -> None:
        save_household(household_path, household, backups)

    def status_of(ctx: Context) -> Status | None:
        """The evidence log and the request ledger as the pages show them. Reads only: a
        ledger that cannot be read leaves a plain notice, not an error."""
        if ctx.household is None:
            return None
        lines, bad = read_evidence(
            EvidenceLog(settings.data_dir, ctx.household.id).path, ctx.household.id
        )
        threads, problem = load_threads(settings.data_dir, ctx.household.id)
        return build_status(lines, bad, threads, problem)

    # --- pages ---------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def overview(request: Request) -> Response:
        ctx = context()
        rows, status = [], status_of(ctx)
        if ctx.household is not None and status is not None:
            for m in ctx.household.members:
                rows.append({"member": m, "counts": status.people.get(m.id)})
        times = {
            "last_cycle": _when_iso(status.last_cycle_at) if status else None,
            "last_inbox": _when_iso(status.last_inbox_at) if status else None,
        }
        return render(
            request, "overview.html", {"ctx": ctx, "rows": rows, "status": status, "times": times}
        )

    @app.get("/family", response_class=HTMLResponse)
    async def family(request: Request) -> Response:
        ctx = context()
        members = []
        if ctx.household is not None:
            members = [(ids.token(ctx.household.id, m.id), m) for m in ctx.household.members]
        saved = request.query_params.get("saved") == "1"
        return render(request, "family.html", {"ctx": ctx, "members": members, "saved": saved})

    def member_page(
        request: Request, ctx: Context, form: MemberForm, *, token: str | None, status: int = 200
    ) -> Response:
        return render(
            request,
            "member_form.html",
            {
                "ctx": ctx,
                "form": form,
                "token": token,
                "consents": CONSENT_CHOICES,
                "version": file_version(household_path),
            },
            status_code=status,
        )

    def stale(form: Any) -> bool:
        return form.get("version") != file_version(household_path)

    STALE = "The household file changed since this page was loaded. Nothing was saved."

    @app.get("/family/new", response_class=HTMLResponse)
    async def new_member(request: Request) -> Response:
        ctx = context()
        if ctx.household is None:
            return RedirectResponse("/family", status_code=303)
        return member_page(request, ctx, MemberForm(), token=None)

    @app.post("/family/new", response_class=HTMLResponse)
    async def add_member(request: Request) -> Response:
        posted = await checked_form(request)
        ctx = context()
        if ctx.household is None:
            return RedirectResponse("/family", status_code=303)
        form = MemberForm.from_post(posted)
        if stale(posted):
            form.errors = [STALE]
            return member_page(request, ctx, form, token=None, status=409)
        updated, errors = apply_member(ctx.household, form)
        if updated is None:
            form.errors = errors
            return member_page(request, ctx, form, token=None, status=400)
        write(updated)
        return RedirectResponse("/family?saved=1", status_code=303)

    @app.get("/family/{token}/edit", response_class=HTMLResponse)
    async def edit_member(request: Request, token: str) -> Response:
        ctx = context()
        member = member_by_token(ctx, token)
        return member_page(request, ctx, MemberForm.from_member(member), token=token)

    @app.post("/family/{token}/edit", response_class=HTMLResponse)
    async def save_member(request: Request, token: str) -> Response:
        posted = await checked_form(request)
        ctx = context()
        member = member_by_token(ctx, token)
        assert ctx.household is not None
        form = MemberForm.from_post(posted, person_id=member.id)
        if stale(posted):
            form.errors = [STALE]
            return member_page(request, ctx, form, token=token, status=409)
        updated, errors = apply_member(ctx.household, form, replace=member.id)
        if updated is None:
            form.errors = errors
            return member_page(request, ctx, form, token=token, status=400)
        write(updated)
        return RedirectResponse("/family?saved=1", status_code=303)

    @app.get("/family/{token}/remove", response_class=HTMLResponse)
    async def confirm_remove(request: Request, token: str) -> Response:
        ctx = context()
        member = member_by_token(ctx, token)
        data = {"ctx": ctx, "member": member, "token": token}
        data["version"] = file_version(household_path)
        if ctx.household is not None and len(ctx.household.members) <= 1:
            data["error"], data["last"] = LAST_MEMBER, True
        return render(request, "member_remove.html", data)

    @app.post("/family/{token}/remove", response_class=HTMLResponse)
    async def remove(request: Request, token: str) -> Response:
        posted = await checked_form(request)
        ctx = context()
        member = member_by_token(ctx, token)
        assert ctx.household is not None
        if len(ctx.household.members) <= 1:
            data = {"ctx": ctx, "member": member, "token": token, "error": LAST_MEMBER}
            data["last"] = True
            return render(request, "member_remove.html", data, status_code=400)
        if stale(posted):
            data = {"ctx": ctx, "member": member, "token": token, "error": STALE}
            data["version"] = file_version(household_path)
            return render(request, "member_remove.html", data, status_code=409)
        try:
            updated = remove_member(ctx.household, member.id)
        except ProfileError:
            data = {"ctx": ctx, "member": member, "token": token, "error": LAST_MEMBER}
            data["last"] = True
            return render(request, "member_remove.html", data, status_code=400)
        write(updated)
        return RedirectResponse("/family?saved=1", status_code=303)

    # --- settings: household --------------------------------------------------------

    def household_page(
        request: Request, ctx: Context, form: HouseholdForm, status: int = 200, **extra: Any
    ) -> Response:
        data = {"ctx": ctx, "form": form, "version": file_version(household_path), **extra}
        return render(request, "settings_household.html", data, status_code=status)

    @app.get("/settings/household", response_class=HTMLResponse)
    async def household_settings(request: Request) -> Response:
        ctx = context()
        form = HouseholdForm.from_household(ctx.household) if ctx.household else HouseholdForm()
        saved = request.query_params.get("saved") == "1"
        return household_page(request, ctx, form, saved=saved)

    @app.post("/settings/household", response_class=HTMLResponse)
    async def save_household_settings(request: Request) -> Response:
        posted = await checked_form(request)
        ctx = context()
        if ctx.household is None:
            return RedirectResponse("/settings/household", status_code=303)
        form = HouseholdForm.from_post(posted)
        if stale(posted):
            form.errors = [STALE]
            return household_page(request, ctx, form, status=409)
        updated, errors = apply_household(ctx.household, form)
        if updated is None:
            form.errors = errors
            return household_page(request, ctx, form, status=400)
        write(updated)
        return RedirectResponse("/settings/household?saved=1", status_code=303)

    # --- settings: mailbox ----------------------------------------------------------

    async def vault_status() -> tuple[list[dict[str, Any]], str | None]:
        """Each side's secret: set or not, and when it was last saved. Never a value."""
        if secret_store is None:
            return [], None
        sides = (
            ("SMTP", SMTP_SECRET),
            ("IMAP", IMAP_SECRET),
            ("Microsoft sign-in", OAUTH_SECRET),
        )
        store = secret_store
        try:
            found = await asyncio.to_thread(store.status, [n for _, n in sides])
            signed_in = found.get(OAUTH_SECRET) is not None and await asyncio.to_thread(
                oauth_connected, store
            )
        except MailVaultError as exc:
            return [], f"The mail vault could not be read ({exc.kind}). Nothing was changed."
        rows = []
        for side, name in sides:
            when = found.get(name)
            at = when.strftime("%Y-%m-%d %H:%M UTC") if when else None
            state = "set" if when is not None else "not set"
            if name == OAUTH_SECRET and when is not None and not signed_in:
                state = "disconnected"  # saved, but holds no refresh token
            rows.append(
                {"side": side, "name": name, "set": state == "set", "state": state, "at": at}
            )
        return rows, None

    def oauth_connected(store: SecretStore) -> bool:
        """Whether ``dbr-mail-oauth`` holds a live sign-in (blocking). The token stays
        here; only the answer leaves."""
        try:
            return parse_oauth(store.get(OAUTH_SECRET)) is not None
        except MailSettingsInvalid:
            return False

    def household_key(ctx: Context) -> str:
        return signin_key(ctx.household.id if ctx.household else None)

    async def mailbox_page(
        request: Request,
        form: MailboxForm,
        status: int = 200,
        *,
        outlook: OutlookForm | None = None,
        **extra: Any,
    ) -> Response:
        ctx = context()
        rows, problem = await vault_status()
        key = household_key(ctx)
        # Read without the lock, so nothing is deleted here: a sign-in started meanwhile
        # could be lost. An expired one is deleted only if the lock is free at once.
        pending, expired = read_pending(settings.data_dir, key, now().timestamp(), delete=False)
        if expired:
            await asyncio.to_thread(drop_expired, key)
        data = {
            "ctx": ctx,
            "form": form,
            "outlook": outlook or OutlookForm(),
            "pending": pending,
            "pending_expired": expired,
            "pending_until": (
                _when(datetime.fromtimestamp(pending.expires_at, UTC)) if pending else None
            ),
            "rows": rows,
            "outlook_connected": any(
                r["name"] == OAUTH_SECRET and r["state"] == "set" for r in rows
            ),
            "store": secret_store is not None,
            "store_problem": store_problem,
            "vault_problem": problem,
            "gmail": GMAIL,
            "outlook_hosts": {"smtp": OUTLOOK_SMTP_HOST, "imap": OUTLOOK_IMAP_HOST},
            "env_vars": MAIL_ENV_VARS,
            "version": file_version(household_path),
            **extra,
        }
        return render(request, "settings_mailbox.html", data, status_code=status)

    def drop_expired(key: str) -> None:
        """Delete an expired pending sign-in, holding its lock; skipped when the lock is
        held (the next step that holds it deletes it). Read again under the lock, so a
        sign-in started meanwhile is kept. Blocking: run in a thread."""
        try:
            with exclusive(lock_path(settings.data_dir, key), wait=0):
                read_pending(settings.data_dir, key, now().timestamp())
        except (LockHeld, OSError):
            pass

    async def stored_mailbox() -> StoredMailbox:
        """Both sides as stored (raises MailVaultError). The values stay on the server:
        the form shows the servers and the address, never a password."""
        assert secret_store is not None
        return await asyncio.to_thread(read_stored, secret_store)

    @app.get("/settings/mailbox", response_class=HTMLResponse)
    async def mailbox_settings(request: Request) -> Response:
        saved = request.query_params.get("saved") == "1"
        form = MailboxForm()
        outlook = OutlookForm()
        notes: list[str] = []
        if request.query_params.get("disconnected") == "1":
            notes.append(DISCONNECTED_NOTE)
        if request.query_params.get("reply") == "kept":
            notes.append(
                "The household file changed during the sign-in, so its reply address was "
                "left as it was; change it on Settings, Household."
            )
        if secret_store is not None:
            try:
                stored = await stored_mailbox()
            except MailVaultError as exc:
                notes.append(f"The stored settings could not be read ({exc.kind}).")
            else:
                outlook = OutlookForm.from_stored(stored)
                if stored.disconnected:
                    notes.append(
                        "Outlook.com is disconnected: no mailbox is set up. Connect Outlook "
                        "again, or save a mailbox with an app password."
                    )
                elif not stored.outlook:
                    form = MailboxForm.from_stored(stored)
                notes.extend(f"{p}; save the mailbox again." for p in stored.problems)
        return await mailbox_page(request, form, outlook=outlook, saved=saved, notes=notes)

    @app.post("/settings/mailbox", response_class=HTMLResponse)
    async def save_mailbox_settings(request: Request) -> Response:
        posted = await checked_form(request)
        form, password = MailboxForm.from_post(posted)
        if secret_store is None:
            form.errors = ["Saving needs the mail Key Vault, on Azure. Nothing was saved."]
            return await mailbox_page(request, form, status=409)
        mailbox, errors = parse_mailbox(form, password)
        del password  # from here on only the parsed settings hold it
        household = None
        if form.use_as_reply:
            household = context().household
            if household is None:
                errors.append(
                    "use_as_reply: the household file could not be read; untick it or "
                    "fix the file first"
                )
            elif stale(posted):
                form.errors = [STALE]
                return await mailbox_page(request, form, status=409)
        if mailbox is None or errors:
            form.errors = errors
            return await mailbox_page(request, form, status=400)
        if mailbox.password is None:
            # A blank password keeps the stored one, but only for exactly the stored
            # servers and address: never send it to a host it was not saved with.
            try:
                stored = await stored_mailbox()
            except MailVaultError as exc:
                form.errors = [f"The mail vault could not be read ({exc.kind}). Nothing was saved."]
                return await mailbox_page(request, form, status=502)
            if stored.smtp is None and stored.imap is None:
                form.errors = ["password: required, no password is stored yet"]
                return await mailbox_page(request, form, status=400)
            if not same_servers(mailbox, stored):
                form.errors = ["password: required when the server or address changes"]
                return await mailbox_page(request, form, status=400)
            assert stored.smtp is not None and stored.imap is not None
            imap_password = stored.imap.password
            mailbox = dataclasses.replace(
                mailbox,
                password=stored.smtp.password,
                imap_password=None if imap_password == stored.smtp.password else imap_password,
            )
            del stored, imap_password
        try:
            result = await mail_check(mailbox)
        except CheckBusy as exc:
            form.errors = [f"{exc}. Nothing was saved."]
            return await mailbox_page(request, form, status=429)
        if not result.ok:
            failures = [
                {"side": side, "error": error, "hint": HINTS.get(error)}
                for side, error in (("SMTP", result.smtp), ("IMAP", result.imap))
                if error is not None
            ]
            form.errors = ["The connection check failed. Nothing was saved."]
            return await mailbox_page(request, form, status=400, failures=failures)
        try:
            # Both sides, each one document in one write; a kept password is written
            # back as it was stored.
            await asyncio.to_thread(save_mailbox, secret_store, mailbox)
        except MailVaultError as exc:
            again = "" if exc.hint else " Save again."
            form.errors = [f"The mail vault refused the change: {exc}.{again}"]
            return await mailbox_page(request, form, status=502)
        del mailbox
        if household is not None and household.contact_email != form.address:
            reply = HouseholdForm(household.residence_state, form.address)
            updated, _ = apply_household(household, reply)
            if updated is not None:
                write(updated)
        return RedirectResponse("/settings/mailbox?saved=1", status_code=303)

    # --- settings: mailbox, Outlook.com (Microsoft sign-in) ----------------------------

    def outlook_page(
        request: Request, outlook: OutlookForm, status: int, **extra: Any
    ) -> Awaitable[Response]:
        return mailbox_page(request, MailboxForm(), status, outlook=outlook, **extra)

    def locked(key: str, change: Callable[[], None]) -> None:
        """Run ``change`` holding the pending sign-in's lock (waits a little; blocking,
        so run it in a thread)."""
        with exclusive(lock_path(settings.data_dir, key), wait=5.0):
            change()

    def poll(pending: PendingSignin) -> Any:
        """Ask Microsoft once whether the sign-in is done (msal's loop is cut to one
        round by ``exit_condition``). Blocking: run in a thread."""
        app_ = microsoft(pending.mailbox.client_id)
        return app_.acquire_token_by_device_flow(pending.flow, exit_condition=lambda _: True)

    def start_flow(client_id: str) -> Any:
        return microsoft(client_id).initiate_device_flow(scopes=list(SCOPES))

    @app.post("/settings/mailbox/outlook/connect", response_class=HTMLResponse)
    async def connect_outlook(request: Request) -> Response:
        posted = await checked_form(request)
        outlook = OutlookForm.from_post(posted)
        if secret_store is None:
            outlook.errors = ["Saving needs the mail Key Vault, on Azure. Nothing was started."]
            return await outlook_page(request, outlook, 409)
        mailbox, errors = parse_outlook(outlook)
        ctx = context()
        if outlook.use_as_reply:
            if ctx.household is None:
                errors.append(
                    "use_as_reply: the household file could not be read; untick it or "
                    "fix the file first"
                )
            elif stale(posted):
                outlook.errors = [STALE]
                return await outlook_page(request, outlook, 409)
        if mailbox is None or errors:
            outlook.errors = errors
            return await outlook_page(request, outlook, 400)
        failure: str | None = None
        flow: Any = None
        try:
            flow = await asyncio.to_thread(start_flow, mailbox.client_id)
        except Exception as exc:  # noqa: BLE001 - only the class is shown
            failure = type(exc).__name__
        if failure is not None:
            outlook.errors = [f"Microsoft sign-in could not start ({failure}). Nothing was saved."]
            return await outlook_page(request, outlook, 502)
        pending = pending_from_flow(
            mailbox,
            flow,
            now=now().timestamp(),
            use_as_reply=outlook.use_as_reply,
            household_version=file_version(household_path),
        )
        del flow
        if pending is None:
            outlook.errors = [
                "Microsoft did not start a sign-in on its own sign-in address. Check the "
                "client ID and that the app allows public client flows. Nothing was saved."
            ]
            return await outlook_page(request, outlook, 502)
        key = household_key(ctx)
        try:
            await asyncio.to_thread(
                locked, key, lambda: write_pending(settings.data_dir, key, pending)
            )
        except LockHeld:
            outlook.errors = ["A sign-in step is already running; try again shortly."]
            return await outlook_page(request, outlook, 429)
        except OSError as exc:
            outlook.errors = [
                f"The sign-in could not be kept ({type(exc).__name__}). Nothing was saved."
            ]
            return await outlook_page(request, outlook, 500)
        return RedirectResponse("/settings/mailbox", status_code=303)

    @app.post("/settings/mailbox/outlook/cancel", response_class=HTMLResponse)
    async def cancel_outlook(request: Request) -> Response:
        await checked_form(request)
        key = household_key(context())
        try:
            await asyncio.to_thread(locked, key, lambda: clear_pending(settings.data_dir, key))
        except LockHeld:
            return await outlook_page(
                request,
                OutlookForm(errors=["A sign-in step is already running; try again shortly."]),
                429,
            )
        return RedirectResponse("/settings/mailbox", status_code=303)

    @app.post("/settings/mailbox/outlook/disconnect", response_class=HTMLResponse)
    async def disconnect_outlook_route(request: Request) -> Response:
        """Overwrite the stored Microsoft sign-in with one that holds no refresh token
        and drop any sign-in in progress. The SMTP and IMAP documents stay as they are,
        and without a sign-in an Outlook.com side is not set up."""
        await checked_form(request)
        if secret_store is None:
            outlook = OutlookForm(errors=["Disconnecting needs the mail Key Vault, on Azure."])
            return await outlook_page(request, outlook, 409)
        store = secret_store
        key = household_key(context())

        def change() -> None:
            # Under the pending sign-in's lock, so a Finish cannot save a new sign-in
            # between the two steps.
            disconnect_outlook(store)
            clear_pending(settings.data_dir, key)

        try:
            await asyncio.to_thread(locked, key, change)
        except LockHeld:
            outlook = OutlookForm(errors=["A sign-in step is already running; try again shortly."])
            return await outlook_page(request, outlook, 429)
        except MailVaultError as exc:
            outlook = OutlookForm(errors=[f"The mail vault refused the change: {exc}. Try again."])
            return await outlook_page(request, outlook, 502)
        return RedirectResponse("/settings/mailbox?disconnected=1", status_code=303)

    @app.post("/settings/mailbox/outlook/finish", response_class=HTMLResponse)
    async def finish_outlook(request: Request) -> Response:
        await checked_form(request)
        if secret_store is None:
            outlook = OutlookForm(errors=["Saving needs the mail Key Vault, on Azure."])
            return await outlook_page(request, outlook, 409)
        key = household_key(context())
        try:
            # Held until the end, so a double click cannot redeem the code twice.
            with exclusive(lock_path(settings.data_dir, key), wait=0, keep_fresh=True):
                return await finish_signin(request, key)
        except LockHeld:
            outlook = OutlookForm(errors=["A sign-in step is already running; try again shortly."])
            return await outlook_page(request, outlook, 429)

    async def finish_signin(request: Request, key: str) -> Response:
        """The Finish step, holding the pending sign-in's lock."""
        assert secret_store is not None
        pending, expired = await asyncio.to_thread(
            read_pending, settings.data_dir, key, now().timestamp()
        )
        if pending is None:
            why = "The sign-in expired" if expired else "No sign-in is waiting"
            outlook = OutlookForm(errors=[f"{why}. Press Connect Outlook to start again."])
            return await outlook_page(request, outlook, 409)
        box = pending.mailbox
        outlook = OutlookForm(
            client_id=box.client_id,
            sign_in=box.sign_in,
            from_address=box.from_address,
            folder=box.folder,
            authserv_id=box.authserv_id or "",
            use_as_reply=pending.use_as_reply,
        )
        if check_busy():
            # Before the poll: once Microsoft has redeemed the device code, a busy check
            # would throw its refresh token away. The sign-in is kept for another press.
            outlook.errors = [f"{CHECK_BUSY}. Nothing was saved; press Finish sign-in again."]
            return await outlook_page(request, outlook, 429)
        failure: str | None = None
        result: Any = None
        try:
            result = await asyncio.to_thread(poll, pending)
        except Exception as exc:  # noqa: BLE001 - only the class is shown
            failure = type(exc).__name__
        if failure is not None:
            outlook.errors = [f"Microsoft could not be asked ({failure}). Press Finish again."]
            return await outlook_page(request, outlook, 502)
        token = result.get("refresh_token") if isinstance(result, dict) else None
        if not isinstance(result, dict) or "access_token" not in result:
            code = error_code(result)
            if code in ("authorization_pending", "slow_down"):
                # msal noted the attempt in the flow; keep it for the next press.
                await asyncio.to_thread(write_pending, settings.data_dir, key, pending)
                return await outlook_page(request, outlook, 200, not_yet=True)
            await asyncio.to_thread(clear_pending, settings.data_dir, key)
            outlook.errors = [
                f"The sign-in did not finish ({code}). Nothing was saved; press Connect "
                "Outlook to start again."
            ]
            return await outlook_page(request, outlook, 400, hint=OUTLOOK_HINTS.get(code))
        # The device code is spent: whatever happens next, the sign-in is over.
        await asyncio.to_thread(clear_pending, settings.data_dir, key)
        claims = result.get("id_token_claims")
        who = claims.get("preferred_username") if isinstance(claims, dict) else None
        del result
        if not isinstance(who, str) or who.strip().lower() != box.sign_in.lower():
            outlook.errors = [
                "Microsoft signed in another account than the sign-in address entered. "
                "Nothing was saved; sign in with that account."
            ]
            return await outlook_page(request, outlook, 400)
        if not isinstance(token, str) or not token:
            outlook.errors = [
                "Microsoft gave no refresh token: the app registration needs the "
                "offline_access permission. Nothing was saved."
            ]
            return await outlook_page(request, outlook, 400)
        mailbox: OutlookMailbox = dataclasses.replace(box, refresh_token=token)
        del token
        tokens = TokenProvider(mailbox.grant, app_factory=microsoft)
        try:
            checked = await mail_check(mailbox, tokens)
        except CheckBusy as exc:
            outlook.errors = [f"{exc}. Nothing was saved; connect Outlook again."]
            return await outlook_page(request, outlook, 429)
        if not checked.ok:
            failures = [
                {"side": side, "error": error, "hint": OUTLOOK_HINTS.get(error)}
                for side, error in (
                    ("Microsoft sign-in", checked.token),
                    ("SMTP", checked.smtp),
                    ("IMAP", checked.imap),
                )
                if error is not None
            ]
            outlook.errors = ["The connection check failed. Nothing was saved."]
            return await outlook_page(request, outlook, 400, failures=failures)
        # The check may have been handed a new refresh token: save the newest.
        mailbox = dataclasses.replace(mailbox, refresh_token=tokens.grant.refresh_token)
        del tokens
        try:
            await asyncio.to_thread(save_outlook, secret_store, mailbox)
        except MailVaultError as exc:
            again = "" if exc.hint else " Connect Outlook again."
            outlook.errors = [f"The mail vault refused the change: {exc}.{again}"]
            return await outlook_page(request, outlook, 502)
        del mailbox
        target = "/settings/mailbox?saved=1"
        household = context().household if pending.use_as_reply else None
        if household is not None and household.contact_email != box.from_address:
            if file_version(household_path) != pending.household_version:
                target += "&reply=kept"
            else:
                reply = HouseholdForm(household.residence_state, box.from_address)
                updated, _ = apply_household(household, reply)
                if updated is not None:
                    write(updated)
        return RedirectResponse(target, status_code=303)

    # --- run now and schedule ---------------------------------------------------------

    def read_settings(ctx: Context) -> tuple[HouseholdSettings | None, str | None]:
        if ctx.household is None:
            return None, None
        try:
            return load_settings(settings.data_dir, ctx.household.id), None
        except SettingsError as exc:
            return None, f"The settings file could not be used: {exc}."
        except OSError as exc:
            return None, f"The settings file could not be read ({type(exc).__name__})."

    def request_rows(stored: HouseholdSettings | None, at: datetime) -> list[dict[str, Any]]:
        """Each kind of work's request as the page shows it: when, and whether it waits
        for the next check or is too old and will be dropped."""
        rows: list[dict[str, Any]] = []
        if stored is None:
            return rows
        for work in WORK_LABELS.values():
            state = stored.request(work, at)
            if state is not None:
                rows.append({"work": work, "at": _when(stored.requested_at(work)), "state": state})
        return rows

    def run_rows(stored: HouseholdSettings | None, at: datetime) -> list[dict[str, Any]]:
        """Each kind of work's last run as the page shows it: when it started and how it
        ended (finished with an exit code, still running, did not finish, or a start
        time that is not valid)."""
        rows: list[dict[str, Any]] = []
        for work in RUN_WORKS:
            if stored is None:
                rows.append({"work": work, "state": "never"})
                continue
            rows.append(
                {
                    "work": work,
                    "state": stored.run_state(work, at),
                    "started": _when(stored.started_at(work)),
                    "finished": _when(stored.finished_at(work)),
                    "exit": stored.exit_code(work),
                }
            )
        return rows

    def run_page(
        request: Request,
        status: int = 200,
        *,
        errors: list[str] | None = None,
        **extra: Any,
    ) -> Response:
        ctx = context()
        stored, problem = read_settings(ctx)
        at = now()
        data = {
            "ctx": ctx,
            "stored": stored,
            "settings_problem": problem,
            "choices": SCHEDULE_CHOICES,
            "version": stored.owner_version() if stored else "none",
            "runs": run_rows(stored, at),
            "timeout_minutes": int(JOB_TIMEOUT.total_seconds() // 60),
            "daily_limit": DAILY_LIMIT,
            "requests": request_rows(stored, at),
            "next_cycle": stored.next_cycle_on(at) if stored else None,
            "local": web.auth is AuthMode.LOCAL,
            "check_minutes": int(CHECK_INTERVAL.total_seconds() // 60),
            "interval_minutes": int(START_INTERVAL.total_seconds() // 60),
            "request_hours": int(REQUEST_TTL.total_seconds() // 3600),
            "errors": errors or [],
            **extra,
        }
        return render(request, "run.html", data, status_code=status)

    @app.get("/run", response_class=HTMLResponse)
    async def run_now(request: Request) -> Response:
        saved = request.query_params.get("saved") == "1"
        requested = request.query_params.get("requested")
        return run_page(request, saved=saved, requested=WORK_LABELS.get(requested or ""))

    @app.post("/run/schedule", response_class=HTMLResponse)
    async def save_schedule(request: Request) -> Response:
        posted = await checked_form(request)
        ctx = context()
        if ctx.household is None:
            return RedirectResponse("/run", status_code=303)
        choice = posted.get("schedule", "")
        if choice not in {c for c, _, _ in SCHEDULE_CHOICES}:
            return run_page(request, 400, errors=["schedule: choose off, weekly or monthly"])
        stored, problem = read_settings(ctx)
        if stored is None:
            return run_page(request, 409, errors=[f"{problem} Nothing was saved."])
        if posted.get("version") != stored.owner_version():
            return run_page(
                request,
                409,
                errors=["The schedule changed since this page was loaded. Nothing was saved."],
            )
        household_id = ctx.household.id

        def change(current: HouseholdSettings) -> HouseholdSettings:
            # Only the owner's field changes; requests and start times are kept as they are.
            return current.model_copy(update={"schedule": Schedule(choice)})

        try:
            await asyncio.to_thread(
                update_settings, settings.data_dir, household_id, change, now=now()
            )
        except SettingsError as exc:
            return run_page(request, 409, errors=[f"{exc}. Nothing was saved."])
        except OSError as exc:
            return run_page(
                request,
                500,
                errors=[
                    f"The settings file could not be written ({type(exc).__name__}). "
                    "Nothing was saved."
                ],
            )
        return RedirectResponse("/run?saved=1", status_code=303)

    async def request_work(request: Request, work: Work) -> Response:
        """Write a request for ``work`` into the settings file: the time, nothing else.
        The posted form carries the CSRF token only; nothing in it is read. No job is
        started here: the main job's next check honours the request."""
        await checked_form(request)
        ctx = context()
        if ctx.household is None:
            return run_page(
                request, 409, errors=["The household file is needed. Nothing was requested."]
            )
        household_id = ctx.household.id
        field = REQUEST_FIELD[work]
        async with request_lock:
            at = now()
            try:
                stored = await asyncio.to_thread(load_settings, settings.data_dir, household_id)
            except (SettingsError, OSError) as exc:
                reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
                return run_page(
                    request,
                    409,
                    errors=[
                        f"The settings file could not be read ({reason}). Nothing was requested."
                    ],
                )
            last = max(
                (t for t in (stored.requested_at(work), stored.started_at(work)) if t),
                default=None,
            )
            if recent(last, at):
                minutes = int(START_INTERVAL.total_seconds() // 60)
                return run_page(
                    request,
                    429,
                    errors=[
                        f"A {work} was requested or started less than {minutes} minutes ago "
                        f"({_when(last)}). Nothing was requested; try again later."
                    ],
                )
            if stored.request(work, at) == "pending":
                return run_page(
                    request,
                    409,
                    errors=[
                        f"A {work} was already requested at {_when(stored.requested_at(work))} "
                        "and is waiting for the next check. Nothing changed."
                    ],
                )
            try:
                await asyncio.to_thread(
                    update_settings,
                    settings.data_dir,
                    household_id,
                    lambda s: s.model_copy(update={field: at}),
                    now=at,
                )
            except (SettingsError, OSError) as exc:
                reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
                return run_page(
                    request,
                    500,
                    errors=[
                        f"The settings file could not be written ({reason}). Nothing was requested."
                    ],
                )
        return RedirectResponse(f"/run?requested={work}", status_code=303)

    @app.post("/run/cycle", response_class=HTMLResponse)
    async def request_cycle(request: Request) -> Response:
        return await request_work(request, "cycle")

    @app.post("/run/inbox", response_class=HTMLResponse)
    async def request_inbox(request: Request) -> Response:
        return await request_work(request, "inbox")

    # --- sending: the household's key of the send gate, after the letter previews -----

    def who_turned_on(request: Request) -> str:
        """``owner`` on loopback; otherwise 12 hex characters of a hash of the signed-in
        principal id, so the settings file never holds the id itself."""
        if web.auth is AuthMode.LOCAL:
            return "owner"
        return hashlib.sha256(principal(request).encode()).hexdigest()[:12]

    def wording_of(stored: HouseholdSettings | None) -> LetterWording:
        return stored.wording if stored is not None else LetterWording()

    def preview_of(ctx: Context, stored: HouseholdSettings | None) -> Any:
        """The letters as a run composes them: the brokers off by choice or by default
        and the wording (the same inputs as the send gate's fingerprint)."""
        assert ctx.household is not None
        off = stored.brokers_off(ctx.brokers) if stored else default_off_ids(ctx.brokers)
        return build_preview(ctx.household, ctx.brokers, off, wording_of(stored))

    def sending_page(
        request: Request, status: int = 200, *, errors: list[str] | None = None, **extra: Any
    ) -> Response:
        ctx = context()
        stored, problem = read_settings(ctx)
        preview = None
        if ctx.household is not None:
            preview = preview_of(ctx, stored)
        data = {
            "ctx": ctx,
            "stored": stored,
            "settings_problem": problem,
            "gate": gate_for(ctx),
            "preview": preview,
            "daily_limit": DAILY_LIMIT,
            "version": preview.version if preview else "none",
            "requested_at": _when(stored.sending_requested_at) if stored else None,
            "errors": errors or [],
            **extra,
        }
        return render(request, "sending.html", data, status_code=status)

    @app.get("/sending", response_class=HTMLResponse)
    async def sending(request: Request) -> Response:
        changed = request.query_params.get("changed")
        return sending_page(request, changed=changed if changed in ("on", "off") else None)

    class LettersChanged(Exception):
        """The letters under the lock are not the ones the owner read."""

    async def set_household_key(
        household_id: str, on: bool, by: str | None, at: datetime, read: str | None = None
    ) -> None:
        """Set the household's key. Turning it on needs ``read``, the version of the
        letters the owner read: it is checked again under the settings lock, against
        letters built from the household file, the catalog and these settings as they
        are then, and stored as ``sending_fingerprint``. Raises LettersChanged."""

        def change(current: HouseholdSettings) -> HouseholdSettings:
            fingerprint = None
            if on:
                if current.notes:
                    raise LettersChanged
                fresh = context()
                if fresh.household is None or fresh.household.id != household_id:
                    raise LettersChanged
                fingerprint = fingerprint_for(fresh.household, fresh.brokers, current)
                if fingerprint != read:
                    raise LettersChanged
            # Only the household's key; everything else is kept as it is.
            return current.model_copy(
                update={
                    "sending_requested": on,
                    "sending_requested_at": at if on else None,
                    "sending_requested_by": by if on else None,
                    "sending_fingerprint": fingerprint,
                }
            )

        await asyncio.to_thread(update_settings, settings.data_dir, household_id, change, now=at)

    @app.post("/sending/on", response_class=HTMLResponse)
    async def sending_on(request: Request) -> Response:
        posted = await checked_form(request)
        ctx = context()
        if ctx.household is None:
            return sending_page(
                request, 409, errors=["The household file is needed. Nothing changed."]
            )
        if posted.get("read_previews") != "yes":
            return sending_page(
                request,
                400,
                errors=[
                    "read_previews: tick “I have read the letter previews above” to "
                    "turn your switch on. Nothing changed."
                ],
            )
        stored, problem = read_settings(ctx)
        if stored is None:
            return sending_page(request, 409, errors=[f"{problem} Nothing changed."])
        if stored.notes:
            # A write would make the broken choice's default stick and keep the key off.
            return sending_page(
                request,
                409,
                errors=[
                    "A choice in the settings file is not valid (see above). Save the "
                    "Brokers and Letters settings again first. Nothing changed."
                ],
            )
        current = preview_of(ctx, stored)
        if posted.get("version") != current.version:
            return sending_page(
                request,
                409,
                errors=[
                    "The letters changed since this page was loaded. Read the previews "
                    "below again. Nothing changed."
                ],
            )
        try:
            await set_household_key(
                ctx.household.id, True, who_turned_on(request), now(), current.version
            )
        except LettersChanged:
            # A save of the family, brokers or wording landed after the check above.
            return sending_page(
                request,
                409,
                errors=[
                    "The letters changed since this page was loaded. Read the previews "
                    "below again. Nothing changed."
                ],
            )
        except (SettingsError, OSError) as exc:
            reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
            return sending_page(
                request,
                500,
                errors=[f"The settings file could not be written ({reason}). Nothing changed."],
            )
        return RedirectResponse("/sending?changed=on", status_code=303)

    @app.post("/sending/off", response_class=HTMLResponse)
    async def sending_off(request: Request) -> Response:
        """Always allowed: nothing in the form is read but the CSRF token."""
        await checked_form(request)
        ctx = context()
        if ctx.household is None:
            return sending_page(
                request, 409, errors=["The household file is needed. Nothing changed."]
            )
        try:
            await set_household_key(ctx.household.id, False, None, now())
        except (SettingsError, OSError) as exc:
            reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
            return sending_page(
                request,
                500,
                errors=[
                    f"The settings file could not be written ({reason}). While it cannot be "
                    "read your switch counts as off, so nothing is sent."
                ],
            )
        return RedirectResponse("/sending?changed=off", status_code=303)

    # --- sightings: the household's key of listing search, and the history ----------------

    SEARCH_RULE = (
        "Adults with consent self or agreed are searched every 30 days; minors are never searched."
    )

    def sightings_page(
        request: Request, status: int = 200, *, errors: list[str] | None = None, **extra: Any
    ) -> Response:
        ctx = context()
        stored, problem = read_settings(ctx)
        gate = search_gate(settings.search_enabled, stored, problem)
        people: dict[str, PersonSearch] = {}
        found: list[Sighting] = []
        file_problem = None
        if ctx.household is not None:
            try:
                data = SightingStore(settings.data_dir, ctx.household.id).load()
                people = {p.person_id: p for p in data.people}
                found = list(data.sightings)
            except SightingsError:
                file_problem = "The sightings file could not be read, so no history is shown."
        names = {b.id: b.name for b in ctx.brokers}
        rows: list[dict[str, Any]] = []
        for m in ctx.household.members if ctx.household else []:
            row: dict[str, Any] = {"member": m, "reason": None, "table": None}
            if m.consent is Consent.GUARDIAN:
                row["reason"] = "not searched: a minor, never searched"
            elif m.consent is Consent.NONE:
                row["reason"] = "not searched: no consent recorded"
            else:
                if not m.addresses:
                    row["reason"] = "not searched: no address"
                person = people.get(m.id)
                row["last_searched"] = _when(person.last_searched_at) if person else None
                row["last_attempt"] = _when(person.last_attempt_at) if person else None
                row["table"] = [
                    {
                        "broker": names.get(s.broker_id, s.broker_id),
                        "label": s.label.value,
                        "first_seen": _when(s.first_seen),
                        "last_seen": _when(s.last_seen),
                        "status": _sighting_status_text(s),
                        "url": s.url,
                    }
                    for s in found
                    if s.person_id == m.id
                ]
            rows.append(row)
        data_ = {
            "ctx": ctx,
            "stored": stored,
            "settings_problem": problem,
            "search": gate,
            "search_notes": stored.search_notes if stored else [],
            "requested_at": _when(stored.search_requested_at) if stored else None,
            "rule": SEARCH_RULE,
            "file_problem": file_problem,
            "rows": rows,
            "errors": errors or [],
            **extra,
        }
        return render(request, "sightings.html", data_, status_code=status)

    @app.get("/sightings", response_class=HTMLResponse)
    async def sightings(request: Request) -> Response:
        changed = request.query_params.get("changed")
        return sightings_page(
            request, changed=changed if changed in ("on", "off", "off_sending") else None
        )

    class SearchBlocked(Exception):
        """The settings file holds a broken owner choice: turning search on is refused."""

    async def set_search_key(household_id: str, on: bool, by: str | None, at: datetime) -> None:
        def change(current: HouseholdSettings) -> HouseholdSettings:
            if on and current.notes:
                raise SearchBlocked
            return current.model_copy(
                update={
                    "search_requested": on,
                    "search_requested_at": at if on else None,
                    "search_requested_by": by if on else None,
                }
            )

        await asyncio.to_thread(update_settings, settings.data_dir, household_id, change, now=at)

    @app.post("/sightings/on", response_class=HTMLResponse)
    async def sightings_on(request: Request) -> Response:
        await checked_form(request)  # nothing typed is read but the CSRF token
        ctx = context()
        if ctx.household is None:
            return sightings_page(
                request, 409, errors=["The household file is needed. Nothing changed."]
            )
        stored, problem = read_settings(ctx)
        if stored is None:
            return sightings_page(request, 409, errors=[f"{problem} Nothing changed."])
        blocked = [
            "A choice in the settings file is not valid (see Sending). Save the "
            "Brokers and Letters settings again first. Nothing changed."
        ]
        if stored.notes:
            # A write would make the broken choice's default stick.
            return sightings_page(request, 409, errors=blocked)
        try:
            await set_search_key(ctx.household.id, True, who_turned_on(request), now())
        except SearchBlocked:
            return sightings_page(request, 409, errors=blocked)
        except (SettingsError, OSError) as exc:
            reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
            return sightings_page(
                request,
                500,
                errors=[f"The settings file could not be written ({reason}). Nothing changed."],
            )
        return RedirectResponse("/sightings?changed=on", status_code=303)

    @app.post("/sightings/off", response_class=HTMLResponse)
    async def sightings_off(request: Request) -> Response:
        """Always allowed: nothing in the form is read but the CSRF token."""
        await checked_form(request)
        ctx = context()
        if ctx.household is None:
            return sightings_page(
                request, 409, errors=["The household file is needed. Nothing changed."]
            )
        before, _ = read_settings(ctx)
        # A write over a broken owner choice also turns the sending switch off.
        also = bool(before and before.notes and before.sending_requested)
        try:
            await set_search_key(ctx.household.id, False, None, now())
        except (SettingsError, OSError) as exc:
            reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
            return sightings_page(
                request,
                500,
                errors=[
                    f"The settings file could not be written ({reason}). While it cannot be "
                    "read your switch counts as off, so nothing is searched."
                ],
            )
        return RedirectResponse(
            "/sightings?changed=" + ("off_sending" if also else "off"), status_code=303
        )

    def turn_off_if(changed: bool, current: HouseholdSettings) -> dict[str, Any]:
        """The update that turns the household's key off when the letters changed, so the
        owner reads the new previews before any of them can go."""
        if not changed or not current.sending_requested:
            return {}
        return {
            "sending_requested": False,
            "sending_requested_at": None,
            "sending_requested_by": None,
            "sending_fingerprint": None,
        }

    # --- settings: brokers --------------------------------------------------------------

    def brokers_page(
        request: Request, status: int = 200, *, errors: list[str] | None = None, **extra: Any
    ) -> Response:
        ctx = context()
        stored, problem = read_settings(ctx)
        off = stored.brokers_off(ctx.brokers) if stored else default_off_ids(ctx.brokers)
        groups = []
        for tier, title in TIER_GROUPS:
            rows = [
                {"broker": b, "on": b.id not in off, "channel": channel_label(b)}
                for b in ctx.brokers
                if b.tier is tier
            ]
            if rows:
                groups.append({"tier": str(tier), "title": title, "rows": rows})
        data = {
            "ctx": ctx,
            "stored": stored,
            "groups": groups,
            "settings_problem": problem,
            "version": stored.owner_version(BROKER_FIELDS) if stored else "none",
            "errors": errors or [],
            **extra,
        }
        return render(request, "settings_brokers.html", data, status_code=status)

    @app.get("/settings/brokers", response_class=HTMLResponse)
    async def broker_settings(request: Request) -> Response:
        saved = request.query_params.get("saved")
        return brokers_page(request, saved=saved if saved in ("1", "off") else None)

    @app.post("/settings/brokers", response_class=HTMLResponse)
    async def save_broker_settings(request: Request) -> Response:
        ctx = context()
        posted = await checked_form(request, MAX_FORM_FIELDS + len(ctx.brokers))
        if ctx.household is None:
            return RedirectResponse("/settings/brokers", status_code=303)
        if not ctx.brokers:
            return brokers_page(
                request, 409, errors=["The broker catalog could not be read. Nothing was saved."]
            )
        known = {b.id for b in ctx.brokers}
        ticked = set()
        for key, value in posted.items():
            if not key.startswith("broker_"):
                continue
            broker_id = key.removeprefix("broker_")
            if broker_id not in known or value != "on":
                # Names the rule only: the posted key is not echoed.
                return brokers_page(
                    request,
                    400,
                    errors=["brokers: only catalog brokers can be chosen. Nothing was saved."],
                )
            ticked.add(broker_id)
        stored, problem = read_settings(ctx)
        if stored is None:
            return brokers_page(request, 409, errors=[f"{problem} Nothing was saved."])
        if posted.get("version") != stored.owner_version(BROKER_FIELDS):
            return brokers_page(
                request,
                409,
                errors=[
                    "The broker choices changed since this page was loaded. Nothing was saved."
                ],
            )
        household_id = ctx.household.id
        turned_off = False

        def change(current: HouseholdSettings) -> HouseholdSettings:
            nonlocal turned_off
            # Ids the catalog no longer lists stay off, so a broker that comes back does too.
            defaults = default_off_ids(ctx.brokers)
            gone_off = {x for x in current.disabled_brokers if x not in known}
            gone_opted = {x for x in current.enabled_brokers if x not in known}
            chosen = {
                "disabled_brokers": sorted(((known - ticked) - defaults) | gone_off),
                "enabled_brokers": sorted((ticked & defaults) | gone_opted),
            }
            new = current.model_copy(update=chosen)
            # A change is what the letters would show: who is off, or who gets a letter.
            changed = new.brokers_off(ctx.brokers) != current.brokers_off(ctx.brokers)
            update = turn_off_if(changed, current)
            turned_off = bool(update)
            return new.model_copy(update=update)

        try:
            await asyncio.to_thread(
                update_settings, settings.data_dir, household_id, change, now=now()
            )
        except (SettingsError, OSError) as exc:
            reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
            return brokers_page(
                request,
                500,
                errors=[f"The settings file could not be written ({reason}). Nothing was saved."],
            )
        return RedirectResponse(
            f"/settings/brokers?saved={'off' if turned_off else '1'}", status_code=303
        )

    # --- settings: letters --------------------------------------------------------------

    def letters_page(
        request: Request,
        status: int = 200,
        *,
        intro: str | None = None,
        closing: str | None = None,
        shown: LetterWording | None = None,
        errors: list[str] | None = None,
        **extra: Any,
    ) -> Response:
        ctx = context()
        stored, problem = read_settings(ctx)
        saved_wording = wording_of(stored)
        wording = shown or saved_wording
        sample = None
        guardian = None
        if ctx.household is not None:
            person = example_person(ctx.household)
            if person is not None:
                sample = sample_letter(ctx.household, person, wording)
            for m in ctx.household.members:
                if m.consent is Consent.GUARDIAN and m.id != person:
                    guardian = sample_letter(ctx.household, m.id, wording)
                    break
        data = {
            "ctx": ctx,
            "stored": stored,
            "settings_problem": problem,
            "intro": (saved_wording.intro or "") if intro is None else intro,
            "closing": (saved_wording.closing or "") if closing is None else closing,
            "sample": sample,
            "guardian": guardian,
            "previewing": shown is not None,
            "version": stored.owner_version(LETTER_FIELDS) if stored else "none",
            "max_chars": MAX_CHARS,
            "max_lines": MAX_LINES,
            "errors": errors or [],
            **extra,
        }
        return render(request, "settings_letters.html", data, status_code=status)

    @app.get("/settings/letters", response_class=HTMLResponse)
    async def letter_settings(request: Request) -> Response:
        saved = request.query_params.get("saved")
        return letters_page(request, saved=saved if saved in ("1", "off") else None)

    @app.post("/settings/letters", response_class=HTMLResponse)
    async def save_letter_settings(request: Request) -> Response:
        posted = await checked_form(request)
        ctx = context()
        if ctx.household is None:
            return RedirectResponse("/settings/letters", status_code=303)
        intro, closing = posted.get("letter_intro", ""), posted.get("letter_closing", "")
        wording, errors = check_wording(intro, closing)
        if errors:
            return letters_page(request, 400, intro=intro, closing=closing, errors=errors)
        if posted.get("action") == "preview":
            # Shown, not saved: the same letter a save would give.
            return letters_page(request, intro=intro, closing=closing, shown=wording)
        stored, problem = read_settings(ctx)
        if stored is None:
            return letters_page(
                request, 409, intro=intro, closing=closing, errors=[f"{problem} Nothing was saved."]
            )
        if posted.get("version") != stored.owner_version(LETTER_FIELDS):
            return letters_page(
                request,
                409,
                intro=intro,
                closing=closing,
                errors=[
                    "The letter wording changed since this page was loaded. Nothing was saved."
                ],
            )
        household_id = ctx.household.id
        turned_off = False

        def change(current: HouseholdSettings) -> HouseholdSettings:
            nonlocal turned_off
            new = {"letter_intro": wording.intro, "letter_closing": wording.closing}
            changed = new != {
                "letter_intro": current.letter_intro,
                "letter_closing": current.letter_closing,
            }
            update = turn_off_if(changed, current)
            turned_off = bool(update)
            return current.model_copy(update={**new, **update})

        try:
            await asyncio.to_thread(
                update_settings, settings.data_dir, household_id, change, now=now()
            )
        except (SettingsError, OSError) as exc:
            reason = str(exc) if isinstance(exc, SettingsError) else type(exc).__name__
            return letters_page(
                request,
                500,
                intro=intro,
                closing=closing,
                errors=[f"The settings file could not be written ({reason}). Nothing was saved."],
            )
        return RedirectResponse(
            f"/settings/letters?saved={'off' if turned_off else '1'}", status_code=303
        )

    @app.get("/brokers", response_class=HTMLResponse)
    async def brokers(request: Request) -> Response:
        ctx = context()
        status = status_of(ctx)
        cells = status.cells if status else {}
        stored, _ = read_settings(ctx)
        disabled = stored.brokers_off(ctx.brokers) if stored else default_off_ids(ctx.brokers)
        with_status = {broker for (_person, broker) in cells}
        shown = [b for b in ctx.brokers if b.id not in disabled or b.id in with_status]
        data = {
            "ctx": ctx,
            "cells": cells,
            "disabled": disabled,
            "shown": shown,
            "hidden_count": len(ctx.brokers) - len(shown),
            "ledger_problem": status.ledger_problem if status else None,
        }
        return render(request, "brokers.html", data)

    @app.get("/inbox", response_class=HTMLResponse)
    async def inbox(request: Request) -> Response:
        ctx = context()
        counts: dict[str, Any] = {}
        if ctx.household is not None:
            lines, bad = read_evidence(
                EvidenceLog(settings.data_dir, ctx.household.id).path, ctx.household.id
            )
            counts = build_status(lines, bad).inbox
        names = {b.id: b.name for b in ctx.brokers}
        rows = sorted(counts.items(), key=lambda kv: (kv[0] == "", names.get(kv[0], kv[0])))
        data = {
            "ctx": ctx,
            "rows": rows,
            "names": names,
            "kinds": REPLY_KINDS,
            "links": LINK_STATUSES,
        }
        return render(request, "inbox.html", data)

    @app.get("/history", response_class=HTMLResponse)
    async def history(request: Request, page: int = 1) -> Response:
        ctx = context()
        rows: list[dict[str, Any]] = []
        pages = 1
        if ctx.household is not None:
            lines, _ = read_evidence(
                EvidenceLog(settings.data_dir, ctx.household.id).path, ctx.household.id
            )
            rows, pages = history_rows(lines, page)
        page = min(max(1, page), pages)
        data = {"ctx": ctx, "rows": rows, "page": page, "pages": pages}
        return render(request, "history.html", data)

    return Guard(app, web)
