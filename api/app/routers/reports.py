"""Reports for a client, a family or the whole firm.

Valuation, transaction history and the profit / loss split read /api/portfolio
directly; the reports here are the ones that need more than a holding row.
Every endpoint but /opportunities takes client_id / family_id / arn_id through
ClientScope, so a client login only ever sees its own family. An investor's own login
counts every fund they hold (held=all); the office counts its own business unless it
asks for held=all.

Capital gains, Schedule 112A and the tax package rest on services/tax.py (grandfathering,
indexation, the return's layout), which takes every class, term and rate from tax_rules. They, the
notional gains and the ELSS lock-ins read tax.build_tax_book, where a scheme merger is not a sale and
merged units keep their purchase dates.
The Schedule 112A CSV and the tax package are for one investor: each files their own return.
"""

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy import func, select

from ..crypto_fields import mask_pan
from ..deps import ClientScope, CurrentUser, Db, Partner, Scope
from ..models import Client, Folio, OtherAsset, Transaction
from ..services import tax
from ..services.portfolio import build_book, financial_year, fy_bounds
from ..services.reports import ZERO, elss_lots, fy_list, open_lots, opportunities, q2, realised_report, sips_in_scope
from ..services.rows import client_names, f

router = APIRouter(prefix="/reports", tags=["reports"])

SIP_TXN = {"SIP": "sip", "STP": "stp_out", "SWP": "swp"}
FY_PATTERN = re.compile(r"^(\d{4})-(\d{2})$")
# the Section cell of a lots-sold line for units no purchase on file explains (no cost, so no gain)
UNEXPLAINED_SECTION = "Not worked out: no purchase on file for these units"


@router.get("/sips")
def sip_report(db: Db, scope: ClientScope, kind: str | None = None, status: str | None = None):
    """Registered SIP / STP / SWP instructions, with what has gone through each so far.

    `transacted` adds the sip (or stp_out, swp) transactions of the folio and scheme
    the instruction runs on; `value` is that holding's value today. Two instructions
    on one holding therefore show the same two figures.
    """
    book = build_book(db, Scope(scope.firm_id, scope.client_ids, None, scope.held))
    names = client_names(db, scope.firm_id)
    q = select(Transaction.client_id, Transaction.folio_id, Transaction.scheme_id, Transaction.type,
               func.sum(Transaction.amount), func.count()).where(
        Transaction.firm_id == scope.firm_id, Transaction.type.in_(SIP_TXN.values()))
    if scope.client_ids is not None:
        q = q.where(Transaction.client_id.in_(scope.client_ids))
    if scope.held != "all":
        q = q.join(Folio, Folio.id == Transaction.folio_id).where(Folio.held_via == scope.held)
    by_folio: dict[tuple, tuple[Decimal, int]] = {}
    by_client: dict[tuple, list] = defaultdict(lambda: [ZERO, 0])
    for cid, fid, sid, typ, amount, n in db.execute(q.group_by(
            Transaction.client_id, Transaction.folio_id, Transaction.scheme_id, Transaction.type)):
        by_folio[(fid, sid, typ)] = (amount, n)
        by_client[(cid, sid, typ)][0] += amount
        by_client[(cid, sid, typ)][1] += n
    value_folio = {(h.folio_id, h.scheme_id): h.value for h in book.holdings}
    value_client: dict[tuple, Decimal] = defaultdict(Decimal)
    for h in book.holdings:
        value_client[(h.client_id, h.scheme_id)] += h.value

    out = []
    for s in sips_in_scope(db, scope):
        if (kind and s.kind != kind) or (status and s.status != status):
            continue
        typ = SIP_TXN.get(s.kind, "sip")
        if s.folio_id:
            amount, n = by_folio.get((s.folio_id, s.scheme_id, typ), (ZERO, 0))
            value = value_folio.get((s.folio_id, s.scheme_id), ZERO)
            folio = book.folios.get(s.folio_id)
        else:
            amount, n = by_client.get((s.client_id, s.scheme_id, typ), (ZERO, 0))
            value = value_client.get((s.client_id, s.scheme_id), ZERO)
            folio = None
        out.append({
            "id": s.id, "client_id": s.client_id, "client": names.get(s.client_id, {}).get("name"),
            "kind": s.kind, "scheme_id": s.scheme_id, "scheme": s.scheme.name,
            "target_scheme": s.target_scheme.name if s.target_scheme else None,
            "folio_no": folio.folio_no if folio else None,
            "amount": f(s.amount), "frequency": s.frequency, "day": s.day, "start_date": s.start_date,
            "end_date": s.end_date, "status": s.status, "platform": s.platform,
            "installments": n, "transacted": f(amount), "value": f(value),
        })
    return sorted(out, key=lambda r: (r["status"] != "active", r["client"] or "", r["scheme"]))


@router.get("/maturity")
def maturity(db: Db, scope: ClientScope, days: int | None = None):
    """ELSS lots with their unlock date, and closed-ended schemes held.

    `days` keeps only what unlocks or matures within that many days from today;
    the locked / free totals always cover every ELSS lot held.
    """
    today = date.today()
    book = tax.build_tax_book(db, scope)  # merged ELSS units keep their own lock-in
    names = client_names(db, scope.firm_id)
    lots = elss_lots(book, names, today)
    locked = sum((Decimal(str(r["value"])) for r in lots if r["locked"]), ZERO)
    free = sum((Decimal(str(r["value"])) for r in lots if not r["locked"]), ZERO)
    closed = []
    for h in book.open:
        s = book.schemes[h.scheme_id]
        if not s.is_closed_ended:
            continue
        closed.append({
            "client_id": h.client_id, "client": names.get(h.client_id, {}).get("name"),
            "scheme_id": s.id, "scheme": s.name, "folio_no": book.folios[h.folio_id].folio_no,
            "maturity_date": s.maturity_date,
            "days_left": (s.maturity_date - today).days if s.maturity_date else None,
            "units": round(float(h.units), 4), "cost": f(h.cost), "value": f(h.value), "gain": f(h.gain),
        })
    if days is not None:
        until = today + timedelta(days=max(days, 0))
        lots = [r for r in lots if r["locked"] and r["unlock_date"] <= until]
        closed = [r for r in closed if r["maturity_date"] and today <= r["maturity_date"] <= until]
    closed.sort(key=lambda r: (r["maturity_date"] is None, r["maturity_date"] or today))
    return {
        "as_on": today, "days": days,
        "elss": {"rows": lots, "locked_value": f(locked), "free_value": f(free), "total_value": f(locked + free)},
        "closed_ended": closed,
    }


def parse_fy(fy: str | None, today: date) -> tuple[str, date, date]:
    """'2025-26' and its first and last days; the current year when None. 422 for anything else."""
    fy = fy or financial_year(today)
    m = FY_PATTERN.match(fy)
    if not m or (int(m[1]) + 1) % 100 != int(m[2]):
        raise HTTPException(422, "fy looks like 2025-26")
    start, end = fy_bounds(fy)
    return fy, start, end


def one_client(db, scope: Scope) -> Client:
    """The single investor a return is for. 422 when the scope covers more than one."""
    if scope.client_ids is None or len(scope.client_ids) != 1:
        raise HTTPException(422, "Choose one client: each investor files their own return")
    client = db.get(Client, scope.client_ids[0])
    if client is None or client.firm_id != scope.firm_id:
        raise HTTPException(404, "Client not found")
    return client


def attachment(content: str | bytes, filename: str, media_type: str) -> Response:
    return Response(content, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def slug(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40] or "client"


@router.get("/capital-gains")
def capital_gains(db: Db, scope: ClientScope, fy: str | None = None):
    """Realised gains of one financial year (April to March), one row per lot sold.

    `summary` splits the plain gain (sale value less cost); `taxable` the gain after grandfathering
    (equity units bought on or before 31 Jan 2018) and indexation (other funds sold long term before
    23 Jul 2024); `schedule_cg` and `schedule_112a` lay it out as the return asks."""
    today = date.today()
    fy, start, end = parse_fy(fy, today)
    book = tax.build_tax_book(db, scope)
    report = realised_report(db, book, client_names(db, scope.firm_id), start, end)
    return {"fy": fy, "years": fy_list(today), "start": start, "end": end, "held": scope.held, **report}


@router.get("/schedule-112a")
def schedule_112a(db: Db, scope: ClientScope, fy: str | None = None):
    """Schedule 112A rows (long-term gains on equity-oriented funds), ISIN-wise, for every investor in scope."""
    today = date.today()
    fy, start, end = parse_fy(fy, today)
    book = tax.build_tax_book(db, scope)
    names = client_names(db, scope.firm_id)
    report = realised_report(db, book, names, start, end)
    rows = [{**r, "client": names.get(r["client_id"], {}).get("name")} for r in report["schedule_112a"]]
    return {"fy": fy, "years": fy_list(today), "start": start, "end": end, "columns": tax.columns_112a(start.year),
            "split": tax.year_straddles_budget(start, end), "rows": rows, "warnings": report["warnings"],
            "data_gaps": report["data_gaps"], "disclaimer": tax.DISCLAIMER}


@router.get("/schedule-112a.csv")
def schedule_112a_csv(db: Db, scope: ClientScope, fy: str | None = None,
                      period: Annotated[str | None, Query(pattern="^(before|after)$")] = None):
    """One investor's Schedule 112A as the income tax utility's CSV. From 2024-25 on, column 1b says whether
    each row was sold before 23 Jul 2024 (BE) or on or after it (AE), so one file covers the year; `period`
    still keeps only one side, for a utility that wants them apart."""
    today = date.today()
    client = one_client(db, scope)
    fy, start, end = parse_fy(fy, today)
    book = tax.build_tax_book(db, scope)
    rows = realised_report(db, book, client_names(db, scope.firm_id), start, end)["schedule_112a"]
    if period:
        side = "BE" if period == "before" else "AE"
        rows = [r for r in rows if r["transferred"] == side]
    part = f"-{period}-23-jul-2024" if period else ""
    return attachment(tax.schedule_112a_csv(rows, start.year), f"schedule-112a-{fy}{part}-{slug(client.name)}.csv",
                      "text/csv")


def tax_package_data(db, scope: Scope, fy: str | None) -> tuple[dict, dict, list[dict]]:
    """(the package summary, the realised report, the unrealised rows) for one investor and one year."""
    today = date.today()
    client = one_client(db, scope)
    fy, start, end = parse_fy(fy, today)
    book = tax.build_tax_book(db, scope)
    names = client_names(db, scope.firm_id)
    fmv = tax.fmv_navs(db, book)
    report = realised_report(db, book, names, start, end, fmv)
    unrealised = sorted(open_lots(book, names, today, fmv[0]), key=lambda r: (r["scheme"], r["buy_date"]))
    held_label = {"all": "Every fund the investor holds (through you and elsewhere)",
                  "agent": "Funds held through the firm only", "external": "Funds held elsewhere only"}[scope.held]
    package = {
        "client": {"id": client.id, "name": client.name, "pan": client.pan},
        "fy": fy, "assessment_year": tax.assessment_year(fy), "years": fy_list(today), "start": start, "end": end,
        "as_on": today, "held": scope.held, "held_label": held_label,
        "realised": {"summary": report["summary"], "taxable": report["taxable"], "lots": len(report["rows"])},
        "schedule_cg": report["schedule_cg"], "schedule_112a": report["schedule_112a"],
        "unrealised": tax.unrealised_summary(unrealised),
        "data_gaps": report["data_gaps"], "unexplained": report["unexplained"],
        "provisional": book.provisional,
        "warnings": report["warnings"] + (["Some funds held are valued at an old NAV; unrealised figures may move."]
                                          if book.provisional else []),
        "disclaimer": tax.DISCLAIMER,
    }
    return package, report, unrealised


@router.get("/tax-package")
def tax_package(db: Db, scope: ClientScope, user: CurrentUser, fy: str | None = None):
    """One investor's year in one place: Schedule CG summary, Schedule 112A and the unrealised position
    (short or long term, ELSS locked or free). The files below hold the detail."""
    return _for_viewer(user, *tax_package_data(db, scope, fy))[0]


def _for_viewer(user, package: dict, report: dict, unrealised: list[dict]) -> tuple[dict, dict, list[dict]]:
    """A family head reading a member's tax package sees that member's PAN masked."""
    if user.role == "client" and package["client"]["id"] != user.client_id:
        package["client"]["pan"] = mask_pan(package["client"]["pan"])
        for r in report["rows"]:
            if "pan" in r:
                r["pan"] = mask_pan(r.get("pan"))
    return package, report, unrealised


def unexplained_rows(package: dict, report: dict) -> list[dict]:
    """The sales the history does not explain, as lines of the lots-sold file: units and sale value, no cost and
    no gain, so the file's sale value adds up to what was paid out and nobody files those units unseen."""
    return [{
        "client": g["client"], "pan": package["client"]["pan"], "scheme": g["scheme"],
        "isin": g.get("isin"), "folio_no": g["folio_no"], "sell_date": g["date"], "units": g["units"],
        "proceeds": g["sale_value"], "section": UNEXPLAINED_SECTION,
    } for g in report["data_gaps"]]


@router.get("/tax-package.xlsx")
def tax_package_xlsx(db: Db, scope: ClientScope, user: CurrentUser, fy: str | None = None):
    package, report, unrealised = _for_viewer(user, *tax_package_data(db, scope, fy))
    body = tax.package_xlsx(package, report["rows"] + unexplained_rows(package, report), report["schedule_112a"],
                            unrealised)
    return attachment(body, f"tax-package-{package['fy']}-{slug(package['client']['name'])}.xlsx",
                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@router.get("/tax-package.csv")
def tax_package_csv(db: Db, scope: ClientScope, user: CurrentUser, fy: str | None = None):
    """Every lot sold in the year, with its cost for tax, section and rate; units sold that no purchase on file
    explains follow as lines with their sale value and no cost."""
    package, report, _ = _for_viewer(user, *tax_package_data(db, scope, fy))
    rows = sorted(report["rows"], key=lambda r: (r["sell_date"], r["scheme"], r["buy_date"]))
    rows += unexplained_rows(package, report)
    return attachment(tax.rows_csv(rows, tax.REALISED_COLUMNS),
                      f"capital-gains-{package['fy']}-{slug(package['client']['name'])}.csv", "text/csv")


@router.get("/notional-gains")
def notional_gains(db: Db, scope: ClientScope):
    """What would be realised if every open lot were sold today: split short or long term, equity or other,
    and ELSS locked or free; `taxable_gain` applies grandfathering to units bought on or before 31 Jan 2018."""
    today = date.today()
    book = tax.build_tax_book(db, scope)
    fmv, _ = tax.fmv_navs(db, book)
    rows = open_lots(book, client_names(db, scope.firm_id), today, fmv)
    keys = ("equity_short", "equity_long", "other_short", "other_long")
    total = {k: ZERO for k in keys}
    cost = value = ZERO
    for r in rows:
        gain = Decimal(str(r["gain"]))
        total[f"{r['asset']}_{r['term']}"] += gain
        cost += Decimal(str(r["cost"]))
        value += Decimal(str(r["value"]))
    split = tax.unrealised_summary(rows)
    summary = {k: float(v) for k, v in total.items()}
    summary.update(
        short=float(total["equity_short"] + total["other_short"]), long=float(total["equity_long"] + total["other_long"]),
        cost=float(cost), value=float(value), gain=float(value - cost), taxable_gain=split["taxable_gain"],
        elss_locked=split["elss_locked"], elss_free=split["elss_free"], not_elss=split["not_elss"],
    )
    return {"as_on": today, "rows": sorted(rows, key=lambda r: (r["client"] or "", r["scheme"], r["buy_date"])),
            "summary": summary, "held": scope.held, "disclaimer": tax.DISCLAIMER}


@router.get("/net-worth")
def net_worth(db: Db, scope: ClientScope):
    """Mutual funds by category plus declared other assets, less liabilities, for the clients in scope.

    An investor's own login counts every fund they hold (held=all, as /wealth does); the office counts
    what was bought through it unless it asks for held=all."""
    book = build_book(db, Scope(scope.firm_id, scope.client_ids, None, scope.held))
    names = client_names(db, scope.firm_id)
    by_category: dict[str, Decimal] = defaultdict(Decimal)
    for h in book.open:
        by_category[book.schemes[h.scheme_id].category] += h.value
    mf = [{"name": k, "value": f(v)} for k, v in sorted(by_category.items(), key=lambda kv: -kv[1])]
    mf_total = q2(sum(by_category.values(), ZERO))

    q = select(OtherAsset).join(Client, Client.id == OtherAsset.client_id).where(Client.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        q = q.where(OtherAsset.client_id.in_(scope.client_ids))
    assets, liabilities = [], []
    mix: dict[str, Decimal] = defaultdict(Decimal)
    for a in db.scalars(q.order_by(OtherAsset.category, OtherAsset.name)):
        row = {"id": a.id, "client_id": a.client_id, "client": names.get(a.client_id, {}).get("name"),
               "kind": a.kind, "category": a.category, "name": a.name, "value": f(a.value), "as_on": a.as_on}
        if a.kind == "liability":
            liabilities.append(row)
        else:
            assets.append(row)
            mix[a.category] += a.value
    other_total = sum(mix.values(), ZERO)
    liab_total = sum((Decimal(str(r["value"])) for r in liabilities), ZERO)
    asset_mix = [{"name": f"Mutual funds – {r['name']}", "value": r["value"]} for r in mf]
    asset_mix += [{"name": k, "value": float(v)} for k, v in sorted(mix.items(), key=lambda kv: -kv[1])]
    members = sorted({h.client_id for h in book.open} | {r["client_id"] for r in assets + liabilities})
    if scope.client_ids is not None:
        members = sorted(set(members) | set(scope.client_ids))
    return {
        "as_on": book.as_on, "held": scope.held,
        "members": sorted(({"client_id": cid, "client": names.get(cid, {}).get("name")} for cid in members),
                          key=lambda m: m["client"] or ""),
        "mutual_funds": mf, "mf_total": float(mf_total),
        "assets": assets, "other_assets_total": float(other_total),
        "liabilities": liabilities, "liabilities_total": float(liab_total),
        "assets_total": float(mf_total + other_total),
        "net_worth": float(mf_total + other_total - liab_total),
        "asset_mix": asset_mix,
    }


@router.get("/opportunities")
def business_opportunities(db: Db, user: Partner, arn_id: int | None = None):
    """Office only: lists of clients and instructions worth a call."""
    scope = Scope(user.firm_id, None, arn_id)
    book = build_book(db, scope)
    lists = opportunities(db, scope, book, client_names(db, user.firm_id), date.today())
    return {"as_on": book.as_on, "lists": lists}
