"""A firm's own web addresses (white label) and the public lookups that serve them.

    GET    /domains                      the firm's addresses, the DNS records to add, the free subdomain
    POST   /domains                      hostname: add an address (partner); a DNS check is queued
    POST   /domains/{id}/check           check DNS now (partner)
    DELETE /domains/{id}                 remove an address (partner)

    GET    /public/tls-allowed?domain=   Caddy's on-demand TLS "ask": 200 only for the platform's own
                                         names, firm subdomains and verified firm domains
    GET    /public/brand-by-host?host=   the firm a verified domain belongs to (what its sign-in shows);
                                         without ?host the request's own host is used
    GET    /public/brand-icon?host=|slug=  the firm's logo as an image, for the app icon (PWA)

/public/tls-allowed replaces the route in app/public_tls.py (routers load in name order, so this
one answers first); it keeps that module's rules and adds verified firm domains.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import public_tls
from ..deps import Db, Partner
from ..model_parts.domains import FirmDomain
from ..models import Firm, User
from ..services import domains as svc

log = logging.getLogger(__name__)
router = APIRouter(tags=["domains"])


def _partner_only(user: Partner) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change the firm's web addresses")
    return user


PartnerOnly = Annotated[User, Depends(_partner_only)]


class DomainIn(BaseModel):
    hostname: str = Field(max_length=300)


def _audit(db, request: Request, action: str, row: FirmDomain, before=None, after=None) -> None:
    try:
        from .. import audit

        with db.begin_nested():
            audit.record(db, request, action, "firm_domain", row.id, before, after)
    except Exception:
        log.exception("Could not record audit event %s", action)


def _own(db, user: User, domain_id: int) -> FirmDomain:
    row = db.get(FirmDomain, domain_id)
    if row is None or row.firm_id != user.firm_id:
        raise HTTPException(404, "Address not found")
    return row


def _queue_check(db, row: FirmDomain, user_id: int | None) -> None:
    """Queue a DNS check (the worker runs it); never fails the request."""
    try:
        from ..jobs.queue import enqueue

        enqueue(db, "domains.verify", {"domain_id": row.id}, firm_id=row.firm_id,
                dedupe_key=f"domains.verify:{row.id}", created_by=user_id)
    except Exception:
        log.exception("Could not queue the DNS check for %s", row.hostname)


@router.get("/domains")
def list_domains(db: Db, user: Partner):
    firm = db.get(Firm, user.firm_id)
    rows = db.scalars(select(FirmDomain).where(FirmDomain.firm_id == user.firm_id).order_by(FirmDomain.id))
    parent = public_tls.tls_settings.firm_domain()
    return {
        "domains": [svc.row_payload(r) for r in rows],
        "subdomain": f"{firm.slug}.{parent}" if parent and firm and firm.slug else None,
        "simulated": svc.simulated(),
        "cname_target": svc.domain_settings.target() or None,
        "server_ips": sorted(svc.domain_settings.ips()),
        "max": svc.domain_settings.max_per_firm,
    }


@router.post("/domains", status_code=201)
def add_domain(body: DomainIn, request: Request, db: Db, user: PartnerOnly):
    try:
        row = svc.add(db, user.firm_id, body.hostname, user.id)
    except svc.BadHost as e:
        raise HTTPException(400, str(e)) from None
    except svc.Refused as e:
        raise HTTPException(e.status, e.message) from None
    _audit(db, request, "domain.add", row, None, {"hostname": row.hostname})
    _queue_check(db, row, user.id)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Another firm is using this address. If it is yours, contact support.") from None
    return svc.row_payload(row)


@router.post("/domains/{domain_id}/check")
def check_domain(domain_id: int, db: Db, user: PartnerOnly):
    row = _own(db, user, domain_id)
    svc.check(db, row)
    db.commit()
    return svc.row_payload(row)


@router.delete("/domains/{domain_id}")
def remove_domain(domain_id: int, request: Request, db: Db, user: PartnerOnly):
    row = _own(db, user, domain_id)
    _audit(db, request, "domain.remove", row, {"hostname": row.hostname, "verified": row.verified_at is not None})
    db.delete(row)
    db.commit()
    svc.forget_origins()
    return {"ok": True}


# ---------------------------------------------------------------- public (no sign-in)

@router.get("/public/tls-allowed", include_in_schema=False)
def tls_allowed(db: Db, domain: str = Query("", max_length=253)):
    if not svc.tls_allowed(db, domain):
        raise HTTPException(404, "Not a host this server serves")
    return {"ok": True}


@router.get("/public/brand-by-host")
def brand_by_host(request: Request, db: Db, host: str = Query("", max_length=300)):
    """No sign-in needed: only what the firm shows on its sign-in page, plus its link name."""
    firm = svc.firm_for_host(db, host or svc.request_host(request))
    if firm is None:
        raise HTTPException(404, "Not found")
    return svc.brand_payload(db, firm)


@router.get("/public/brand-icon", include_in_schema=False)
def brand_icon(request: Request, db: Db, host: str = Query("", max_length=300), slug: str = Query("", max_length=60)):
    if slug:
        firm = db.scalar(select(Firm).where(Firm.slug == slug.strip().lower(), Firm.is_active.is_(True)))
    else:
        firm = svc.firm_for_host(db, host or svc.request_host(request))
    found = svc.logo_bytes(firm.logo, db) if firm else None
    if found is None:
        raise HTTPException(404, "No icon")
    media, data = found
    return Response(data, media_type=media, headers={"Cache-Control": "public, max-age=3600"})
