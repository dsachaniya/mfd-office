from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter
from sqlalchemy import func, select

from ..deps import Db, Partner, Scope
from ..models import Client, Folio
from ..services import business_mis as mis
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
    if arn_id:
        client_q = client_q.where(Client.arn_id == arn_id)
    # the firm's own SIP book: agent-held folios, following the folio's ARN (the client's when the folio has none)
    live = [s for s in mis.business_sips(db, user.firm_id, arn_id, "SIP") if mis.sip_state(s, today) == "running"]
    ending = sorted(
        (s for s in live if s.end_date and today <= s.end_date <= today + timedelta(days=60)), key=lambda s: s.end_date
    )

    # money in and out in the last 30 days: the firm's own business only (agent-held folios in the ARN,
    # never funds held elsewhere, rows from a CAS statement or reversed registrar rows)
    flows = mis.flows(db, user.firm_id, arn_id, today - timedelta(days=30), today)

    # birthdays and money held elsewhere follow the ARN switch through the client's own ARN: an outside
    # folio carries another distributor's ARN (or none), so Folio.arn_id cannot pick this ARN's clients
    people_q = select(Client).where(Client.firm_id == user.firm_id)
    if arn_id:
        people_q = people_q.where(Client.arn_id == arn_id)
    people = db.scalars(people_q).all()
    occasions = []
    for c in people:
        for kind, d in (("Birthday", c.dob), ("Anniversary", c.anniversary)):
            if d and (when := next_occurrence(d, today)) <= today + timedelta(days=14):
                occasions.append({"client_id": c.id, "client": c.name, "kind": kind, "date": when})
    # what the firm's clients hold outside it: money the agent could ask about
    arn_clients = [c.id for c in people] if arn_id else None
    elsewhere = sum((h.value for h in build_book(db, Scope(user.firm_id, arn_clients, None, "external")).open),
                    Decimal(0))
    elsewhere_q = (
        select(func.count(func.distinct(Folio.client_id))).join(Client, Client.id == Folio.client_id)
        .where(Client.firm_id == user.firm_id, Folio.held_via == "external")
    )
    if arn_id:
        elsewhere_q = elsewhere_q.where(Client.arn_id == arn_id)
    elsewhere_clients = db.scalar(elsewhere_q)

    top = sorted(by_client.items(), key=lambda kv: -kv[1])[:8]
    return {
        "aum": f(value), "cost": f(cost), "gain": f(value - cost), "xirr": book.xirr(),
        "clients": db.scalar(client_q), "investors": len(by_client), "folios": len({h.folio_id for h in book.open}),
        "sip_count": len(live), "sip_monthly": f(sum((s.amount for s in live), Decimal(0))),
        "flows_30d": {"lumpsum": flows["purchase"], "sip": flows["sip"], "redemption": flows["redemption"],
                      "net": flows["net"]},
        "by_category": [{"name": k, "value": f(v)} for k, v in sorted(by_category.items(), key=lambda kv: -kv[1])],
        "by_amc": [{"name": k, "value": f(v)} for k, v in sorted(by_amc.items(), key=lambda kv: -kv[1])[:8]],
        "top_clients": [{"client_id": cid, "client": names.get(cid, {}).get("name"), "value": f(v)} for cid, v in top],
        # AUM at each month end; its money in and out are the firm's own sales, as in flows_30d
        "history": mis.with_business_flows(db, user.firm_id, arn_id, aum_history(db, scope, 12)),
        "occasions": sorted(occasions, key=lambda o: o["date"]),
        "sips_ending": [{"id": s.id, "client_id": s.client_id, "client": names.get(s.client_id, {}).get("name"),
                         "scheme": s.scheme.name, "amount": f(s.amount), "end_date": s.end_date} for s in ending[:8]],
        "held_elsewhere": f(elsewhere), "held_elsewhere_clients": elsewhere_clients,
    }
