"""Helpers shared by the Reports and Business routers.

Everything here reads a Book that the caller built once (services/portfolio.py);
nothing recomputes holdings or gains.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..models import Client, Folio, Goal, Scheme, Sip, Transaction, User
from . import auth_tokens, tax, tax_rules
from .portfolio import Book, sale_proceeds
from .rows import f, gap_row, scoped_sips

ZERO = Decimal(0)
CENT = Decimal("0.01")
ELSS_LOCK_YEARS = 3
# Money in and money out as services/rows.aum_history counts them (switches and STPs stay inside the book).
FLOW_IN = ("purchase", "sip")
FLOW_OUT = ("redemption", "swp")


def q2(x: Decimal) -> Decimal:
    """Rupees and paise. Rows are rounded first and totals add the rounded rows, so a page always reconciles."""
    return Decimal(x).quantize(CENT)


def add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 Feb
        return date(d.year + years, 3, 1)


def month_start(d: date, back: int = 0) -> date:
    """First day of the month `back` months before d's month."""
    y, m = d.year, d.month - back
    while m <= 0:
        y, m = y - 1, m + 12
    return date(y, m, 1)


def is_equity(s: Scheme) -> bool:
    """Equity-oriented for tax (tax_rules decides; kept for callers that ask yes or no)."""
    return tax_rules.scheme_tax_class(s) == tax_rules.EQUITY


def sips_in_scope(db: Session, scope: Scope) -> list[Sip]:
    """Systematic instructions a scope covers. An ARN filter goes by the client's ARN, as the dashboard does."""
    sips = list(db.scalars(scoped_sips(scope)))  # scoped_sips applies the ARN filter
    ids = {s.scheme_id for s in sips} | {s.target_scheme_id for s in sips if s.target_scheme_id}
    if ids:  # one query, so sip.scheme does not load row by row
        db.scalars(select(Scheme).where(Scheme.id.in_(ids))).all()
    return sips


def clients_in_scope(db: Session, scope: Scope) -> list[Client]:
    q = select(Client).where(Client.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        q = q.where(Client.id.in_(scope.client_ids))
    if scope.arn_id is not None:
        q = q.where(Client.arn_id == scope.arn_id)
    return list(db.scalars(q.order_by(Client.name)))


def flow_query(scope: Scope, start: date, end: date | None = None):
    """Transactions of the money-in / money-out types from `start`, limited like scoped_transactions."""
    q = select(Transaction).where(
        Transaction.firm_id == scope.firm_id, Transaction.date >= start, Transaction.type.in_(FLOW_IN + FLOW_OUT)
    )
    if end is not None:
        q = q.where(Transaction.date <= end)
    if scope.client_ids is not None:
        q = q.where(Transaction.client_id.in_(scope.client_ids))
    if scope.arn_id is not None or scope.held != "all":
        q = q.join(Folio, Folio.id == Transaction.folio_id)
    if scope.arn_id is not None:
        q = q.where(Folio.arn_id == scope.arn_id)
    if scope.held != "all":
        q = q.where(Folio.held_via == scope.held)
    return q


def flow_totals(rows: list[tuple[str, Decimal]]) -> dict:
    """{purchase, sip, redemption, gross, net} from (type, amount) pairs. Redemption includes SWP."""
    by: dict[str, Decimal] = defaultdict(Decimal)
    for t, amount in rows:
        by[t] += amount
    purchase, sip = by["purchase"], by["sip"]
    out = by["redemption"] + by["swp"]
    return {"purchase": f(purchase), "sip": f(sip), "gross": f(purchase + sip), "redemption": f(out),
            "net": f(purchase + sip - out)}


def elss_lots(book: Book, clients: dict[int, dict], today: date) -> list[dict]:
    """Every ELSS purchase lot still held, with the day its three-year lock-in ends."""
    out = []
    for h in book.open:
        s = book.schemes[h.scheme_id]
        if not s.is_elss:
            continue
        folio = book.folios[h.folio_id]
        for lot in h.lots:
            unlock = add_years(lot.date, ELSS_LOCK_YEARS)
            cost, value = q2(lot.cost), q2(lot.units * h.nav)
            out.append({
                "client_id": h.client_id, "client": clients.get(h.client_id, {}).get("name"),
                "scheme_id": s.id, "scheme": s.name, "folio_no": folio.folio_no,
                "buy_date": lot.date, "unlock_date": unlock, "days_left": max((unlock - today).days, 0),
                "locked": unlock > today, "units": round(float(lot.units), 4),
                "cost": float(cost), "value": float(value), "gain": float(value - cost),
            })
    return sorted(out, key=lambda r: (r["unlock_date"], r["client"] or ""))


def open_lots(book: Book, clients: dict[int, dict], today: date, fmv: dict[int, Decimal] | None = None) -> list[dict]:
    """Every open lot as if sold today at the holding's NAV, with its tax treatment (services/tax.py:
    grandfathering for equity units bought on or before 31 Jan 2018 when `fmv` has the scheme's NAV on that
    day) and, for ELSS, whether the three-year lock-in still holds it."""
    fmv = fmv or {}
    out = []
    for h in book.open:
        s = book.schemes[h.scheme_id]
        folio = book.folios[h.folio_id]
        for lot in h.lots:
            cost, value = q2(lot.cost), q2(lot.units * h.nav)
            a = tax.assess_open(s, lot.date, lot.units, lot.cost, lot.units * h.nav, today, fmv, h.folio_id)
            unlock = add_years(lot.date, ELSS_LOCK_YEARS) if s.is_elss else None
            out.append({
                "client_id": h.client_id, "client": clients.get(h.client_id, {}).get("name"),
                "scheme_id": s.id, "scheme": s.name, "category": s.category, "folio_no": folio.folio_no,
                "buy_date": lot.date, "days_held": (today - lot.date).days, "units": round(float(lot.units), 4),
                "buy_nav": round(float(lot.nav), 4), "nav": round(float(h.nav), 4), "nav_date": h.nav_date,
                "cost": float(cost), "value": float(value), "gain": float(value - cost),
                "term": a.term,
                "asset": tax_rules.gains_asset(a.tax_class),
                "elss": bool(s.is_elss), "locked": bool(unlock and unlock > today), "unlock_date": unlock,
                **tax.lot_fields(a),
            })
    return out


def login_states(db: Session, firm_id: int) -> dict[int, str]:
    """client id -> the state of their investor login, as the client page words it (clients._login_state):
    "active" once a password has been chosen (signed in, or an invite or reset link used), "invited" while the
    invite waits, "off" when it was switched off. A client with no login is not in the answer."""
    logins = db.execute(select(User.id, User.client_id, User.is_active, User.last_login).where(
        User.firm_id == firm_id, User.role == "client", User.client_id.is_not(None))).all()
    used = auth_tokens.used_a_password_link(db, [u.id for u in logins if u.is_active and u.last_login is None])
    rank = {"off": 0, "invited": 1, "active": 2}
    out: dict[int, str] = {}
    for u in logins:
        state = "off" if not u.is_active else "active" if u.last_login is not None or u.id in used else "invited"
        if rank[state] > rank.get(out.get(u.client_id), -1):
            out[u.client_id] = state
    return out


def opportunities(db: Session, scope: Scope, book: Book, names: dict[int, dict], today: date) -> list[dict]:
    """Lists the office can act on. Each is {key, title, hint, count, rows}."""
    people = clients_in_scope(db, scope)
    person = {c.id: c for c in people}
    aum: dict[int, Decimal] = defaultdict(Decimal)
    debt: dict[int, Decimal] = defaultdict(Decimal)
    for h in book.open:
        aum[h.client_id] += h.value
        if book.schemes[h.scheme_id].category == "Debt":
            debt[h.client_id] += h.value

    def who(cid: int) -> dict:
        c = person.get(cid)
        return {"client_id": cid, "client": c.name if c else names.get(cid, {}).get("name"),
                "mobile": c.mobile if c else None, "email": c.email if c else None}

    sips = [s for s in sips_in_scope(db, scope) if s.kind == "SIP"]
    with_live = {s.client_id for s in sips if s.status == "active"}
    no_sip = [{**who(c.id), "aum": f(aum.get(c.id, ZERO))} for c in people if c.id not in with_live]

    def sip_row(s: Sip) -> dict:
        return {**who(s.client_id), "sip_id": s.id, "scheme": s.scheme.name, "amount": f(s.amount),
                "start_date": s.start_date, "end_date": s.end_date}

    soon = today + timedelta(days=90)
    ending = sorted((s for s in sips if s.status == "active" and s.end_date and today <= s.end_date <= soon),
                    key=lambda s: s.end_date)
    since = today - timedelta(days=183)
    ceased = sorted((s for s in sips if s.status == "ceased" and s.end_date and since <= s.end_date <= today),
                    key=lambda s: s.end_date, reverse=True)

    unlocking = [r for r in elss_lots(book, names, today) if r["locked"] and r["days_left"] <= 90]
    for r in unlocking:
        r.update({k: v for k, v in who(r["client_id"]).items() if k in ("mobile", "email")})

    reds = db.scalars(
        flow_query(scope, today - timedelta(days=90), today)
        .where(Transaction.type == "redemption", Transaction.amount > 100000)
        .order_by(Transaction.date.desc(), Transaction.id.desc())
    ).all()
    red_rows = [{**who(t.client_id), "txn_id": t.id, "date": t.date, "scheme": book.schemes[t.scheme_id].name
                 if t.scheme_id in book.schemes else None, "amount": f(t.amount)} for t in reds]

    kyc = [{**who(c.id), "pan": c.pan, "kyc_status": c.kyc_status, "aum": f(aum.get(c.id, ZERO))}
           for c in people if c.kyc_status != "verified"]
    login = login_states(db, scope.firm_id)
    no_login = sorted(({**who(c.id), "login": login.get(c.id), "aum": f(aum.get(c.id, ZERO))}
                       for c in people if login.get(c.id) != "active"), key=lambda r: -r["aum"])
    idle = sorted(({**who(cid), "debt_value": f(v), "aum": f(aum[cid]), "share": f(v / aum[cid] * 100) if aum[cid] else None}
                   for cid, v in debt.items() if v > 200000), key=lambda r: -r["debt_value"])

    goal_q = select(Goal.client_id, func.count()).join(Client, Client.id == Goal.client_id).where(
        Client.firm_id == scope.firm_id, Goal.status != "dropped").group_by(Goal.client_id)
    with_goal = {cid for cid, _ in db.execute(goal_q)}
    no_goal = sorted(({**who(cid), "aum": f(v)} for cid, v in aum.items() if v > 0 and cid not in with_goal),
                     key=lambda r: -r["aum"])

    def block(key: str, title: str, hint: str, rows: list[dict]) -> dict:
        return {"key": key, "title": title, "hint": hint, "count": len(rows), "rows": rows}

    return [
        block("no_sip", "Clients with no active SIP", "Nobody here has a live SIP; start one.", no_sip),
        block("sip_ending", "SIPs ending within 90 days", "Renew before the last instalment.", [sip_row(s) for s in ending]),
        block("sip_ceased", "SIPs ceased in the last 6 months",
              "Taken from the SIP's end date; the book does not store a separate cancellation date.",
              [sip_row(s) for s in ceased]),
        block("elss_unlock", "ELSS units unlocking within 90 days", "Three-year lock-in ends; plan the next step.", unlocking),
        block("big_redemption", "Redemptions above ₹1 lakh in the last 90 days", "Ask where the money went.", red_rows),
        block("kyc_pending", "Clients with KYC pending", "KYC is not verified.", kyc),
        block("no_login", "Clients with no investor login",
              "They cannot see their portfolio online. From the client page: invite those with no login, resend the "
              "invite to those who never accepted it, and turn back on a login that was switched off.",
              no_login),
        block("idle_money", "More than ₹2 lakh in debt and liquid funds", "Money parked in Debt-category schemes.", idle),
        block("no_goal", "Clients with AUM but no goal", "Holdings with no goal defined.", no_goal),
    ]


# ------------------------------------------------------------------ capital gains and the tax package

def fy_list(today: date, count: int = 5) -> list[str]:
    """The current financial year and the ones before it, newest first."""
    first = today.year if today.month >= 4 else today.year - 1
    return [f"{y}-{str(y + 1)[2:]}" for y in range(first, first - count, -1)]


def inr_text(x: Decimal) -> str:
    """1234567.5 -> '₹12,34,567.50' (Indian grouping), for warnings written as sentences."""
    whole, _, paise = f"{abs(q2(x)):f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    while len(head) > 2:
        head, tail = head[:-2], f"{head[-2:]},{tail}"
    return f"{'-' if x < 0 else ''}₹{head + ',' if head else ''}{tail}.{paise or '00'}"


def unexplained_sales(db: Session, book: Book, names: dict[int, dict], start: date, end: date) -> list[dict]:
    """Sales from `start` to `end` that took more units than the purchases on file explain (portfolio's
    'oversold' data gaps). FIFO has no lot for those units, so they are in no realised row, no Schedule CG
    line and no Schedule 112A row; each row says how many units and how much of the sale value is left out.
    A scheme merger's switch out is not a sale (tax.build_tax_book notes those), so it is not listed."""
    gaps = [g for g in book.data_gaps if g.kind == "oversold" and start <= g.date <= end]
    ids = {g.txn_id for g in gaps if g.txn_id is not None}
    txns = {t.id: t for t in db.scalars(select(Transaction).where(Transaction.id.in_(ids)))} if ids else {}
    out = []
    for g in gaps:
        t = txns.get(g.txn_id) if g.txn_id is not None else None
        if t is not None and tax.merger_side(t) == "out":
            continue
        value = q2(sale_proceeds(t, g.units)) if t is not None else None
        row = gap_row(g, book.schemes, book.folios, names)
        what = g.type.replace("_", " ") if g.type else "sale"
        who = f"{row['client']}: a" if row["client"] else "A"
        folio = f" (folio {row['folio_no']})" if row["folio_no"] else ""
        worth = f" and {inr_text(value)} of what it paid out" if value is not None else ""
        scheme = book.schemes.get(g.scheme_id)
        row.update(
            isin=scheme.isin if scheme else None,  # also when no lot of the scheme was sold in the year
            sale_value=float(value) if value is not None else None,
            message=(f"{who} {what} of {row['scheme'] or 'a fund'}{folio} on {g.date:%d %b %Y} took {g.units:.4f} "
                     f"more units than the purchases on file. Those units{worth} are not in the gains, Schedule CG "
                     "or Schedule 112A here: an earlier purchase or opening balance is probably missing. Add it, "
                     "or work these units out by hand before filing."),
        )
        out.append(row)
    return out


def realised_report(db: Session, book: Book, names: dict[int, dict], start: date, end: date,
                    fmv: tuple[dict[int, Decimal], list[int]] | None = None) -> dict:
    """Realised gains of the lots sold from `start` to `end`: rows, the plain split, the split after
    grandfathering and indexation, Schedule CG lines and Schedule 112A rows. `data_gaps` lists the sales that
    took more units than the history explains (unexplained_sales), each also a warning, and `unexplained`
    totals them: those units are in none of the figures."""
    navs, missing = fmv if fmv is not None else tax.fmv_navs(db, book)
    sales = tax.sales_in(book, start, end, navs)

    def blank() -> dict:
        return {"equity_short": ZERO, "equity_long": ZERO, "other_short": ZERO, "other_long": ZERO,
                "cost": ZERO, "proceeds": ZERO, "gain": ZERO, "taxable_gain": ZERO}

    total, taxable = blank(), blank()
    per_client: dict[int, dict] = defaultdict(blank)
    rows = []
    for sold in sales:
        r, s, a = sold.realised, sold.scheme, sold.assessed
        cost, proceeds, cft = q2(r.cost), q2(r.proceeds), q2(a.cost_for_tax)
        gain, tgain = proceeds - cost, proceeds - cft
        asset = tax_rules.gains_asset(a.tax_class)
        for bucket in (total, per_client[r.client_id]):
            bucket[f"{asset}_{r.term}"] += gain
            bucket["cost"] += cost
            bucket["proceeds"] += proceeds
            bucket["gain"] += gain
            bucket["taxable_gain"] += tgain
        taxable[f"{asset}_{r.term}"] += tgain
        taxable["cost"] += cft
        taxable["proceeds"] += proceeds
        taxable["gain"] += tgain
        taxable["taxable_gain"] += tgain
        who = names.get(r.client_id, {})
        rows.append({
            "client_id": r.client_id, "client": who.get("name"), "pan": who.get("pan"),
            "scheme_id": s.id, "scheme": s.name, "isin": s.isin, "category": s.category,
            "folio_no": book.folios[r.folio_id].folio_no,
            "buy_date": r.buy_date, "sell_date": r.sell_date, "days_held": (r.sell_date - r.buy_date).days,
            "units": round(float(r.units), 4), "cost": float(cost), "proceeds": float(proceeds), "gain": float(gain),
            "term": r.term, "asset": asset, **tax.lot_fields(a),
        })

    def out(b: dict) -> dict:
        d = {k: float(v) for k, v in b.items()}
        d["short"] = float(b["equity_short"] + b["other_short"])
        d["long"] = float(b["equity_long"] + b["other_long"])
        return d

    warnings = []
    no_fmv = sorted({book.schemes[x.realised.scheme_id].name for x in sales if x.assessed.fmv_missing})
    if no_fmv:
        warnings.append("No NAV on 31 Jan 2018 for " + ", ".join(no_fmv) + ": the actual cost is used for units bought "
                        "before then. The NAV history has been asked for; open the report again later.")
    no_isin = sorted({x.scheme.name for x in sales if x.assessed.line == "ltcg_112a" and x.assessed.acquired == "BE"
                      and tax.utility_isin(x.scheme.isin) == tax.NO_ISIN})
    if no_isin:
        warnings.append("No ISIN on file for " + ", ".join(no_isin) + f": Schedule 112A says {tax.NO_ISIN}, as the "
                        "utility asks; put the ISIN in if you have it.")
    # scheme mergers are not sales (services/tax.build_tax_book); say which halves could not be matched
    warnings += getattr(book, "merger_notes", [])
    # units sold that the history does not explain have no lot, so no gain: say so, sale value and all
    gaps = unexplained_sales(db, book, names, start, end)
    warnings += [g["message"] for g in gaps]
    cg = tax.schedule_cg(sales, start.year)
    no_exemption = {"ltcg_112a": 0.0, "exemption_used": 0.0, "ltcg_112a_taxable": 0.0}
    return {
        "rows": sorted(rows, key=lambda x: (x["sell_date"], x["client"] or "", x["scheme"]), reverse=True),
        "summary": out(total), "taxable": out(taxable),
        "by_client": sorted(
            ({"client_id": cid, "client": names.get(cid, {}).get("name"), **out(b),
              **cg["by_client"].get(cid, no_exemption)} for cid, b in per_client.items()),
            key=lambda x: -x["gain"]),
        "schedule_cg": cg,
        "schedule_112a": tax.schedule_112a(sales),
        "warnings": warnings, "fmv_missing": missing,
        "data_gaps": gaps,
        "unexplained": {"sales": len(gaps), "units": round(sum(float(g["units"]) for g in gaps), 4),
                        "sale_value": float(sum((Decimal(str(g["sale_value"])) for g in gaps
                                                 if g["sale_value"] is not None), ZERO))},
        "disclaimer": tax.DISCLAIMER,
    }
