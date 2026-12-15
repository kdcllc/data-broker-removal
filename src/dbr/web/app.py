"""The owner's web UI: see and steer the agent for the family.

Server-rendered pages (FastAPI and Jinja2, autoescaped), plain HTML forms, no
JavaScript. It reads the same data directory and household file as the job.

What it never does: send anything, search a broker, open a link, or change the send
gate. Its only write is the household file (family members), done atomically with a
backup of the previous version in the data directory.
"""

from __future__ import annotations

from dataclasses import dataclass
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
from dbr.models import Broker, Household
from dbr.profiles import ProfileError, load_household, save_household
from dbr.search.flows import load_flows
from dbr.web.family import (
    CONSENT_CHOICES,
    LAST_MEMBER,
    MemberForm,
    apply_member,
    file_version,
    remove_member,
)
from dbr.web.security import Csrf, Guard, PersonIds
from dbr.web.settings import WebSettings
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


def create_app(
    settings: Settings,
    web: WebSettings | None = None,
    *,
    catalog: Path | None = None,
    flows: Path | None = None,
) -> Any:
    """Build the app. ``web`` defaults to ``WebSettings.from_env()``, which refuses to
    start in entra mode without ``DBR_WEB_SECRET``."""
    web = web or WebSettings.from_env()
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
