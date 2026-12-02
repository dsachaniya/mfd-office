"""Everything an investor owns, wherever it is held.

Mutual funds bought through the firm ("agent"), mutual funds held elsewhere
(added by hand or from a CAS statement) and other assets and loans, with a
split by asset class and by platform.
"""

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from ..services import access, consent
from ..crypto import encrypt_str
from ..deps import ClientScope, CurrentUser, Db, get_client
from ..integrations.filestore import SIZE_CAPS, FileRejected, save_file
from ..integrations.portfolio_fetch import fetch_status
from ..jobs import enqueue
from ..jobs.handlers.cas import KIND as CAS_JOB
from ..jobs.handlers.cas import run_inline
from ..model_parts.jobs import Job
from ..models import Client, Firm, Folio, OtherAsset, Scheme, Transaction
from ..services.cas_import import HAND_FOLIO, elsewhere_folio_no
from ..services.cas_parse import cas_settings
from ..services.portfolio import build_book
from ..services.rta.folio import folio_key, norm_folio
from ..services.rows import amc_names, client_names, f, holding_row

router = APIRouter(prefix="/wealth", tags=["wealth"])

MAX_CAS_BYTES = SIZE_CAPS["cas_pdf"]
CAS_BODY_LIMIT = MAX_CAS_BYTES + 64 * 1024  # the file plus the multipart wrapping, checked as it streams in
STALE_AFTER = timedelta(seconds=5)  # a ready job nobody has claimed this long after its time
CAS_FAILED = "The statement could not be imported. Try again in a few minutes, or send it to your adviser."
PLATFORMS = ["Direct with fund house", "Groww", "Zerodha Coin", "Kuvera", "Paytm Money", "ET Money", "INDmoney",
             "MF Central", "Bank", "Another distributor"]


class ExternalHolding(BaseModel):
    client_id: int
    scheme_id: int
    platform: str = Field(min_length=2, max_length=80)
    folio_no: str | None = Field(default=None, max_length=30)
    units: Decimal = Field(gt=0)
    invested: Decimal = Field(gt=0)
    purchase_date: date


class FolioPatch(BaseModel):
    platform: str = Field(min_length=2, max_length=80)


@router.get("")
def wealth(db: Db, scope: ClientScope, user: CurrentUser):
    scope.held = "all"
    if scope.client_ids is None:
        raise HTTPException(400, "Choose a client or a family")
    firm = db.get(Firm, scope.firm_id)
    book = build_book(db, scope)
    clients, amcs = client_names(db, scope.firm_id), amc_names(db)
    by_class: dict[str, Decimal] = defaultdict(Decimal)
    by_platform: dict[str, Decimal] = defaultdict(Decimal)
    via = {"agent": Decimal(0), "external": Decimal(0)}
    cost = {"agent": Decimal(0), "external": Decimal(0)}
    rows = []
    for h in book.open:
        folio, scheme = book.folios[h.folio_id], book.schemes[h.scheme_id]
        via[folio.held_via] += h.value
        cost[folio.held_via] += h.cost
        by_class[f"{scheme.category} funds" if scheme.category != "Other" else "Other funds"] += h.value
        by_platform[firm.name if folio.held_via == "agent" else (folio.platform or "Elsewhere")] += h.value
        rows.append(holding_row(book, h, clients, amcs))

    others = list(db.scalars(select(OtherAsset).where(OtherAsset.client_id.in_(scope.client_ids)).order_by(OtherAsset.category)))
    assets, liabilities = [], []
    for a in others:
        row = {"id": a.id, "client_id": a.client_id, "client": clients.get(a.client_id, {}).get("name"), "kind": a.kind,
               "category": a.category, "name": a.name, "platform": a.platform, "value": f(a.value), "as_on": a.as_on}
        if a.kind == "asset":
            assets.append(row)
            by_class[a.category] += a.value
            by_platform[a.platform or "Elsewhere (not stated)"] += a.value
        else:
            liabilities.append(row)

    mf = via["agent"] + via["external"]
    other_total = sum((a.value for a in others if a.kind == "asset"), Decimal(0))
    debt = sum((a.value for a in others if a.kind == "liability"), Decimal(0))
    order = lambda d: [{"name": k, "value": f(v)} for k, v in sorted(d.items(), key=lambda kv: -kv[1]) if v > 0]  # noqa: E731
    return {
        "firm": firm.name,
        "total_assets": f(mf + other_total), "liabilities": f(debt), "net_worth": f(mf + other_total - debt),
        "mutual_funds": {
            "value": f(mf), "cost": f(cost["agent"] + cost["external"]), "gain": f(mf - cost["agent"] - cost["external"]),
            "xirr": book.xirr(),
            "via_agent": f(via["agent"]), "via_agent_cost": f(cost["agent"]),
            "elsewhere": f(via["external"]), "elsewhere_cost": f(cost["external"]),
        },
        "other_assets": f(other_total),
        "by_asset_class": order(by_class), "by_platform": order(by_platform),
        "holdings": sorted(rows, key=lambda r: -(r["value"] or 0)), "assets": assets, "loans": liabilities,
        "platforms": PLATFORMS,
        "otp_fetch": fetch_status(),  # off | practice | live
    }


@router.post("/external-holdings", status_code=201)
def add_external_holding(body: ExternalHolding, db: Db, user: CurrentUser):
    """A fund the investor holds outside the firm, entered by hand as one lot. 409 when the entry would count
    units a statement or the firm's registrar feed already brings: no folio number for a fund already held
    in a folio, or a purchase dated within what a statement in that folio covers. A statement uploaded later
    replaces hand entries it covers (services/cas_import)."""
    client = get_client(db, user, body.client_id)
    scheme = db.get(Scheme, body.scheme_id)
    if not scheme:
        raise HTTPException(400, "Scheme not found")
    if body.purchase_date > date.today():
        raise HTTPException(400, "Purchase date cannot be in the future")
    folio_no = norm_folio(body.folio_no)[:30]
    if not folio_no:
        if held := imported_folio(db, client, scheme):
            raise HTTPException(409, f"This fund is already held in folio {held.folio_no}. To add a purchase there, enter "
                                     "that folio number; for a different folio, enter its number.")
        folio_no = f"{HAND_FOLIO}{client.id}-{scheme.amfi_code}"
    folio = matching_folio(db, client, scheme, folio_no)
    if folio and (covered := statement_until(db, folio, scheme)) and body.purchase_date <= covered:
        raise HTTPException(409, f"Folio {folio.folio_no} already has this fund's entries from a statement up to "
                                 f"{covered:%d %b %Y}. Upload a statement that covers this date instead of entering it by hand.")
    if not folio:
        agent = any(f.held_via == "agent" for f in same_folios(db, client.firm_id, scheme.amc_id, folio_no))
        folio = Folio(client_id=client.id, amc_id=scheme.amc_id, folio_no=elsewhere_folio_no(folio_no) if agent else folio_no,
                      held_via="external", platform=body.platform.strip())
        db.add(folio)
        db.flush()
    nav = (body.invested / body.units).quantize(Decimal("0.0001"))
    db.add(Transaction(firm_id=client.firm_id, client_id=client.id, folio_id=folio.id, scheme_id=scheme.id,
                       date=body.purchase_date, type="purchase", amount=body.invested, units=body.units, nav=nav, source="manual"))
    db.commit()
    return {"folio_id": folio.id}


def _live():
    return or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok")


def imported_folio(db, client, scheme: Scheme) -> Folio | None:
    """A folio of the investor's where a statement or the firm's registrar feed already brings this fund."""
    return db.scalar(select(Folio).join(Transaction, Transaction.folio_id == Folio.id).where(
        Folio.client_id == client.id, Transaction.scheme_id == scheme.id, Transaction.source.in_(("cas", "rta", "online")),
        _live()).order_by(Folio.id).limit(1))


def statement_until(db, folio: Folio, scheme: Scheme) -> date | None:
    """The last day of this fund's statement entries in a folio held elsewhere (None without any)."""
    return db.scalar(select(func.max(Transaction.date)).where(
        Transaction.folio_id == folio.id, Transaction.scheme_id == scheme.id, Transaction.source == "cas", _live()))


def same_folios(db, firm_id: int, amc_id: int, folio_no: str) -> list[Folio]:
    """The firm's folios at this fund house that are the same folio (compared with folio_key). The whole
    firm, also for an RM or sub-broker who sees only some clients: a folio is one investor's."""
    key = folio_key(folio_no)
    with access.unscoped(db):
        rows = db.scalars(select(Folio).join(Client, Client.id == Folio.client_id)
                          .where(Client.firm_id == firm_id, Folio.amc_id == amc_id)).all()
    return [fo for fo in rows if folio_key(fo.folio_no) == key]


def matching_folio(db, client, scheme: Scheme, folio_no: str) -> Folio | None:
    """The investor's own external folio to add to, or None for a new one. 409 when the firm already
    keeps this fund in that folio (the registrar feed is the record), or the folio is another investor's."""
    same = same_folios(db, client.firm_id, scheme.amc_id, folio_no)
    for fo in same:
        if fo.held_via != "agent":
            continue
        with access.unscoped(db):
            rows = db.scalar(select(func.count()).select_from(Transaction).where(Transaction.folio_id == fo.id))
            has_fund = db.scalar(select(func.count()).select_from(Transaction).where(
                Transaction.folio_id == fo.id, Transaction.scheme_id == scheme.id))
        if has_fund or not rows:  # the fund is in the firm's folio, or the folio came from the registrar's investor list
            raise HTTPException(409, f"Folio {fo.folio_no} is already tracked through {db.get(Firm, client.firm_id).name}")
    external = [fo for fo in same if fo.held_via == "external"]
    if external and not any(fo.client_id == client.id for fo in same):
        raise HTTPException(409, f"Folio {folio_no} is already recorded under another investor")
    return next((fo for fo in external if fo.client_id == client.id), None)


def _external_folio(db, user, folio_id: int) -> Folio:
    folio = db.get(Folio, folio_id)
    if not folio or folio.held_via != "external":
        raise HTTPException(404, "Not found")
    get_client(db, user, folio.client_id)  # 404 unless the caller may see this client
    return folio


@router.patch("/external-folios/{folio_id}")
def rename_platform(folio_id: int, body: FolioPatch, db: Db, user: CurrentUser):
    folio = _external_folio(db, user, folio_id)
    folio.platform = body.platform.strip()
    db.commit()
    return {"ok": True}


@router.delete("/external-folios/{folio_id}", status_code=204)
def delete_external_folio(folio_id: int, db: Db, user: CurrentUser):
    """Removes a holding held elsewhere. The firm's own folios cannot be deleted here."""
    db.delete(_external_folio(db, user, folio_id))
    db.commit()


@router.post("/cas", status_code=202, max_body_size=CAS_BODY_LIMIT)
def upload_cas(db: Db, user: CurrentUser, background: BackgroundTasks, client_id: int = Form(), password: str = Form(""),
               file: UploadFile = File()):
    """CAS PDF from CAMS, KFintech, MF Central, NSDL or CDSL. The PDF is kept (90 days) and read by a
    `cas.parse` job; poll GET /wealth/cas/jobs/{job_id}. The password (none for MF Central) waits
    encrypted in the job and is wiped once the job ends."""
    client = get_client(db, user, client_id)
    if consent.consent_settings.enforce:
        consent.require(db, user, "cas")  # an investor's own statement is read only with their consent
    content = file.file.read(MAX_CAS_BYTES + 1)
    if len(content) > MAX_CAS_BYTES:
        raise HTTPException(413, f"The file is larger than {MAX_CAS_BYTES // (1024 * 1024)} MB")
    if not content.startswith(b"%PDF"):
        raise HTTPException(400, "Upload the statement as the PDF you received by email")
    keep = cas_settings().cas_retention_days
    try:
        saved = save_file(db, firm_id=client.firm_id, kind="cas_pdf", data=content, original_name=file.filename,
                          created_by=user.id, client_id=client.id, retention_until=datetime.now(UTC) + timedelta(days=keep))
    except FileRejected as exc:
        raise HTTPException(exc.status, str(exc)) from None
    if not saved.created and saved.file.retention_until is not None:
        # the same statement again: keep it for another full period from today
        saved.file.retention_until = max(saved.file.retention_until, datetime.now(UTC) + timedelta(days=keep))
    payload = {"file_id": saved.file.id, "client_id": client.id, "user_id": user.id,
               "password": encrypt_str(password) if password else ""}
    job = enqueue(db, CAS_JOB, payload, firm_id=client.firm_id, created_by=user.id)
    db.commit()
    if inline_parse():
        background.add_task(run_inline, job.id)
    return {"job_id": job.id, "status": job.status, "file_id": saved.file.id, "same_file_as_before": not saved.created}


def inline_parse() -> bool:
    mode = cas_settings().cas_parse_inline.strip().lower()
    if mode in ("always", "1", "true", "yes"):
        return True
    if mode in ("never", "0", "false", "no"):
        return False
    return cas_settings().env.strip().lower() not in ("prod", "production")


@router.get("/cas/jobs/{job_id}")
def cas_job(job_id: int, db: Db, user: CurrentUser, background: BackgroundTasks):
    """How the reading of an uploaded statement is going. 404 for a job the caller may not see.
    Where jobs run inside the API, a job left waiting (its runner went away with a restart) is
    started again from here."""
    job = db.get(Job, job_id)
    if not job or job.kind != CAS_JOB or job.firm_id is None or job.firm_id != user.firm_id:
        raise HTTPException(404, "Not found")
    get_client(db, user, int((job.payload or {}).get("client_id") or 0))  # 404 unless the caller may see this investor
    if inline_parse() and job.status in ("queued", "failed") and job.run_after <= datetime.now(UTC) - STALE_AFTER:
        background.add_task(run_inline, job.id)
    done = job.status in ("succeeded", "dead", "cancelled")
    error = None
    if job.status in ("dead", "cancelled"):
        first = (job.last_error or "").split("\n\n", 1)
        # a Fatal error is a message for the investor; anything with a traceback is not
        error = first[0] if job.last_error and len(first) == 1 else CAS_FAILED
        if job.status == "cancelled":
            error = "Reading this statement was stopped. Upload it again."
    return {"id": job.id, "status": job.status, "done": done, "retrying": job.status == "failed",
            "result": job.result if job.status == "succeeded" else None, "error": error,
            "created_at": job.created_at, "finished_at": job.finished_at}


@router.get("/sources")
def sources(db: Db, scope: ClientScope):
    """How the mutual fund data for these clients got here: counts by transaction source."""
    q = select(Transaction.source, func.count()).where(Transaction.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        q = q.where(Transaction.client_id.in_(scope.client_ids))
    return dict(db.execute(q.group_by(Transaction.source)).all())
