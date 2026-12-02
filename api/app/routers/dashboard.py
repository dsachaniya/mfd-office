from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter
from sqlalchemy import func, select

from ..deps import Db, Partner, Scope
from ..models import Client, Order, Sip, Transaction
from ..services.portfolio import build_book
from ..services.rows import amc_names, aum_history, client_names, f

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


def next_occurrence(d: date, today: date) -> date:
    try:
        nxt = d.replace(year=today.year)
    except ValueError:  # 29 Feb
        nxt = date(today.year, 3, 1)
    return nxt if nxt >= today else nxt.replace(year=today.year + 1)


@router.get("")
def dashboard(db: Db, user: Partner, arn_id: int | None = None):
    scope = Scope(user.firm_id, None, arn_id)
    today = date.today()
    book = build_book(db, scope)
    names, amcs = client_names(db, user.firm_id), amc_names(db)

    cost = sum((h.cost for h in book.open), Decimal(0))
    value = sum((h.value for h in book.open), Decimal(0))
    by_category: dict[str, Decimal] = defaultdict(Decimal)
    by_amc: dict[str, Decimal] = defaultdict(Decimal)
    by_client: dict[int, Decimal] = defaultdict(Decimal)
    for h in book.open:
        s = book.schemes[h.scheme_id]
        by_category[s.category] += h.value
        by_amc[amcs.get(s.amc_id, "Other")] += h.value
        by_client[h.client_id] += h.value

    client_q = select(func.count()).select_from(Client).where(Client.firm_id == user.firm_id)
    sip_q = select(Sip).where(Sip.firm_id == user.firm_id)
    if arn_id:
        client_q = client_q.where(Client.arn_id == arn_id)
        sip_q = sip_q.join(Client, Client.id == Sip.client_id).where(Client.arn_id == arn_id)
    sips = list(db.scalars(sip_q))
    live = [s for s in sips if s.status == "active" and s.kind == "SIP"]
    ending = sorted(
        (s for s in live if s.end_date and today <= s.end_date <= today + timedelta(days=60)), key=lambda s: s.end_date
    )

    month_ago = today - timedelta(days=30)
    flows = {"purchase": Decimal(0), "sip": Decimal(0), "redemption": Decimal(0)}
    for t_type, amount in db.execute(
        select(Transaction.type, func.sum(Transaction.amount))
        .where(Transaction.firm_id == user.firm_id, Transaction.date >= month_ago,
               Transaction.type.in_(flows.keys()))
        .group_by(Transaction.type)
    ):
        flows[t_type] = amount

    people = db.scalars(select(Client).where(Client.firm_id == user.firm_id)).all()
    occasions = []
    for c in people:
        for kind, d in (("Birthday", c.dob), ("Anniversary", c.anniversary)):
            if d and (when := next_occurrence(d, today)) <= today + timedelta(days=14):
                occasions.append({"client_id": c.id, "client": c.name, "kind": kind, "date": when})
    orders = db.scalars(
        select(Order).where(Order.firm_id == user.firm_id).order_by(Order.placed_at.desc()).limit(8)
    ).all()

    top = sorted(by_client.items(), key=lambda kv: -kv[1])[:8]
    return {
        "aum": f(value), "cost": f(cost), "gain": f(value - cost), "xirr": book.xirr(),
        "clients": db.scalar(client_q), "investors": len(by_client), "folios": len({h.folio_id for h in book.open}),
        "sip_count": len(live), "sip_monthly": f(sum((s.amount for s in live), Decimal(0))),
        "flows_30d": {"lumpsum": f(flows["purchase"]), "sip": f(flows["sip"]), "redemption": f(flows["redemption"]),
                      "net": f(flows["purchase"] + flows["sip"] - flows["redemption"])},
        "by_category": [{"name": k, "value": f(v)} for k, v in sorted(by_category.items(), key=lambda kv: -kv[1])],
        "by_amc": [{"name": k, "value": f(v)} for k, v in sorted(by_amc.items(), key=lambda kv: -kv[1])[:8]],
        "top_clients": [{"client_id": cid, "client": names.get(cid, {}).get("name"), "value": f(v)} for cid, v in top],
        "history": aum_history(db, scope, 12),
        "occasions": sorted(occasions, key=lambda o: o["date"]),
        "sips_ending": [{"id": s.id, "client_id": s.client_id, "client": names.get(s.client_id, {}).get("name"),
                         "scheme": s.scheme.name, "amount": f(s.amount), "end_date": s.end_date} for s in ending[:8]],
        "recent_orders": [{"id": o.id, "client": names.get(o.client_id, {}).get("name"), "scheme": o.scheme.name,
                           "kind": o.kind, "amount": f(o.amount), "status": o.status, "placed_at": o.placed_at}
                          for o in orders],
    }
