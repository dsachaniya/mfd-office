"""GET /api/public/tls-allowed?domain=<host>: Caddy's on-demand TLS "ask" hook.

Caddy asks before it requests a certificate for a host it has no certificate for; 200 means
"go ahead", anything else means "refuse". Without the hook anyone could point a domain at the
server and make it request certificates until the CA rate-limits us.

A host is allowed when it is
- one of TLS_ALLOWED_HOSTS (comma list, exact names, e.g. "app.example.in,www.example.in"), or
- <slug>.<TLS_FIRM_DOMAIN> for an active firm with that link name (white-label subdomains).

Firm custom domains (their own names) need a column on firms first; until then they are refused.

The route lives here and is mounted by app/routers/public_tls.py (one import line), so this module
can be tested on its own. Only Caddy needs it; it reveals no more than /api/public/brand/{slug}.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Query
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select

from .deps import Db
from .models import Firm

HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")


class TlsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    tls_allowed_hosts: str = ""  # exact host names that always get a certificate
    tls_firm_domain: str = ""  # parent domain of firm subdomains, e.g. "example.in" -> demo-wealth.example.in

    def hosts(self) -> set[str]:
        return {h.strip().lower().rstrip(".") for h in self.tls_allowed_hosts.split(",") if h.strip()}

    def firm_domain(self) -> str:
        return self.tls_firm_domain.strip().lower().strip(".")


tls_settings = TlsSettings()
router = APIRouter()


def firm_slug_for(host: str, firm_domain: str) -> str | None:
    """'demo-wealth.example.in' with domain 'example.in' -> 'demo-wealth'; one label only."""
    if not firm_domain or not host.endswith("." + firm_domain):
        return None
    label = host[: -len(firm_domain) - 1]
    return label if label and "." not in label else None


def allowed(db, domain: str, settings: TlsSettings | None = None) -> bool:
    settings = settings or tls_settings
    host = (domain or "").strip().lower().rstrip(".")
    if not HOST.match(host):
        return False
    if host in settings.hosts():
        return True
    slug = firm_slug_for(host, settings.firm_domain())
    if slug is None:
        return False
    return db.scalar(select(Firm.id).where(Firm.slug == slug, Firm.is_active.is_(True))) is not None


@router.get("/public/tls-allowed", include_in_schema=False)
def tls_allowed(db: Db, domain: str = Query("", max_length=253)):
    if not allowed(db, domain):
        raise HTTPException(404, "Not a host this server serves")
    return {"ok": True}
