"""Refuse cross-site writes: POST, PUT, PATCH and DELETE must come from our own pages.

The session cookie is SameSite=Lax, which already keeps it off most cross-site requests; this is
the second lock. A browser names the page a write came from in `Origin` (or, failing that,
`Referer`). The write goes through when that origin is

- WEB_ORIGIN or one of CSRF_TRUSTED_ORIGINS (comma list), or
- the host the request was sent to (`Host`, or `X-Forwarded-Host` set by the web proxy), so a
  firm's own domain in front of the same app works without listing it.

Requests that carry neither header are not from a browser page (curl, server-to-server webhooks,
tests) and go through, unless CSRF_REQUIRE_ORIGIN=1 and they carry the session cookie.
Paths in CSRF_EXEMPT_PATHS (comma list of prefixes, e.g. provider webhooks) are never checked.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict

from ..config import settings

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
REFUSED = "This request came from another website, so it was refused. Reload the page and try again."


ALWAYS_EXEMPT = ("/api/mail/events/", "/api/mail/unsubscribe/", "/api/inbound/hooks/", "/api/billing/webhook/",
                 "/api/whatsapp/hooks/")

class CsrfSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    csrf_trusted_origins: str = ""  # extra origins, e.g. https://app.example.in,https://admin.example.in
    csrf_exempt_paths: str = ""  # path prefixes never checked, e.g. /api/mail-events
    csrf_require_origin: bool = False  # refuse cookie-carrying writes that name no origin at all


def _origin_of(url: str | None) -> str | None:
    if not url:
        return None
    if url.strip() == "null":
        return "null"
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _host_of(origin: str) -> str:
    netloc = urlsplit(origin).netloc
    scheme = urlsplit(origin).scheme
    # compare with the default port dropped, as Host headers usually are
    for default, port in (("http", ":80"), ("https", ":443")):
        if scheme == default and netloc.endswith(port):
            return netloc[: -len(port)]
    return netloc


class CSRFMiddleware:
    def __init__(self, app, *, trusted: set[str] | None = None, exempt: tuple[str, ...] = (),
                 require_origin: bool = False, cookie_name: str | None = None):
        self.app = app
        self.trusted = trusted if trusted is not None else set()
        self.exempt = exempt
        self.require_origin = require_origin
        self.cookie_name = cookie_name

    def allowed(self, method: str, path: str, headers: dict[str, str]) -> bool:
        if method not in UNSAFE or any(path.startswith(p) for p in self.exempt):
            return True
        origin = _origin_of(headers.get("origin")) or _origin_of(headers.get("referer"))
        if origin is None:
            if not self.require_origin:
                return True
            cookies = headers.get("cookie", "")
            return not (self.cookie_name and f"{self.cookie_name}=" in cookies)
        if origin == "null":
            return False
        if origin in self.trusted:
            return True
        host = _host_of(origin)
        targets = {h.strip().lower() for h in headers.get("x-forwarded-host", "").split(",") if h.strip()}
        if headers.get("host"):
            targets.add(headers["host"].strip().lower())
        return host in targets

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in UNSAFE:
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if self.allowed(scope["method"], scope.get("path", ""), headers):
            await self.app(scope, receive, send)
            return
        body = json.dumps({"detail": REFUSED}).encode()
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


def trusted_origins(s: CsrfSettings | None = None) -> set[str]:
    s = s or CsrfSettings()
    out = {o for o in (_origin_of(x) for x in [settings.web_origin, *s.csrf_trusted_origins.split(",")]) if o and o != "null"}
    return out


def install(app) -> None:
    from ..security import COOKIE

    s = CsrfSettings()
    # provider webhooks and RFC 8058 one-click unsubscribe arrive with no Origin and no cookie;
    # signatures and signed tokens protect them instead
    exempt = ALWAYS_EXEMPT + tuple(p.strip() for p in s.csrf_exempt_paths.split(",") if p.strip())
    app.add_middleware(CSRFMiddleware, trusted=trusted_origins(s), exempt=exempt,
                       require_origin=s.csrf_require_origin, cookie_name=COOKIE)
