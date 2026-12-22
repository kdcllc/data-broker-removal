"""Sign-in check, CSRF tokens, opaque person ids and security headers for the web UI.

Entra mode trusts ``X-MS-CLIENT-PRINCIPAL-ID`` only because Azure Container Apps
built-in authentication sits in front of the app: it signs the user in and strips any
``X-MS-*`` header a client sends. Ingress must reach the app only through it (see
``docs/DEPLOY.md``). The base64 ``X-MS-CLIENT-PRINCIPAL`` is read for the display name
in the header bar only, never for the decision.

Nothing here logs a header value, a name or a path with a query string.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from dbr.web.settings import AuthMode, WebSettings

log = logging.getLogger("dbr.web")

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

PRINCIPAL_ID_HEADER = b"x-ms-client-principal-id"
PRINCIPAL_HEADER = b"x-ms-client-principal"
CSP = "default-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
SECURITY_HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    # same-origin, not no-referrer: under no-referrer a browser sends "Origin: null"
    # and no Referer on every form post, which built-in sign-in (and same_origin below)
    # must refuse. same-origin still sends no referrer to any other site.
    (b"referrer-policy", b"same-origin"),
    (b"x-frame-options", b"DENY"),
    (b"cross-origin-opener-policy", b"same-origin"),
]
MAX_DISPLAY_NAME = 80


def _page(title: str, text: str) -> bytes:
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        f"<title>{title}</title></head>"
        f"<body><main><h1>{title}</h1><p>{text}</p></main></body></html>"
    ).encode()


BAD_HOST_PAGE = _page(
    "Bad request",
    "This address is not served here. Open the page at http://127.0.0.1 on this computer.",
)
FORBIDDEN_PAGE = _page(
    "Not allowed",
    "This page is for the household owner only. Sign in with the owner's account.",
)
ERROR_PAGE = _page("Something went wrong", "The page could not be shown. Nothing was changed.")
CROSS_SITE_PAGE = _page("Not allowed", "This form was sent from another site. Nothing was changed.")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def split_host(host: str) -> tuple[str, str] | None:
    """A Host header (or an Origin's authority) as (name, port); None when malformed."""
    host = host.strip().lower()
    if not host or any(c in host for c in "/@?#\\ "):
        return None
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return None
        name, rest = host[: end + 1], host[end + 1 :]
    else:
        name, _, port = host.partition(":")
        rest = f":{port}" if _ else ""
    port = rest[1:]
    if rest and (not rest.startswith(":") or not (port.isascii() and port.isdigit())):
        return None
    return name, port


def is_loopback_host(host: str | None) -> bool:
    """Local mode answers only to 127.0.0.1, localhost or [::1], on any port, so a
    DNS-rebinding page (attacker.test resolving to 127.0.0.1) gets nothing."""
    parts = split_host(host or "")
    return parts is not None and parts[0] in LOOPBACK_HOSTS


def same_origin(origin: str, scheme: str, host: str) -> bool:
    """Whether an Origin header names this very site: the scheme the browser used and
    the Host it sent."""
    scheme_part, sep, authority = origin.strip().lower().partition("://")
    if not sep or scheme_part != scheme:
        return False
    mine, theirs = split_host(host), split_host(authority)
    return mine is not None and theirs is not None and mine == theirs


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def display_name(encoded: str | None) -> str | None:
    """The ``name`` claim of ``X-MS-CLIENT-PRINCIPAL``, for display only."""
    if not encoded or len(encoded) > 16384:
        return None
    try:
        data = json.loads(base64.b64decode(encoded, validate=False))
    except (binascii.Error, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    wanted = {"name", str(data.get("name_typ") or "name")}
    for claim in data.get("claims") or []:
        if isinstance(claim, dict) and claim.get("typ") in wanted and claim.get("val"):
            name = "".join(c for c in str(claim["val"]) if c.isprintable())
            return name[:MAX_DISPLAY_NAME] or None
    return None


class Guard:
    """Outermost ASGI layer: sign-in check, security headers, and a plain error page
    for anything unexpected (only the exception's type is logged, never its text)."""

    def __init__(self, app: ASGIApp, web: WebSettings) -> None:
        self.app = app
        self.web = web

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})  # no websockets here
            return
        if scope["type"] != "http":
            return  # nothing else is served
        path = str(scope.get("path") or "")
        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = [
                    (k, v)
                    for k, v in message.get("headers") or []
                    if k.lower() not in {h for h, _ in SECURITY_HEADERS}
                    and k.lower() != b"cache-control"
                ]
                headers += SECURITY_HEADERS
                cache = b"private, max-age=3600" if path.startswith("/static/") else b"no-store"
                headers.append((b"cache-control", cache))
                message["headers"] = headers
            await send(message)

        host = _header(scope, b"host")
        if self.web.auth is AuthMode.LOCAL and not is_loopback_host(host):
            await self._plain(send_with_headers, 400, BAD_HOST_PAGE)
            return
        state = scope.setdefault("state", {})
        if self.web.auth is AuthMode.ENTRA:
            principal = (_header(scope, PRINCIPAL_ID_HEADER) or "").strip().lower()
            allowed = self.web.allowed_principal_ids
            if not principal or not allowed or principal not in allowed:
                # Fail closed: no header, an empty allow-list or anyone else.
                await self._plain(send_with_headers, 403, FORBIDDEN_PAGE)
                return
            state["principal"] = principal
            state["display_name"] = display_name(_header(scope, PRINCIPAL_HEADER))
        else:
            state["principal"] = "local"  # X-MS-* headers mean nothing here
            state["display_name"] = None
        if str(scope.get("method") or "GET").upper() not in SAFE_METHODS and self._cross_site(
            scope, host or ""
        ):
            await self._plain(send_with_headers, 403, CROSS_SITE_PAGE)
            return
        try:
            await self.app(scope, receive, send_with_headers)
        except Exception as exc:  # noqa: BLE001 - logged by type only, never its text
            log.error("web: unhandled %s", type(exc).__name__)
            if not started:
                await self._plain(send_with_headers, 500, ERROR_PAGE)

    def _cross_site(self, scope: Scope, host: str) -> bool:
        """A state-changing request from another site, on top of the CSRF token.

        ``Sec-Fetch-Site: cross-site`` is refused. An ``Origin`` header, when present,
        must be this site: in local mode ``http://`` and the loopback Host itself; in
        entra mode ``https://`` (TLS ends at the Container Apps ingress) and the Host."""
        if (_header(scope, b"sec-fetch-site") or "").strip().lower() == "cross-site":
            return True
        origin = _header(scope, b"origin")
        if origin is None:
            return False
        scheme = "http" if self.web.auth is AuthMode.LOCAL else "https"
        return not same_origin(origin, scheme, host)

    @staticmethod
    async def _plain(send: Send, status: int, body: bytes) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


# --- CSRF --------------------------------------------------------------------------------


class Csrf:
    """A per-session token in a signed cookie, bound to the signed-in principal.

    Each form carries the token; a POST passes only when the form's token equals the
    cookie's and the cookie's signature checks out for this principal."""

    def __init__(self, web: WebSettings) -> None:
        self.key = hashlib.sha256(b"dbr-web-csrf|" + web.secret.encode()).digest()
        self.secure = web.auth is not AuthMode.LOCAL
        # __Host- cookies must be Secure, Path=/ and carry no Domain.
        self.cookie_name = "__Host-dbr_csrf" if self.secure else "dbr_csrf"

    def _sig(self, principal: str, token: str) -> str:
        msg = f"{principal}|{token}".encode()
        return hmac.new(self.key, msg, hashlib.sha256).hexdigest()

    def token_from_cookie(self, cookie: str | None, principal: str) -> str | None:
        if not cookie or not cookie.isascii() or cookie.count(".") != 1:
            return None  # tokens and signatures are ASCII; anything else is forged
        token, sig = cookie.split(".")
        if not token or not hmac.compare_digest(
            sig.encode("ascii"), self._sig(principal, token).encode("ascii")
        ):
            return None
        return token

    def new_cookie(self, principal: str) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        return token, f"{token}.{self._sig(principal, token)}"

    def check(self, cookie: str | None, principal: str, submitted: str | None) -> bool:
        token = self.token_from_cookie(cookie, principal)
        if token is None or not submitted or not submitted.isascii():
            return False
        return hmac.compare_digest(token.encode("ascii"), submitted.encode("ascii"))


# --- opaque person ids ----------------------------------------------------------------------


class PersonIds:
    """Opaque, per-secret ids for URLs, so no person id (often a name) is in a URL."""

    def __init__(self, web: WebSettings) -> None:
        self.key = hashlib.sha256(b"dbr-web-person|" + web.secret.encode()).digest()

    def token(self, household_id: str, person_id: str) -> str:
        msg = f"{household_id}|{person_id}".encode()
        return hmac.new(self.key, msg, hashlib.sha256).hexdigest()[:20]
