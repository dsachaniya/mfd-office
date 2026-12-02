"""Custom domains (white label): which firm a host name belongs to, DNS checks, TLS and CORS.

A firm adds a host name (Settings, Branding). It proves it controls the name with a TXT record

    _mfd-office.<hostname>   TXT   "mfd-office-verify=<token>"

and points the name at the platform with a CNAME (DOMAINS_CNAME_TARGET) or A records
(DOMAINS_SERVER_IPS). `check(db, row)` looks both up; the TXT record alone verifies the name. Once
verified, the name gets a certificate on demand (Caddy asks `tls_allowed`), resolves to the firm
(`firm_for_host`, used by /api/public/brand-by-host and the web proxy) and is an allowed origin
(`allowed_origins`, `DomainCORS`).

`<slug>.<TLS_FIRM_DOMAIN>` subdomains need no record: they follow the firm's link name (app/public_tls.py).

DNS lookups go through a resolver chosen by DOMAINS_DNS_MODE:
- "mock" (the default outside production): no network. Names ending in .test (a reserved name that
  can never exist in public DNS) behave as if the firm added both records correctly; anything else has
  no records unless a test puts some in `MOCK_RECORDS`. The settings page says it is simulated.
- "live": real lookups with dnspython, DOMAINS_DNS_TIMEOUT seconds each.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.middleware.cors import CORSMiddleware

from .. import public_tls
from ..config import settings
from ..model_parts.domains import FirmDomain
from ..models import Arn, Firm

log = logging.getLogger(__name__)

TXT_PREFIX = "mfd-office-verify="
MOCK_SUFFIX = ".test"
# names a firm may never claim: they are ours, or not real host names
RESERVED_SUFFIXES = (".localhost", ".local", ".internal", ".invalid", ".arpa")
LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class DomainSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="DOMAINS_", extra="ignore")

    dns_mode: str = "mock"  # mock | live
    cname_target: str = ""  # the name clients' domains CNAME to, e.g. clients.mfdoffice.in
    server_ips: str = ""  # comma list of the platform's public IPs, for apex names that cannot CNAME
    txt_label: str = "_mfd-office"  # where the TXT record goes: <txt_label>.<hostname>
    dns_timeout: float = 3.0
    max_per_firm: int = 3
    claim_days: int = 7  # an unverified claim older than this gives way to another firm adding the name
    stop_checking_days: int = 30  # unverified names older than this are no longer checked by the job
    recheck_minutes: int = 10  # the job skips names checked more recently than this
    cache_seconds: int = 60  # allowed_origins() cache

    def ips(self) -> set[str]:
        return {ip.strip() for ip in self.server_ips.split(",") if ip.strip()}

    def target(self) -> str:
        return self.cname_target.strip().lower().rstrip(".")

    def problems(self, env: str) -> list[str]:
        """Production must-haves (for app/settings_guard.feature_problems)."""
        if env.lower() != "prod":
            return []
        found = []
        if self.dns_mode != "live":
            found.append("DOMAINS_DNS_MODE must be live in production: firms' domains are checked in real DNS")
        if not self.target() and not self.ips():
            found.append("Set DOMAINS_CNAME_TARGET (or DOMAINS_SERVER_IPS): firms are told where to point their domain")
        return found


domain_settings = DomainSettings()


# ---------------------------------------------------------------- host names

class BadHost(ValueError):
    """A host name a firm may not use; the message is shown to the user."""


def normalise_host(value: str) -> str:
    """'https://Wealth.Agent.in/login' -> 'wealth.agent.in' (IDNA for non-ASCII names). Raises BadHost."""
    raw = (value or "").strip().lower()
    raw = re.sub(r"^[a-z][a-z0-9+.-]*://", "", raw)  # a pasted URL
    raw = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in raw:
        raise BadHost("Enter just the address, like wealth.yourfirm.in")
    if raw.startswith("[") or raw.count(":") > 1:
        raise BadHost("Use a name, not an IP address")
    raw = raw.split(":", 1)[0].rstrip(".")
    if not raw:
        raise BadHost("Enter the address, like wealth.yourfirm.in")
    try:
        ipaddress.ip_address(raw)
    except ValueError:
        pass
    else:
        raise BadHost("Use a name, not an IP address")
    try:
        host = raw.encode("idna").decode("ascii")
    except UnicodeError:
        raise BadHost("That is not a valid web address") from None
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or not all(LABEL.match(label) for label in labels) or labels[-1].isdigit():
        raise BadHost("That is not a valid web address. Use a name like wealth.yourfirm.in")
    return host


def platform_hosts() -> set[str]:
    """Names that belong to the platform itself, never to a firm."""
    out = set(public_tls.tls_settings.hosts())
    for origin in (settings.web_origin,):
        host = _host_of_origin(origin)
        if host:
            out.add(host)
    target = domain_settings.target()
    if target:
        out.add(target)
    return out


def claim_problem(host: str) -> str | None:
    """Why a firm may not add `host`, or None."""
    if host == "localhost" or any(host.endswith(s) for s in RESERVED_SUFFIXES):
        return "That address cannot be used. Use your own domain, like wealth.yourfirm.in"
    if host.endswith(MOCK_SUFFIX) and domain_settings.dns_mode == "live":
        return "That address cannot be used. Use your own domain, like wealth.yourfirm.in"
    if host in platform_hosts():
        return "That address belongs to the platform. Use your own domain."
    parent = public_tls.tls_settings.firm_domain()
    if parent and (host == parent or host.endswith("." + parent)):
        return f"Addresses under {parent} come with your link name; add your own domain here instead."
    return None


def txt_name(host: str) -> str:
    return f"{domain_settings.txt_label}.{host}"


def txt_value(token: str) -> str:
    return f"{TXT_PREFIX}{token}"


def new_token() -> str:
    return secrets.token_hex(16)


def _host_of_origin(origin: str | None) -> str:
    if not origin:
        return ""
    rest = re.sub(r"^[a-z][a-z0-9+.-]*://", "", origin.strip().lower())
    return rest.split("/", 1)[0].split(":", 1)[0].rstrip(".")


def request_host(request) -> str:
    """The host the browser asked for: the web proxy's X-Forwarded-Host when present, else Host."""
    headers = request.headers
    forwarded = (headers.get("x-forwarded-host") or "").split(",")[0].strip()
    host = forwarded or (headers.get("host") or "")
    return _host_of_origin(host)


# ---------------------------------------------------------------- which firm a host is

def firm_for_host(db: Session, host: str) -> Firm | None:
    """The active firm a verified custom domain, or a `<slug>.<TLS_FIRM_DOMAIN>` subdomain, belongs to."""
    try:
        host = normalise_host(host)
    except BadHost:
        return None
    if host in public_tls.tls_settings.hosts():
        return None
    firm = db.scalar(
        select(Firm).join(FirmDomain, FirmDomain.firm_id == Firm.id)
        .where(FirmDomain.hostname == host, FirmDomain.verified_at.is_not(None), Firm.is_active.is_(True))
    )
    if firm is not None:
        return firm
    slug = public_tls.firm_slug_for(host, public_tls.tls_settings.firm_domain())
    if slug:
        return db.scalar(select(Firm).where(Firm.slug == slug, Firm.is_active.is_(True)))
    return None


def firm_for_request(db: Session, request) -> Firm | None:
    """The firm whose own domain this request came in on, or None on the platform's own hosts.
    POST /auth/login uses it so that only that firm's logins sign in on its domain."""
    return firm_for_host(db, request_host(request))


def login_refusal(db: Session, request, user_firm_id: int | None) -> str | None:
    """The message to refuse a sign-in with when the request came in on another firm's domain."""
    firm = firm_for_request(db, request)
    if firm is None or firm.id == user_firm_id:
        return None
    return "This sign-in page belongs to another firm. Use your own adviser's link, or the main sign-in page."


def brand_payload(db: Session, firm: Firm) -> dict:
    """What a branded sign-in shows before anyone signs in (as /api/public/brand/{slug}), plus the slug."""
    arn = db.scalar(select(Arn.code).where(Arn.firm_id == firm.id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))
    return {"slug": firm.slug, "name": firm.name, "tagline": firm.tagline, "brand_color": firm.brand_color,
            "logo": firm.logo, "contact_email": firm.contact_email, "phone": firm.phone, "address": firm.address,
            "arn": arn}


LOGO = re.compile(r"^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)$")


def logo_bytes(logo: str | None, db: Session | None = None) -> tuple[str, bytes] | None:
    """A firm's logo as (media type, bytes), for the app icon. The branding page keeps logos as files
    (firms.logo = /api/public/logos/<id>, agent_admin.store_logo); a logo not yet moved out of the
    database is still a data: URL. None when there is no logo or it cannot be read."""
    from . import agent_admin

    file_id = agent_admin.logo_file_id(logo)
    if file_id is not None:
        if db is None:
            return None
        from ..integrations import filestore
        from ..integrations.storage import NotStored

        f = agent_admin.public_logo(db, file_id)
        if f is None:
            return None
        try:
            data = filestore.read_bytes(f)
        except NotStored:
            return None
        media = filestore.served_type(f.content_type)
        return (media, data) if media.startswith("image/") else None
    m = LOGO.match(logo or "")
    if not m:
        return None
    try:
        return m.group(1), base64.b64decode(m.group(2), validate=True)
    except (binascii.Error, ValueError):
        return None


# ---------------------------------------------------------------- TLS (Caddy's on-demand "ask")

def tls_allowed(db: Session, domain: str) -> bool:
    """Yes for TLS_ALLOWED_HOSTS, firm subdomains (app/public_tls.py) and verified firm domains.
    An unverified or unknown name is refused, so nobody can make the server request certificates for it."""
    if public_tls.allowed(db, domain):
        return True
    try:
        host = normalise_host(domain)
    except BadHost:
        return False
    row = db.scalar(
        select(FirmDomain).join(Firm, Firm.id == FirmDomain.firm_id)
        .where(FirmDomain.hostname == host, FirmDomain.verified_at.is_not(None), Firm.is_active.is_(True))
    )
    if row is None:
        return False
    if row.tls_status != "issued":
        row.tls_status = "issued"
    row.tls_asked_at = datetime.now(UTC)
    db.commit()
    return True


# ---------------------------------------------------------------- DNS

class Dns(Protocol):
    def txt(self, name: str) -> list[str]: ...
    def cname(self, name: str) -> list[str]: ...
    def a(self, name: str) -> list[str]: ...


class DnsError(Exception):
    """The lookup itself failed (timeout, no answer from the name servers): try again later."""


# (name, "TXT" | "CNAME" | "A") -> values; tests put records here
MOCK_RECORDS: dict[tuple[str, str], list[str]] = {}


class MockDns:
    """No network. Explicit MOCK_RECORDS win; otherwise names ending in .test answer as if the
    firm set both records up correctly, and every other name has no records."""

    def __init__(self, tokens: dict[str, str] | None = None):
        self.tokens = tokens or {}  # txt name -> token, to answer .test names

    def _get(self, name: str, kind: str) -> list[str] | None:
        return MOCK_RECORDS.get((name.lower().rstrip("."), kind))

    def txt(self, name: str) -> list[str]:
        found = self._get(name, "TXT")
        if found is not None:
            return found
        if name.endswith(MOCK_SUFFIX) and name in self.tokens:
            return [txt_value(self.tokens[name])]
        return []

    def cname(self, name: str) -> list[str]:
        found = self._get(name, "CNAME")
        if found is not None:
            return found
        target = domain_settings.target()
        return [target] if name.endswith(MOCK_SUFFIX) and target else []

    def a(self, name: str) -> list[str]:
        found = self._get(name, "A")
        if found is not None:
            return found
        ips = sorted(domain_settings.ips())
        return ips if name.endswith(MOCK_SUFFIX) else []


class LiveDns:
    """Real lookups (dnspython). NXDOMAIN and no-answer are empty lists; timeouts raise DnsError."""

    def __init__(self, timeout: float | None = None):
        import dns.resolver

        self.resolver = dns.resolver.Resolver()
        self.resolver.lifetime = timeout or domain_settings.dns_timeout

    def _query(self, name: str, kind: str) -> list:
        import dns.exception
        import dns.resolver

        try:
            return list(self.resolver.resolve(name, kind))
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return []
        except (dns.exception.Timeout, dns.resolver.NoNameservers) as e:
            raise DnsError(str(e)) from e

    def txt(self, name: str) -> list[str]:
        out = []
        for rdata in self._query(name, "TXT"):
            out.append(b"".join(rdata.strings).decode("utf-8", "replace"))
        return out

    def cname(self, name: str) -> list[str]:
        return [str(r.target).lower().rstrip(".") for r in self._query(name, "CNAME")]

    def a(self, name: str) -> list[str]:
        return [r.address for r in self._query(name, "A")]


def resolver_for(rows: list[FirmDomain] | None = None) -> Dns:
    if domain_settings.dns_mode == "live":
        return LiveDns()
    return MockDns({txt_name(r.hostname): r.token for r in rows or []})


def simulated() -> bool:
    return domain_settings.dns_mode != "live"


@dataclass
class CheckResult:
    verified: bool
    points_here: bool | None
    error: str | None


def look_up(host: str, token: str, dns: Dns) -> CheckResult:
    """Read the TXT record (ownership) and the CNAME/A records (routing) for one name."""
    try:
        values = [v.strip().strip('"') for v in dns.txt(txt_name(host))]
    except DnsError:
        return CheckResult(False, None, "The DNS lookup timed out. It is tried again shortly.")
    verified = txt_value(token) in values
    points: bool | None = None
    target, ips = domain_settings.target(), domain_settings.ips()
    if target or ips:
        try:
            cnames = dns.cname(host)
            addresses = [] if cnames and target in cnames else dns.a(host)
            points = (bool(target) and target in cnames) or bool(ips and set(addresses) & ips)
        except DnsError:
            points = None
    error = None
    if not verified:
        error = (f"The TXT record was not found at {txt_name(host)}. DNS changes can take up to an hour to show."
                 if not values else f"A TXT record is at {txt_name(host)} but its value does not match. "
                 f"It must be exactly {txt_value(token)}.")
    elif points is False:
        error = "Verified, but the address does not point here yet. Add the CNAME (or A) record shown."
    return CheckResult(verified, points, error)


def check(db: Session, row: FirmDomain, dns: Dns | None = None) -> FirmDomain:
    """Run the DNS check for one name and record the outcome on the row (the caller commits)."""
    dns = dns or resolver_for([row])
    result = look_up(row.hostname, row.token, dns)
    now = datetime.now(UTC)
    row.last_checked_at = now
    row.checks = (row.checks or 0) + 1
    row.points_here = result.points_here
    row.last_error = result.error
    if result.verified and row.verified_at is None:
        row.verified_at = now
        forget_origins()
    if row.verified_at is not None:
        if result.points_here is False:
            row.tls_status = "failed"
        elif row.tls_status in ("waiting", "failed"):
            row.tls_status = "ready"
    return row


def due_rows(db: Session, now: datetime | None = None) -> list[FirmDomain]:
    """What the scheduled job checks: unverified names younger than stop_checking_days, and verified
    names that were not pointing here, unless checked within recheck_minutes."""
    now = now or datetime.now(UTC)
    s = domain_settings
    recent = now - timedelta(minutes=s.recheck_minutes)
    young = now - timedelta(days=s.stop_checking_days)
    q = (
        select(FirmDomain)
        .where(
            ((FirmDomain.verified_at.is_(None)) & (FirmDomain.created_at >= young))
            | ((FirmDomain.verified_at.is_not(None)) & (FirmDomain.points_here.is_(False))),
            (FirmDomain.last_checked_at.is_(None)) | (FirmDomain.last_checked_at < recent),
        )
        .order_by(FirmDomain.id)
    )
    return list(db.scalars(q))


# ---------------------------------------------------------------- adding and removing

TAKEN = "Another firm is using this address. If it is yours, contact support."


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def add(db: Session, firm_id: int, value: str, user_id: int | None) -> FirmDomain:
    """Add an unverified name for the firm (the caller commits). Raises BadHost or Refused."""
    host = normalise_host(value)
    problem = claim_problem(host)
    if problem:
        raise Refused(400, problem)
    existing = db.scalar(select(FirmDomain).where(FirmDomain.hostname == host))
    if existing is not None:
        if existing.firm_id == firm_id:
            raise Refused(409, "You have already added this address.")
        stale = (existing.verified_at is None and existing.created_at is not None
                 and existing.created_at < datetime.now(UTC) - timedelta(days=domain_settings.claim_days))
        if not stale:
            raise Refused(409, TAKEN)
        # an old claim that was never verified gives way to the firm that can verify it
        db.execute(delete(FirmDomain).where(FirmDomain.id == existing.id))
        db.flush()
    count = db.scalar(select(func.count()).select_from(FirmDomain).where(FirmDomain.firm_id == firm_id)) or 0
    if count >= domain_settings.max_per_firm:
        raise Refused(400, f"A firm can have up to {domain_settings.max_per_firm} addresses. Remove one first.")
    row = FirmDomain(firm_id=firm_id, hostname=host, token=new_token(), created_by=user_id, tls_status="waiting")
    try:
        with db.begin_nested():  # another request may add the same name at the same moment
            db.add(row)
            db.flush()
    except IntegrityError:
        raise Refused(409, TAKEN) from None
    return row


def setup_steps(row: FirmDomain) -> dict:
    """The DNS records the firm adds, for the settings page."""
    s = domain_settings
    records = [{"type": "TXT", "name": txt_name(row.hostname), "value": txt_value(row.token),
                "purpose": "Proves the address is yours"}]
    if s.target():
        records.append({"type": "CNAME", "name": row.hostname, "value": s.target(),
                        "purpose": "Sends visitors to your sign-in page"})
    for ip in sorted(s.ips()):
        records.append({"type": "A", "name": row.hostname, "value": ip,
                        "purpose": "Use instead of the CNAME when the address is your bare domain"})
    return {"records": records}


def row_payload(row: FirmDomain) -> dict:
    return {
        "id": row.id,
        "hostname": row.hostname,
        "url": f"https://{row.hostname}",
        "verified": row.verified_at is not None,
        "verified_at": row.verified_at.isoformat() if row.verified_at else None,
        "tls_status": row.tls_status,
        "points_here": row.points_here,
        "last_checked_at": row.last_checked_at.isoformat() if row.last_checked_at else None,
        "last_error": row.last_error,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        **setup_steps(row),
    }


# ---------------------------------------------------------------- CORS

_origins_lock = threading.Lock()
_origins: tuple[float, frozenset[str]] | None = None


def forget_origins() -> None:
    global _origins
    with _origins_lock:
        _origins = None


def allowed_origins(db: Session | None = None) -> frozenset[str]:
    """WEB_ORIGIN, https://<each verified firm domain> and https://<slug>.<TLS_FIRM_DOMAIN> for active
    firms. Cached for DOMAINS_CACHE_SECONDS in the process."""
    global _origins
    now = time.monotonic()
    with _origins_lock:
        if _origins is not None and now - _origins[0] < domain_settings.cache_seconds:
            return _origins[1]
    out = {settings.web_origin.rstrip("/")}
    own = db is None
    if own:
        from ..db import SessionLocal

        db = SessionLocal()
    try:
        hosts = db.scalars(
            select(FirmDomain.hostname).join(Firm, Firm.id == FirmDomain.firm_id)
            .where(FirmDomain.verified_at.is_not(None), Firm.is_active.is_(True))
        )
        out.update(f"https://{h}" for h in hosts)
        parent = public_tls.tls_settings.firm_domain()
        if parent:
            slugs = db.scalars(select(Firm.slug).where(Firm.slug.is_not(None), Firm.is_active.is_(True)))
            out.update(f"https://{s}.{parent}" for s in slugs)
        out.update(f"https://{h}" for h in public_tls.tls_settings.hosts())
    except Exception:
        log.exception("Could not read firm domains for CORS")
    finally:
        if own:
            db.close()
    result = frozenset(out)
    with _origins_lock:
        _origins = (now, result)
    return result


class DomainCORS(CORSMiddleware):
    """CORSMiddleware that also allows every verified firm domain (allowed_origins()).

        app.add_middleware(DomainCORS, allow_origins=[settings.web_origin], allow_credentials=True,
                           allow_methods=["*"], allow_headers=["*"])
    """

    def is_allowed_origin(self, origin: str) -> bool:
        if super().is_allowed_origin(origin):
            return True
        return origin.rstrip("/").lower() in allowed_origins()


# ---------------------------------------------------------------- sign-in on a firm's domain

LOGIN_PATH = "/api/auth/login"
MAX_LOGIN_BODY = 64 * 1024


def _header(scope, name: bytes) -> str:
    for key, value in scope.get("headers") or ():
        if key == name:
            return value.decode("latin-1")
    return ""


def login_firm_slug(db: Session, forwarded_host: str, host: str) -> str | None:
    """The link name of the firm whose domain a sign-in came in on, or None on the platform's own hosts.
    X-Forwarded-Host (the web proxy's) is looked at first, then Host, and the first that names a firm
    wins, so a made-up X-Forwarded-Host naming the platform cannot hide the firm's domain."""
    own = platform_hosts()
    for raw in (forwarded_host.split(",")[0].strip(), host):
        h = _host_of_origin(raw)
        if not h or h in own:
            continue
        firm = firm_for_host(db, h)
        if firm is not None:
            return firm.slug or ""
    return None


class FirmHostLogin:
    """Only a firm's own people sign in on its domain, whatever the browser sends.

    POST /api/auth/login already refuses a login whose firm_slug names another firm (routers/auth.py).
    On a firm's verified domain or <slug>.<TLS_FIRM_DOMAIN>, this sets firm_slug in the request body to
    that firm's link name, replacing anything sent, so a login that leaves firm_slug out (or names
    another firm) is checked the same way. The refusal comes after the password check, as it always did,
    so it says nothing about an email that does not belong to the firm. On the platform's own hosts the
    request passes untouched. A firm with no link name refuses every sign-in on its domain.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") != LOGIN_PATH:
            await self.app(scope, receive, send)
            return
        from starlette.concurrency import run_in_threadpool

        slug = await run_in_threadpool(self._slug, _header(scope, b"x-forwarded-host"), _header(scope, b"host"))
        if slug is None:
            await self.app(scope, receive, send)
            return

        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            if size > MAX_LOGIN_BODY or not message.get("more_body"):
                break
        body = b"".join(chunks) if size <= MAX_LOGIN_BODY else b""  # too big for a login: the route answers 422
        try:
            data = json.loads(body) if body else None
        except ValueError:
            data = None  # not JSON: the route answers 422 as usual
        if isinstance(data, dict):
            # a firm without a link name gets a value no firm can have, so nobody signs in there by mistake
            data["firm_slug"] = slug or "-"
            body = json.dumps(data).encode()

        headers = [(k, v) for k, v in scope["headers"] if k != b"content-length"]
        headers.append((b"content-length", str(len(body)).encode()))
        scope = dict(scope, headers=headers)
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    def _slug(forwarded_host: str, host: str) -> str | None:
        from ..db import SessionLocal

        try:
            with SessionLocal() as db:
                return login_firm_slug(db, forwarded_host, host)
        except Exception:
            log.exception("Could not look up the firm for a sign-in host")
            return None


def install(app) -> None:
    """For app/middleware/firm_host.py: `from ..services.domains import install`."""
    app.add_middleware(FirmHostLogin)
