"""Mutual fund research: scheme explorer, fact sheet, returns, risk, comparison, overlap, news.

Scheme names and NAVs are AMFI's. Returns, rolling returns, risk ratios, SIP returns and
category figures are worked out from the NAV history held in this database. A page never
downloads anything: a scheme with no history held is queued for the throttled
`research.history` job and the page says so. TER and fund size come from AMFI disclosure
files (uploaded, or loaded by the scheduled job when configured) or from what an office types
in; holdings from a firm's CSV or an AMC's monthly portfolio file (see services/factsheet.py).
News is only what the office types in.
"""

from __future__ import annotations

import csv
import io
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import delete, func, or_, select

from ..deps import CurrentUser, Db, Partner
from ..model_parts.factsheet import FactLoad, SchemeFacts
from ..models import NavHistory, News, Scheme, User
from ..services import access
from ..services import factsheet as fs
from ..services import returns as ret
from .schemes import scheme_row

router = APIRouter(prefix="/research", tags=["research"])

MAX_UPLOAD = 1_000_000  # a holdings CSV
NOTE_PENDING = "NAV history is being downloaded. This page fills in when it arrives, usually within a minute or two."
NOTE_FAILED = "The NAV history could not be downloaded just now. It is asked for again when this page is opened in a few minutes."
NOTE_NONE = "No NAV history is published for this scheme."


def get_scheme(db, scheme_id: int) -> Scheme:
    s = db.get(Scheme, scheme_id)
    if not s:
        raise HTTPException(404, "Scheme not found")
    return s


def read_series(db, scheme_id: int) -> ret.Series:
    return fs.series_of(db, [scheme_id], fs.history_since())[scheme_id]


def held_series(db, scheme: Scheme) -> tuple[ret.Series, dict | None, str | None]:
    """The NAV series we hold. With none, the scheme is queued for the history job (no
    download happens here) and a line to show comes back."""
    series = read_series(db, scheme.id)
    if series:
        return series, fs.history_state(db, scheme.id), None
    state = fs.request_history(db, scheme)
    status = state.get("status")
    note = NOTE_PENDING if status == "pending" else NOTE_FAILED if status == "failed" else NOTE_NONE
    return [], state, note


def parse_ids(ids: str, low: int, high: int, what: str) -> list[int]:
    try:
        wanted = list(dict.fromkeys(int(x) for x in ids.split(",") if x.strip()))
    except ValueError:
        raise HTTPException(400, "ids must be scheme numbers separated by commas") from None
    if not low <= len(wanted) <= high:
        raise HTTPException(400, f"Pick {low} to {high} different schemes {what}")
    return wanted


def returns_row(s: Scheme, series: ret.Series) -> dict:
    return {**scheme_row(s), "points": len(series), "first_date": series[0][0] if series else None,
            "last_date": series[-1][0] if series else None, **ret.trailing_returns(series)}


def facts_payload(facts: dict) -> dict:
    values = facts["values"]
    return {"fact_sheet": values, "fact_sources": facts["sources"], "own_facts": facts["own"], "facts_sample": facts["sample"],
            "has_fact_sheet": any(v is not None for v in values.values())}


def risk_of(series: ret.Series, stats) -> dict:
    monthly = (stats.data or {}).get("monthly") if stats is not None else None
    return ret.risk_ratios(series, risk_free=fs.research_settings.risk_free_pct, category=monthly or None)


# ---------------------------------------------------------------- explorer

@router.get("/filters")
def filters(db: Db, user: CurrentUser):
    rows = db.execute(
        select(Scheme.category, Scheme.sub_category, func.count()).group_by(Scheme.category, Scheme.sub_category)
        .order_by(Scheme.category, Scheme.sub_category)
    )
    cats: dict[str, list[dict]] = {}
    for category, sub, n in rows:
        cats.setdefault(category, [])
        if sub:
            cats[category].append({"name": sub, "schemes": n})
    return {"categories": [{"name": c, "sub_categories": subs} for c, subs in cats.items()],
            "plans": ["Regular", "Direct"], "options": ["Growth", "IDCW"]}


@router.get("/schemes")
def explore(
    db: Db, user: CurrentUser, q: str = "", category: str | None = None, sub_category: str | None = None,
    amc_id: int | None = None, plan: str | None = None, option: str | None = None, open_only: bool = True,
    page: int = 1, page_size: int = 50,
):
    """Every word of q must be in the scheme name. Paged."""
    where = [Scheme.name.ilike(f"%{word}%") for word in q.split()]
    for column, value in ((Scheme.category, category), (Scheme.sub_category, sub_category), (Scheme.amc_id, amc_id),
                          (Scheme.plan, plan), (Scheme.option, option)):
        if value:
            where.append(column == value)
    if open_only:
        where.append(Scheme.is_closed_ended.is_(False))
    page, page_size = max(page, 1), max(1, min(page_size, 200))
    total = db.scalar(select(func.count()).select_from(Scheme).where(*where))
    rows = list(db.scalars(select(Scheme).where(*where).order_by(Scheme.name).offset((page - 1) * page_size).limit(page_size)))
    tracked = set(db.scalars(select(NavHistory.scheme_id).where(NavHistory.scheme_id.in_([s.id for s in rows])).distinct())) if rows else set()
    return {"total": total, "page": page, "page_size": page_size,
            "rows": [{**scheme_row(s), "tracked": s.id in tracked} for s in rows]}


# ---------------------------------------------------------------- scheme page

@router.get("/schemes/{scheme_id}")
def scheme_detail(scheme_id: int, db: Db, user: CurrentUser):
    """Everything about one scheme. Database only: no outbound call, whoever opens it."""
    s = get_scheme(db, scheme_id)
    series, request, note = held_series(db, s)
    stats = fs.category_stats(db, s) if series else None
    return {
        **scheme_row(s),
        **facts_payload(fs.facts_for(db, s, user.firm_id)),
        "history": {"points": len(series), "first_date": series[0][0] if series else None,
                    "last_date": series[-1][0] if series else None, "note": note, "request": request},
        "series": [[d, round(n, 4)] for d, n in series],
        "returns": ret.trailing_returns(series),
        "range_52w": ret.high_low(series),
        "category_stats": fs.category_view(stats, s),
        "risk": risk_of(series, stats),
        "rolling": [ret.rolling_returns(series, y) for y in (1, 3, 5)],
        "sip": ret.sip_returns(series),
        "holdings": fs.holdings_of(db, [s.id], user.firm_id)[s.id],
        "holdings_source": fs.holding_source(db, s.id, user.firm_id),
    }


# ---------------------------------------------------------------- fact-sheet figures

class FactsIn(BaseModel):
    expense_ratio: float | str | None = None
    aum_cr: float | str | None = None
    benchmark: str | None = None
    fund_manager: str | None = None
    riskometer: str | None = None
    min_purchase: float | str | None = None
    min_sip: float | str | None = None
    exit_load: str | None = None
    launch_date: str | None = None


@router.patch("/schemes/{scheme_id}/facts")
def edit_facts(scheme_id: int, body: FactsIn, db: Db, user: Partner):
    """The office's own figures for a scheme; they win over loaded ones for this firm only.
    A field sent empty is cleared (the loaded figure shows again)."""
    s = get_scheme(db, scheme_id)
    try:
        fs.save_own_facts(db, s.id, user.firm_id, body.model_dump(exclude_unset=True), user.id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return facts_payload(fs.facts_for(db, s, user.firm_id))


@router.delete("/schemes/{scheme_id}/facts", status_code=204)
def clear_facts(scheme_id: int, db: Db, user: Partner):
    db.execute(delete(SchemeFacts).where(SchemeFacts.scheme_id == get_scheme(db, scheme_id).id,
                                         SchemeFacts.firm_id == user.firm_id))
    db.commit()


def loader(user: User) -> int | None:
    """Who a TER / AUM file is for: the platform owner loads for every firm, an office for itself."""
    if user.role == "owner":
        return None
    if user.role in access.OFFICE_ROLES:
        return user.firm_id
    raise HTTPException(403, "Only the firm's team can do this")


@router.post("/facts/upload", status_code=201)
async def upload_facts(file: UploadFile, db: Db, user: CurrentUser, kind: str, period: str | None = None):
    """A TER table or a scheme-wise average AUM file from AMFI (CSV, XLS or XLSX)."""
    firm_id = loader(user)
    if kind not in ("ter", "aum"):
        raise HTTPException(400, "kind must be ter or aum")
    raw = await file.read(fs.MAX_FILE + 1)
    try:
        load = fs.load_facts(db, kind, fs.read_sheets(file.filename, raw), firm_id=firm_id,
                             source="amfi" if firm_id is None else "upload", file_name=file.filename, period=period,
                             user_id=user.id)
    except fs.FileError as e:
        raise HTTPException(400, str(e)) from None
    return fs.load_row(load)


@router.get("/facts/loads")
def fact_loads(db: Db, user: CurrentUser):
    firm_id = loader(user)
    q = select(FactLoad).where(or_(FactLoad.firm_id.is_(None), FactLoad.firm_id == firm_id) if firm_id else FactLoad.firm_id.is_(None))
    return {"source": fs.research_settings.facts_source,
            "rows": [fs.load_row(x) for x in db.scalars(q.order_by(FactLoad.created_at.desc(), FactLoad.id.desc()).limit(20))]}


# ---------------------------------------------------------------- holdings

def parse_csv_holdings(content: str) -> list[fs.ParsedHolding]:
    """name, sector, weight % and, optionally, ISIN (a header row is fine). Strict: any bad row
    is an error with its row number."""
    rows: list[fs.ParsedHolding] = []
    for n, cells in enumerate(csv.reader(io.StringIO(content)), start=1):
        cells = [c.strip() for c in cells]
        if not any(cells):
            continue
        if len(cells) < 3:
            raise HTTPException(400, f"Row {n}: needs three columns: name, sector, weight %")
        name, sector, weight_text = cells[0], cells[1], cells[2].rstrip("%").strip()
        try:
            weight = Decimal(weight_text)
            if not weight.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            if not rows and n == 1:  # the header row
                continue
            raise HTTPException(400, f"Row {n}: weight '{cells[2]}' is not a number") from None
        if not name:
            raise HTTPException(400, f"Row {n}: the holding's name is missing")
        if len(name) > 160 or len(sector) > 80:
            raise HTTPException(400, f"Row {n}: name or sector is too long")
        if weight <= 0 or weight > 100:
            raise HTTPException(400, f"Row {n}: weight must be more than 0 and at most 100")
        isin = cells[3].upper() if len(cells) > 3 and cells[3] else None
        if isin and not fs.ISIN.match(isin):
            raise HTTPException(400, f"Row {n}: '{cells[3]}' is not an ISIN")
        rows.append(fs.ParsedHolding(name, sector or None, weight, isin))
    return rows


def read_holdings_file(s: Scheme, file_name: str | None, raw: bytes, sheet: str | None) -> tuple[fs.ParsedPortfolio, str]:
    """A plain CSV (name, sector, weight %[, ISIN]) or an AMC portfolio file (any CSV with
    named columns, XLS or XLSX)."""
    try:
        sheets = fs.read_sheets(file_name, raw)
    except fs.FileError as e:
        raise HTTPException(400, str(e)) from None
    is_csv = not (raw[:4] == b"PK\x03\x04" or raw[:4] == b"\xd0\xcf\x11\xe0")
    if is_csv:
        found = fs.find_header(sheets[0][1], fs.PORTFOLIO_TESTS, [("name",), ("weight",)])
        if not found or (found[1]["name"], found[1]["weight"]) == (0, 2):
            if len(raw) > MAX_UPLOAD:
                raise HTTPException(400, "The file is too large (1 MB at most)")
            try:
                content = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise HTTPException(400, "Save the file as CSV (UTF-8) and try again") from None
            return fs.ParsedPortfolio(sheets[0][0], "", None, parse_csv_holdings(content)), "csv"
    try:
        return fs.pick_sheet(s, fs.portfolio_sheets(sheets), sheet), "amc_file"
    except fs.FileError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/schemes/{scheme_id}/holdings/preview")
async def preview_holdings(scheme_id: int, file: UploadFile, db: Db, user: Partner):
    """The sheets of an AMC portfolio file that have holdings, and the one we would pick."""
    s = get_scheme(db, scheme_id)
    raw = await file.read(fs.MAX_FILE + 1)
    try:
        portfolios = fs.portfolio_sheets(fs.read_sheets(file.filename, raw))
    except fs.FileError as e:
        raise HTTPException(400, str(e)) from None
    try:
        picked = fs.pick_sheet(s, portfolios, None).sheet
    except fs.FileError:
        picked = None
    return {"picked": picked, "sheets": [
        {"sheet": p.sheet, "title": p.title, "holdings": len(p.holdings), "total_weight": float(p.total), "as_of": p.as_of,
         "score": round(fs.sheet_score(s, p), 2)} for p in portfolios]}


@router.put("/schemes/{scheme_id}/holdings")
async def upload_holdings(scheme_id: int, file: UploadFile, db: Db, user: Partner, sheet: str | None = None):
    """Replaces the firm's holdings for the scheme. A CSV of name, sector, weight % (a header
    row is fine; a fourth ISIN column is optional), or an AMC's monthly portfolio file
    (XLS / XLSX, `sheet` names the scheme's sheet when the file has several)."""
    s = get_scheme(db, scheme_id)
    raw = await file.read(fs.MAX_FILE + 1)
    portfolio, kind = read_holdings_file(s, file.filename, raw, sheet)
    rows = portfolio.holdings
    if not rows:
        raise HTTPException(400, "The file has no holdings")
    if len(rows) > fs.MAX_HOLDINGS:
        raise HTTPException(400, f"At most {fs.MAX_HOLDINGS} holdings")
    total = portfolio.total
    limit = Decimal("100.5") if kind == "csv" else Decimal("101")
    if total > limit:
        raise HTTPException(400, f"Weights add up to {total}%, which is more than 100%")
    fs.replace_holdings(db, user.firm_id, s.id, rows, kind=kind, file_name=file.filename,
                        sheet=portfolio.sheet if kind == "amc_file" else None, as_of=portfolio.as_of, user_id=user.id)
    return {"holdings": fs.holdings_of(db, [s.id], user.firm_id)[s.id], "total_weight": float(total), "kind": kind,
            "sheet": portfolio.sheet if kind == "amc_file" else None, "as_of": portfolio.as_of}


@router.delete("/schemes/{scheme_id}/holdings", status_code=204)
def clear_holdings(scheme_id: int, db: Db, user: Partner):
    fs.clear_holdings(db, user.firm_id, get_scheme(db, scheme_id).id)


# ---------------------------------------------------------------- overlap

@router.get("/overlap")
def portfolio_overlap(db: Db, user: Partner, ids: str):
    """Overlap between 2 and 10 schemes, from the holdings this firm loaded for them."""
    wanted = parse_ids(ids, 2, 10, "for overlap")
    schemes = [get_scheme(db, sid) for sid in wanted]
    held = fs.holdings_of(db, wanted, user.firm_id)
    sources = {sid: fs.holding_source(db, sid, user.firm_id) for sid in wanted}
    with_holdings = {sid: rows for sid, rows in held.items() if rows}
    return {
        "schemes": [{**scheme_row(s), "holdings": len(held[s.id]), "source": sources[s.id]} for s in schemes],
        "missing": [sid for sid in wanted if not held[sid]],
        "result": fs.overlap(with_holdings) if len(with_holdings) >= 2 else None,
    }


# ---------------------------------------------------------------- returns summary

def rank_fields(stats, s: Scheme) -> dict:
    ranks = (stats.data or {}).get("ranks", {}).get(str(s.id), {}) if stats is not None else {}
    return {f"quartile_{p}": (ranks.get(p) or {}).get("quartile") for p in fs.RANK_PERIODS}


@router.get("/returns")
def returns_summary(db: Db, user: Partner, category: str | None = None):
    """Trailing returns and category quartiles for every scheme whose NAV history is held."""
    ids = select(NavHistory.scheme_id).distinct()
    query = select(Scheme).where(Scheme.id.in_(ids))
    if category:
        query = query.where(Scheme.category == category)
    schemes = {s.id: s for s in db.scalars(query)}
    series = fs.series_of(db, list(schemes), fs.history_since())
    groups: dict[str, object] = {}
    rows = []
    for sid, s in schemes.items():
        key = fs.group_key(s)
        if key not in groups:
            groups[key] = fs.category_stats(db, s)
        rows.append({**returns_row(s, series[sid]), **rank_fields(groups[key], s)})
    return sorted(rows, key=lambda r: r["name"])


@router.post("/schemes/{scheme_id}/track")
def track(scheme_id: int, db: Db, user: Partner, response: Response):
    """Add a scheme to the returns table: its NAV history is queued for the history job."""
    s = get_scheme(db, scheme_id)
    series = read_series(db, s.id)
    if series:
        return {**returns_row(s, series), "queued": False}
    response.status_code = 202
    return {**scheme_row(s), "queued": True, "request": fs.request_history(db, s)}


@router.get("/history")
def history_states(db: Db, user: Partner, ids: str):
    """Where the NAV history downloads of these schemes stand."""
    wanted = parse_ids(ids, 1, 50, "to look up")
    held = set(db.scalars(select(NavHistory.scheme_id).where(NavHistory.scheme_id.in_(wanted)).distinct()))
    # a page polling here keeps a history job queued while any of its downloads still waits
    fs.ensure_history_job(db, [sid for sid in wanted if sid not in held])
    return [{"id": sid, "held": sid in held, "request": fs.history_state(db, sid)} for sid in wanted]


# ---------------------------------------------------------------- comparison

@router.get("/compare")
def compare(db: Db, user: CurrentUser, ids: str):
    """Two to four schemes side by side: facts, trailing returns against their category,
    risk and NAVs rebased to 100."""
    wanted = parse_ids(ids, 2, 4, "to compare")
    out, all_series, notes = [], {}, []
    schemes = [get_scheme(db, sid) for sid in wanted]
    facts = fs.facts_for_many(db, schemes, user.firm_id)
    for s in schemes:
        series, _request, note = held_series(db, s)
        all_series[s.id] = series
        if note:
            notes.append(f"{s.name}: {note}")
        stats = fs.category_stats(db, s) if series else None
        out.append({**returns_row(s, series), "fact_sheet": facts[s.id]["values"], "fact_sources": facts[s.id]["sources"],
                    "range_52w": ret.high_low(series), "category_stats": fs.category_view(stats, s),
                    "risk": risk_of(series, stats)})
    start, chart = ret.rebased(all_series)
    return {"schemes": out, "common_start": start, "chart": chart, "notes": notes,
            "risk_free": fs.research_settings.risk_free_pct}


# ---------------------------------------------------------------- news and insights

class NewsIn(BaseModel):
    title: str | None = None
    summary: str | None = None
    source: str | None = None
    url: str | None = None
    category: str | None = None


def is_sample(n: News) -> bool:
    """The placeholders the product once shipped with. They are no longer shown."""
    return n.firm_id is None and (n.title.startswith("Sample:") or n.source == "Sample item")


def news_row(n: News) -> dict:
    return {"id": n.id, "title": n.title, "summary": n.summary, "source": n.source, "url": n.url, "category": n.category,
            "published_at": n.published_at, "own": n.firm_id is not None}


def news_values(body: NewsIn, partial: bool = False) -> dict:
    data = body.model_dump(exclude_unset=partial)
    out: dict = {}
    if "title" in data:
        title = (data["title"] or "").strip()
        if not 3 <= len(title) <= 300:
            raise HTTPException(400, "Give the item a title (3 to 300 characters)")
        out["title"] = title
    if "summary" in data:
        out["summary"] = (data["summary"] or "").strip()[:5000] or None
    if "source" in data:
        out["source"] = (data["source"] or "").strip()[:120] or None
    if "url" in data:
        url = (data["url"] or "").strip() or None
        if url:
            parts = urlparse(url)
            if parts.scheme not in ("http", "https") or not parts.netloc or len(url) > 500:
                raise HTTPException(400, "The link must start with http:// or https://")
        out["url"] = url
    if "category" in data:
        if data["category"] not in ("market", "insight"):
            raise HTTPException(400, "Category must be market or insight")
        out["category"] = data["category"]
    return out


def get_news(db, user, news_id: int) -> News:
    """One of the caller's own items. Another firm's is a 404; a shipped one cannot be changed."""
    n = db.get(News, news_id)
    if not n or n.firm_id not in (None, user.firm_id) or is_sample(n):
        raise HTTPException(404, "News item not found")
    if n.firm_id is None:
        raise HTTPException(400, "Items that ship with the product cannot be changed")
    return n


@router.get("/news")
def list_news(db: Db, user: Partner, category: str | None = None):
    query = select(News).where(or_(News.firm_id == user.firm_id, News.firm_id.is_(None)))
    if category:
        query = query.where(News.category == category)
    rows = [news_row(n) for n in db.scalars(query.order_by(News.published_at.desc(), News.id.desc()).limit(300))
            if not is_sample(n)]
    return {"feed_connected": False, "rows": rows}


@router.post("/news", status_code=201)
def add_news(body: NewsIn, db: Db, user: Partner):
    body.category = body.category or "market"
    n = News(firm_id=user.firm_id, **news_values(body))
    db.add(n)
    db.commit()
    return news_row(n)


@router.patch("/news/{news_id}")
def edit_news(news_id: int, body: NewsIn, db: Db, user: Partner):
    n = get_news(db, user, news_id)
    for key, value in news_values(body, partial=True).items():
        setattr(n, key, value)
    db.commit()
    return news_row(n)


@router.delete("/news/{news_id}", status_code=204)
def delete_news(news_id: int, db: Db, user: Partner):
    db.delete(get_news(db, user, news_id))
    db.commit()
