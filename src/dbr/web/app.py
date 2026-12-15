"""The owner's web UI: see and steer the agent for the family.

Server-rendered pages (FastAPI and Jinja2, autoescaped), plain HTML forms, no
JavaScript. It reads the same data directory and household file as the job.

What it never does: send anything, search a broker itself, open a link, start a job or
change the send gate. It writes three things: the household file (family members, state
of residence and reply address) and the household's settings file (the schedule and the
Run page's requests; see ``dbr.household_settings``), each atomically with a backup of
the previous version in the data directory; and the mailbox settings, to the mail Key
Vault only (never to disk), after a connection check that logs in to the mail servers
and leaves without sending or reading a message. A password is never shown back, logged
or kept on disk.

The Run page's two buttons only write a request (a time, nothing typed) into the
settings file, at most once in ten minutes each. The main job's ``dbr scheduled``
honours it at its next check, within 15 minutes. The web UI holds no Azure role on the
jobs and calls no Azure management API.
"""

from __future__ import annotations

import asyncio
import dataclasses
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

from dbr.catalog import load_catalog
from dbr.config import Settings
from dbr.evidence import EvidenceLog
from dbr.household_settings import (
    CHECK_INTERVAL,
    INTERVAL_DAYS,
    JOB_TIMEOUT,
    REQUEST_FIELD,
    REQUEST_TTL,
    START_INTERVAL,
    HouseholdSettings,
    Schedule,
    SettingsError,
    Work,
    load_settings,
    recent,
    update_settings,
)
from dbr.mail.check import CheckBusy, CheckResult, check_mailbox
from dbr.mail.vault import (
    IMAP_SECRET,
    SMTP_SECRET,
    MailboxSettings,
    MailVaultError,
    SecretStore,
    StoredMailbox,
    read_stored,
    same_servers,
    save_mailbox,
    store_for,
)
from dbr.models import Broker, Household
from dbr.profiles import ProfileError, load_household, save_household
from dbr.search.flows import load_flows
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
from dbr.web.security import Csrf, Guard, PersonIds
from dbr.web.settings import AuthMode, WebSettings
from dbr.web.status import LINK_STATUSES, REPLY_KINDS, build_status, history_rows, read_evidence

HERE = Path(__file__).parent
MAX_FORM_BYTES = 64 * 1024
MAX_FORM_FIELDS = 40

STATUS_LABELS = {
    "found": "found",
    "none": "none",
    "blocked": "blocked",
    "no_flow": "no flow",
    "error": "error",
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
}


@dataclass
class Context:
    """What a page reads, loaded fresh for each request."""

    household: Household | None
    household_error: str | None
    brokers: list[Broker]
    flows: set[str]


MailCheck = Callable[[MailboxSettings], Awaitable[CheckResult]]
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


def _when(at: datetime | None) -> str | None:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if at else None


def create_app(
    settings: Settings,
    web: WebSettings | None = None,
    *,
    catalog: Path | None = None,
    flows: Path | None = None,
    secret_store: SecretStore | None = None,
    mail_check: MailCheck = check_mailbox,
    clock: Callable[[], datetime] | None = None,
) -> Any:
    """Build the app. ``web`` defaults to ``WebSettings.from_env()``, which refuses to
    start in entra mode without ``DBR_WEB_SECRET``. ``secret_store`` defaults to the
    mail vault named by ``DBR_MAIL_VAULT_URI`` (none without it); ``mail_check`` to the
    real connection check; ``clock`` to the current UTC time. Tests pass fakes."""
    web = web or WebSettings.from_env()
    store_problem: str | None = None
    if secret_store is None:
        secret_store, store_problem = _mail_store(settings)
    now = clock or (lambda: datetime.now(UTC))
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
        try:
            flow_ids = set(load_flows(flows, brokers))
        except (OSError, ValueError):
            flow_ids = set()
        return Context(household, error, brokers, flow_ids)

    def principal(request: Request) -> str:
        return str(request.scope["state"]["principal"])

    def render(
        request: Request, template: str, data: dict[str, Any], status_code: int = 200
    ) -> Response:
        who = principal(request)
        cookie = request.cookies.get(csrf.cookie_name)
        token = csrf.token_from_cookie(cookie, who)
        new_cookie = None
        if token is None:
            token, new_cookie = csrf.new_cookie(who)
        page = {
            "csrf_token": token,
            "display_name": request.scope["state"].get("display_name"),
            "sending_enabled": settings.sending_enabled,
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

    async def checked_form(request: Request) -> Any:
        """The posted form, after the CSRF check. Refuses with 403 otherwise."""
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
                max_num_fields=MAX_FORM_FIELDS,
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

    # --- pages ---------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def overview(request: Request) -> Response:
        ctx = context()
        rows, status = [], None
        if ctx.household is not None:
            lines, bad = read_evidence(
                EvidenceLog(settings.data_dir, ctx.household.id).path, ctx.household.id
            )
            status = build_status(lines, bad)
            for m in ctx.household.members:
                rows.append({"member": m, "counts": status.people.get(m.id)})
        return render(request, "overview.html", {"ctx": ctx, "rows": rows, "status": status})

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
        sides = (("SMTP", SMTP_SECRET), ("IMAP", IMAP_SECRET))
        try:
            found = await asyncio.to_thread(secret_store.status, [n for _, n in sides])
        except MailVaultError as exc:
            return [], f"The mail vault could not be read ({exc.kind}). Nothing was changed."
        rows = []
        for side, name in sides:
            when = found.get(name)
            at = when.strftime("%Y-%m-%d %H:%M UTC") if when else None
            rows.append({"side": side, "name": name, "set": when is not None, "at": at})
        return rows, None

    async def mailbox_page(
        request: Request, form: MailboxForm, status: int = 200, **extra: Any
    ) -> Response:
        ctx = context()
        rows, problem = await vault_status()
        data = {
            "ctx": ctx,
            "form": form,
            "rows": rows,
            "store": secret_store is not None,
            "store_problem": store_problem,
            "vault_problem": problem,
            "gmail": GMAIL,
            "env_vars": MAIL_ENV_VARS,
            "version": file_version(household_path),
            **extra,
        }
        return render(request, "settings_mailbox.html", data, status_code=status)

    async def stored_mailbox() -> StoredMailbox:
        """Both sides as stored (raises MailVaultError). The values stay on the server:
        the form shows the servers and the address, never a password."""
        assert secret_store is not None
        return await asyncio.to_thread(read_stored, secret_store)

    @app.get("/settings/mailbox", response_class=HTMLResponse)
    async def mailbox_settings(request: Request) -> Response:
        saved = request.query_params.get("saved") == "1"
        form = MailboxForm()
        notes: list[str] = []
        if secret_store is not None:
            try:
                stored = await stored_mailbox()
            except MailVaultError as exc:
                notes.append(f"The stored settings could not be read ({exc.kind}).")
            else:
                form = MailboxForm.from_stored(stored)
                notes.extend(f"{p}; save the mailbox again." for p in stored.problems)
        return await mailbox_page(request, form, saved=saved, notes=notes)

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
        for work in WORK_LABELS.values():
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

    @app.get("/brokers", response_class=HTMLResponse)
    async def brokers(request: Request) -> Response:
        ctx = context()
        cells: dict[tuple[str, str], str] = {}
        if ctx.household is not None:
            lines, bad = read_evidence(
                EvidenceLog(settings.data_dir, ctx.household.id).path, ctx.household.id
            )
            cells = build_status(lines, bad).cells
        return render(request, "brokers.html", {"ctx": ctx, "cells": cells})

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
