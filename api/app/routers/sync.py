"""Fetch an investor's statement with their OTP, then import it like an uploaded CAS.

POST /wealth/sync              start: the provider sends the OTP ("send again" starts a new one)
POST /wealth/sync/{id}/verify  the investor's OTP; on success the statement is imported
GET  /wealth/sync?client_id=   recent fetches and when the data was last fetched

With ENV=prod and FETCH_MODE=mock (a practice provider) every route here answers 404, so a
real investor is never shown sample funds; the screens hide the OTP fetch on that 404. Anywhere
else the mock answers with `practice: true` and the screen says "Practice mode" before Send OTP.
"""

import re
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..services import consent
from ..deps import CurrentUser, Db, allowed_client_ids, get_client
from ..integrations.portfolio_fetch import MOCK_OTP, FetchNotLive, fetch_status, get_fetcher
from ..models import Client, PortfolioSync
from ..services.cas_import import import_cas, lock_imports


def fetch_on() -> str:
    """404 unless an OTP fetch may be offered here (see the module docstring)."""
    status = fetch_status()
    if status == "off":
        raise HTTPException(404, "Not found")
    return status


router = APIRouter(prefix="/wealth/sync", tags=["sync"], dependencies=[Depends(fetch_on)])

MAX_ATTEMPTS = 5
MAX_STARTS_PER_HOUR = 5
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class Start(BaseModel):
    client_id: int
    contact: str = Field(min_length=5, max_length=200)  # registered mobile or email


class Verify(BaseModel):
    otp: str = Field(min_length=4, max_length=8)


def mask(contact: str) -> str:
    if "@" in contact:
        name, _, domain = contact.partition("@")
        return f"{name[:2]}{'•' * max(len(name) - 2, 1)}@{domain}"
    return f"{'•' * (len(contact) - 4)}{contact[-4:]}"


def clean_contact(raw: str) -> str:
    raw = raw.strip()
    if EMAIL.match(raw):
        return raw.lower()
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) == 10 and digits[0] in "6789":
        return digits
    raise HTTPException(400, "Enter the mobile number or email registered with the funds")


def row(s: PortfolioSync) -> dict:
    return {"id": s.id, "status": s.status, "sent_to": s.sent_to, "provider": s.provider, "attempts": s.attempts,
            "created_at": s.created_at, "expires_at": s.expires_at, "completed_at": s.completed_at, "result": s.result}


def now() -> datetime:
    return datetime.now(UTC)


@router.get("")
def recent(client_id: int, db: Db, user: CurrentUser):
    client = get_client(db, user, client_id)
    syncs = db.scalars(select(PortfolioSync).where(PortfolioSync.client_id == client.id)
                       .order_by(PortfolioSync.id.desc()).limit(10)).all()
    last = next((s.completed_at for s in syncs if s.status == "done"), None)
    fetcher = get_fetcher(db)
    return {"last_synced_at": last, "simulated": fetcher.simulated, "practice": fetcher.simulated, "has_pan": bool(client.pan),
            "suggested": [mask(c) for c in (client.mobile, client.email) if c], "syncs": [row(s) for s in syncs]}


@router.post("", status_code=201)
def start(body: Start, db: Db, user: CurrentUser):
    client = get_client(db, user, body.client_id)
    if consent.consent_settings.enforce:
        consent.require(db, user, "cas")
    if not client.pan:
        raise HTTPException(400, "Add the investor's PAN first; the statement is fetched by PAN")
    contact = clean_contact(body.contact)
    hour_ago = now() - timedelta(hours=1)
    recent_starts = db.scalar(select(func.count()).select_from(PortfolioSync)
                              .where(PortfolioSync.client_id == client.id, PortfolioSync.created_at >= hour_ago))
    if recent_starts >= MAX_STARTS_PER_HOUR:
        raise HTTPException(429, "Too many OTP requests for this investor. Try again in an hour.")
    fetcher = get_fetcher(db)
    try:
        started = fetcher.start(client.pan, contact)
    except FetchNotLive as exc:
        raise HTTPException(503, str(exc)) from None
    sync = PortfolioSync(firm_id=client.firm_id, client_id=client.id, requested_by=user.id, provider=fetcher.name,
                         provider_ref=started.ref, sent_to=mask(contact), expires_at=now() + timedelta(seconds=started.expires_in))
    db.add(sync)
    db.commit()
    return {**row(sync), "simulated": fetcher.simulated, "practice_otp": MOCK_OTP if fetcher.simulated else None}


def _open_sync(db, user, sync_id: int) -> PortfolioSync:
    sync = db.get(PortfolioSync, sync_id)
    if not sync:
        raise HTTPException(404, "Not found")
    get_client(db, user, sync.client_id)
    return sync


@router.post("/{sync_id}/verify")
def verify(sync_id: int, body: Verify, db: Db, user: CurrentUser):
    sync = _open_sync(db, user, sync_id)
    if sync.status != "otp_sent":
        raise HTTPException(409, "This request is finished. Start a new fetch.")
    if sync.expires_at < now():
        sync.status = "expired"
        db.commit()
        raise HTTPException(410, "The OTP has expired. Ask for a new one.")
    if sync.attempts >= MAX_ATTEMPTS:
        raise HTTPException(429, "Too many wrong OTPs. Start a new fetch.")
    sync.attempts += 1
    client = db.get(Client, sync.client_id)
    fetcher = get_fetcher(db)
    try:
        data = fetcher.verify(sync.provider_ref or "", client.pan or "", body.otp)
    except FetchNotLive as exc:
        db.rollback()
        raise HTTPException(503, str(exc)) from None
    except ValueError as exc:
        if sync.attempts >= MAX_ATTEMPTS:
            sync.status, sync.result = "failed", {"error": "Too many wrong OTPs"}
        db.commit()
        raise HTTPException(400, str(exc)) from None
    allowed = allowed_client_ids(db, user)
    family = [client]
    if client.family_id:
        family = [m for m in db.scalars(select(Client).where(Client.family_id == client.family_id))
                  if allowed is None or m.id in allowed]
    lock_imports(db, client.firm_id)  # the same lock as the cas.parse job: one import at a time per firm
    result = import_cas(db, data, client, family).as_dict()
    sync.status, sync.completed_at, sync.result = "done", now(), result
    db.commit()
    return row(sync)

