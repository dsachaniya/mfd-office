"""The office's business MIS (package P25): flows, SIP mining, AUM by registrar, change of broker,
redemption analysis, cross-sell and monthly targets.

Every figure is the firm's own business: funds bought through it (`Folio.held_via = "agent"`),
never what an investor holds elsewhere or added from a CAS statement, and never a registrar row
that was reversed. An ARN filter follows the folio's ARN; a SIP with no folio (or a folio with
no ARN) follows its client's ARN.
"""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..model_parts.broker_changes import BrokerChange
from ..model_parts.investor_master import SipEvent
from ..model_parts.scheme_codes import RtaSchemeCode
from ..models import TXN_IN, TXN_OUT, Arn, Client, Folio, RtaUpload, Scheme, Sip, Transaction
from ..deps import Scope
from .portfolio import Book, scoped_transactions
from .rows import amc_names, f, month_ends

ZERO = Decimal(0)
FLOW_IN = ("purchase", "sip")
FLOW_OUT = ("redemption", "swp")
RTA_LABELS = {"CAMS": "CAMS", "KFINTECH": "KFintech"}
UNKNOWN_RTA = "Not known"


def pct(part, whole) -> float | None:
    return round(float(part) / float(whole) * 100, 2) if part is not None and whole else None


def month_start(d: date, back: int = 0) -> date:
    y, m = d.year, d.month - back
    while m <= 0:
        y, m = y - 1, m + 12
    return date(y, m, 1)


def month_end(d: date) -> date:
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def next_month(d: date) -> date:
    return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)


# ---------------------------------------------------------------- transactions and flows

def live_txn():
    """Registrar rows that were reversed, or that undo another row, never count."""
    return or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok")


def business_txns(firm_id: int, arn_id: int | None, *columns):
    """SELECT of the firm's own transactions: agent-held folios, live rows, nothing from a CAS statement."""
    q = (select(*columns) if columns else select(Transaction)).select_from(Transaction).join(
        Folio, Folio.id == Transaction.folio_id).where(
        Transaction.firm_id == firm_id, Folio.held_via == "agent", Transaction.source != "cas", live_txn())
    if arn_id is not None:
        q = q.where(Folio.arn_id == arn_id)
    return q


OPENING_LOT = "OPEN"  # registrar opening balance: holdings older than the first file, or that came over by a TICOB


def sales_txns(firm_id: int, arn_id: int | None, *columns):
    """business_txns without opening-balance lots. An opening lot is written as a purchase so the units
    add up, but it is money that came in long ago or through a change of broker, never a sale. Use this for
    every flow and sales figure; units and AUM keep the lots."""
    return business_txns(firm_id, arn_id, *columns).where(Transaction.raw_type.is_distinct_from(OPENING_LOT))


def flows(db: Session, firm_id: int, arn_id: int | None, start: date, end: date) -> dict:
    """{purchase, sip, gross, redemption, net} between two dates, both included. Redemption includes SWP."""
    by: dict[str, Decimal] = defaultdict(Decimal)
    q = sales_txns(firm_id, arn_id, Transaction.type, func.sum(Transaction.amount)).where(
        Transaction.date >= start, Transaction.date <= end, Transaction.type.in_(FLOW_IN + FLOW_OUT)
    ).group_by(Transaction.type)
    for t, amount in db.execute(q):
        by[t] += amount or ZERO
    purchase, sip, out = by["purchase"], by["sip"], by["redemption"] + by["swp"]
    return {"purchase": f(purchase), "sip": f(sip), "gross": f(purchase + sip), "redemption": f(out),
            "net": f(purchase + sip - out)}


def monthly_flows(db: Session, firm_id: int, arn_id: int | None, start: date, end: date) -> dict[date, tuple[Decimal, Decimal]]:
    """(money in: purchase + SIP, money out: redemption + SWP) by month start, between two dates."""
    month = func.date_trunc("month", Transaction.date)
    q = sales_txns(firm_id, arn_id, month, Transaction.type, func.sum(Transaction.amount)).where(
        Transaction.date >= start, Transaction.date <= end, Transaction.type.in_(FLOW_IN + FLOW_OUT)
    ).group_by(month, Transaction.type)
    out: dict[date, list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
    for m, t, amount in db.execute(q):
        key = m.date() if hasattr(m, "date") else m
        out[key][0 if t in FLOW_IN else 1] += amount or ZERO
    return {k: (v[0], v[1]) for k, v in out.items()}


def monthly_net_sales(db: Session, firm_id: int, arn_id: int | None, start: date, end: date) -> dict[date, Decimal]:
    """Net sales (purchase + SIP - redemption - SWP) by month start."""
    return {k: i - o for k, (i, o) in monthly_flows(db, firm_id, arn_id, start, end).items()}


def with_business_flows(db: Session, firm_id: int, arn_id: int | None, points: list[dict]) -> list[dict]:
    """Replace the inflow, outflow and net of aum_history points (month ends, then today) with the firm's
    own sales in each point's month, so a chart of them agrees with every other flow figure. aum_history
    counts every row that moves units: CAS rows and opening-balance lots too."""
    if not points:
        return points
    by_month = monthly_flows(db, firm_id, arn_id, month_start(points[0]["date"]), points[-1]["date"])
    for p in points:
        i, o = by_month.get(month_start(p["date"]), (ZERO, ZERO))
        p.update(inflow=f(i), outflow=f(o), net=f(i - o))
    return points


def is_demo_data(db: Session, firm_id: int) -> bool:
    """True when every business transaction of the firm came from the demo seed (and there is one).
    Rows an investor brought in from a CAS statement are not business data and do not count either way."""
    business = [Transaction.firm_id == firm_id, Transaction.source != "cas"]
    if db.scalar(select(Transaction.id).where(*business).limit(1)) is None:
        return False
    real = db.scalar(select(Transaction.id).where(
        *business,
        or_(Transaction.upload_id.is_not(None), Transaction.rta_ref.is_(None), ~Transaction.rta_ref.like("SEED%")),
    ).limit(1))
    return real is None


# ---------------------------------------------------------------- SIPs

SIP_STATES = ("running", "forthcoming", "paused", "ceased", "expired", "rejected")
FREQ_MONTHS = {"Monthly": 1, "Quarterly": 3, "Half-yearly": 6, "Yearly": 12}


def business_sips(db: Session, firm_id: int, arn_id: int | None = None, kind: str | None = "SIP") -> list[Sip]:
    """The firm's own systematic instructions: on agent-held folios (or with no folio and not from a CAS)."""
    q = (select(Sip).join(Client, Client.id == Sip.client_id).outerjoin(Folio, Folio.id == Sip.folio_id)
         .where(Sip.firm_id == firm_id, Client.firm_id == firm_id,
                or_(Folio.held_via == "agent", and_(Sip.folio_id.is_(None), Sip.source != "cas")))
         .options(selectinload(Sip.scheme)))
    if kind:
        q = q.where(Sip.kind == kind)
    if arn_id is not None:
        q = q.where(or_(Folio.arn_id == arn_id, and_(Folio.arn_id.is_(None), Client.arn_id == arn_id)))
    return list(db.scalars(q.order_by(Sip.id)))


def sip_state(s: Sip, today: date) -> str:
    """One of SIP_STATES. A SIP ceased on or after its end date ran its course, so it is expired."""
    if s.status == "rejected":
        return "rejected"
    if s.status == "expired":
        return "expired"
    if s.status == "ceased":
        if s.ceased_on and s.end_date and s.ceased_on >= s.end_date:
            return "expired"
        return "ceased"
    if s.end_date and s.end_date < today:
        return "expired"  # the registrar has not marked it yet, but its last instalment is past
    if s.start_date > today:
        return "forthcoming"
    return "paused" if s.status == "paused" else "running"


def sip_began(s: Sip) -> date:
    return s.registered_on or s.start_date


ENDED = ("ceased", "expired", "rejected")


def stop_unknown(s: Sip, today: date) -> bool:
    """An ended SIP whose registrar row says when it stopped neither by a cease date nor by an end date
    that has passed. Common: perpetual SIPs end 31-12-2099, and a status-only row has no cease date."""
    return s.status in ENDED and s.ceased_on is None and (s.end_date is None or s.end_date > today)


def sip_stopped(s: Sip, today: date, last_paid: date | None = None) -> date | None:
    """The day a SIP stopped, or None while it runs (or runs to a future end date).

    For an ended SIP: its cease date; else its end date once that has passed; else (the stop date is
    not known) the day of its last instalment on file, or today when none is."""
    if s.status in ENDED:
        if s.ceased_on:
            return s.ceased_on
        if s.end_date and s.end_date <= today:
            return s.end_date
        return min(last_paid, today) if last_paid else today
    return s.end_date


def sip_live_on(s: Sip, d: date, today: date, last_paid: date | None = None) -> bool:
    """Whether a SIP was in the book on a day: started, and not yet stopped or past its last instalment."""
    if s.status == "rejected" or s.start_date > d:
        return False
    if d >= today and s.status in ("paused",) + ENDED:
        return False  # whatever dates it carries, an ended or paused SIP is not in today's book
    stop = sip_stopped(s, today, last_paid)
    if stop is None:
        return True
    return d < stop if s.status in ENDED else d <= stop


def instalment_rows(firm_id: int, *columns):
    """Payments into a SIP's folio, as evidence it was paid: SIP and purchase rows on agent-held folios
    that were not reversed, from any source (an investor's CAS shows a payment as well as a registrar
    file), never an opening-balance lot."""
    return (select(*columns).select_from(Transaction).join(Folio, Folio.id == Transaction.folio_id)
            .where(Transaction.firm_id == firm_id, Folio.held_via == "agent", live_txn(),
                   Transaction.type.in_(FLOW_IN), Transaction.raw_type.is_distinct_from(OPENING_LOT)))


def payments(db: Session, firm_id: int, sips: list[Sip], since: date | None = None) -> dict[int, list[tuple[date, Decimal]]]:
    """(date, amount) of every payment on file for each SIP (same client and scheme, and folio when the SIP
    has one), oldest first."""
    if not sips:
        return {}
    q = instalment_rows(firm_id, Transaction.client_id, Transaction.scheme_id, Transaction.folio_id, Transaction.date,
                        Transaction.amount).where(
        Transaction.client_id.in_({s.client_id for s in sips}), Transaction.scheme_id.in_({s.scheme_id for s in sips}))
    if since is not None:
        q = q.where(Transaction.date >= since)
    paid: dict[tuple[int, int], list[tuple[date, int, Decimal]]] = defaultdict(list)
    for cid, sid, folio_id, d, amount in db.execute(q):
        paid[(cid, sid)].append((d, folio_id, amount or ZERO))
    return {s.id: sorted((d, a) for d, fo, a in paid.get((s.client_id, s.scheme_id), []) if s.folio_id is None or fo == s.folio_id)
            for s in sips}


def is_instalment(s: Sip, amount: Decimal) -> bool:
    """A payment of this SIP's amount (to 1%, for stamp duty and rounding), not another SIP's in the same folio."""
    return abs(amount - s.amount) <= s.amount / 100


def last_instalments(db: Session, firm_id: int, sips: list[Sip], today: date) -> dict[int, date]:
    """The last instalment on file of each ended SIP whose stop date is not known (see stop_unknown)."""
    unknown = {s.id: s for s in sips if stop_unknown(s, today)}
    out = {}
    for sid, rows in payments(db, firm_id, list(unknown.values())).items():
        s = unknown[sid]
        dates = [d for d, a in rows if s.start_date <= d <= today and is_instalment(s, a)]
        if dates:
            out[sid] = dates[-1]
    return out


def known_stop(s: Sip, today: date, last_paid: dict[int, date]) -> date | None:
    """sip_stopped, but None for an ended SIP with no stop date and no instalment on file: it is out of
    today's book, but there is no month to count its stop in."""
    if stop_unknown(s, today) and s.id not in last_paid:
        return None
    return sip_stopped(s, today, last_paid.get(s.id))


def sip_trend(sips: list[Sip], months: int, today: date, last_paid: dict[int, date] | None = None) -> list[dict]:
    """The SIP book at each of the last `months` month ends and today: live count, monthly amount,
    and how many began and stopped in the month."""
    last_paid = last_paid or {}
    points = month_ends(months, today)
    out, prev = [], None
    for d in points:
        live = [s for s in sips if sip_live_on(s, d, today, last_paid.get(s.id))]
        started = sum(1 for s in sips if s.status != "rejected" and prev is not None and prev < sip_began(s) <= d)
        stopped = sum(1 for s in sips if s.status != "rejected" and prev is not None
                      and (stop := sip_stopped(s, today, last_paid.get(s.id))) is not None and prev < stop <= d)
        out.append({"date": d, "count": len(live), "amount": f(sum((s.amount for s in live), ZERO)),
                    "started": started, "stopped": stopped})
        prev = d
    return out[1:]  # the first point only anchors the month's starts and stops


def due_dates(s: Sip, start: date, end: date) -> list[date]:
    """Instalment dates of a SIP between two dates, for frequencies counted in months."""
    step = FREQ_MONTHS.get(s.frequency or "Monthly")
    if step is None:
        return []
    day = s.day or s.start_date.day
    out, m = [], month_start(start)
    while m <= end:
        if (m.year * 12 + m.month - s.start_date.year * 12 - s.start_date.month) % step == 0:
            due = date(m.year, m.month, min(day, calendar.monthrange(m.year, m.month)[1]))
            if (start <= due <= end and due >= s.start_date and (s.end_date is None or due <= s.end_date)
                    and (s.registered_on is None or due >= s.registered_on)):
                out.append(due)
        m = next_month(m)
    return out


@dataclass
class DataDates:
    """How far the firm's transaction data goes: the latest live row of each registrar's files, and one
    date for everything (the latest registrar file row, or, before any file is loaded, the latest business
    transaction of any kind). A payment check can look no further than these."""
    by_rta: dict[str, date]
    overall: date | None


def data_dates(db: Session, firm_id: int) -> DataDates:
    by_rta = {rta: d for rta, d in db.execute(
        select(RtaUpload.rta, func.max(Transaction.date)).join(RtaUpload, RtaUpload.id == Transaction.upload_id)
        .where(Transaction.firm_id == firm_id, live_txn(), Transaction.raw_type.is_distinct_from(OPENING_LOT))
        .group_by(RtaUpload.rta)) if d is not None}
    if by_rta:
        return DataDates(by_rta, max(by_rta.values()))
    return DataDates({}, db.scalar(sales_txns(firm_id, None, func.max(Transaction.date))))


def missing_sips(db: Session, firm_id: int, sips: list[Sip], today: date, months: int = 3, grace: int = 7,
                 dates: DataDates | None = None) -> list[dict]:
    """Running SIPs with an instalment due in the last `months` months (up to `grace` days ago) and no
    SIP or purchase row for the same client and scheme (and folio) within a few days of it.

    A due date is checked only up to the data date of the SIP's registrar (see DataDates), so a paused
    mailback or files not loaded yet never list every SIP as missed. A SIP whose registrar has sent no
    file while another's has is not checked at all. A payment seen only in an investor's CAS counts."""
    dates = dates or data_dates(db, firm_id)
    window_start = month_start(today, months)
    running = [s for s in sips if sip_state(s, today) == "running"]
    if not running or dates.overall is None:
        return []
    rtas = folio_rtas(db, firm_id, {s.folio_id for s in running if s.folio_id}) if dates.by_rta else {}

    def checked_to(s: Sip) -> date | None:
        rta = rtas.get(s.folio_id) if s.folio_id else None
        cap = dates.overall if not dates.by_rta or rta is None else dates.by_rta.get(rta)
        return min(today - timedelta(days=grace), cap) if cap else None

    ends = {s.id: checked_to(s) for s in running}
    running = [s for s in running if ends[s.id] is not None and s.start_date <= ends[s.id]]
    if not running:
        return []
    paid = payments(db, firm_id, running, window_start - timedelta(days=400))
    bounces: dict[int, SipEvent] = {}
    for e in db.scalars(select(SipEvent).where(SipEvent.firm_id == firm_id, SipEvent.kind == "bounce",
                                               SipEvent.sip_id.in_([s.id for s in running]))
                        .order_by(SipEvent.event_date)):
        bounces[e.sip_id] = e
    folios = {fo.id: fo.folio_no for fo in db.scalars(select(Folio).where(Folio.id.in_({s.folio_id for s in running if s.folio_id})))}
    people = {c.id: c for c in db.scalars(select(Client).where(Client.id.in_({s.client_id for s in running})))}

    out = []
    for s in running:
        end = ends[s.id]
        dates_paid = [d for d, _ in paid.get(s.id, [])]
        due = due_dates(s, max(window_start, s.start_date), end)
        if FREQ_MONTHS.get(s.frequency or "Monthly") is None:
            # weekly, fortnightly, daily: missing when nothing was paid in the five weeks before the data date
            check = end - timedelta(days=35)
            due = [end] if s.start_date <= check and not any(check <= d <= end for d in dates_paid) else []
            missed = due
        else:
            missed = [d for d in due if not any(d - timedelta(days=5) <= p <= d + timedelta(days=10) for p in dates_paid)]
        if not missed:
            continue
        c = people.get(s.client_id)
        bounce = bounces.get(s.id)
        out.append({
            "sip_id": s.id, "client_id": s.client_id, "client": c.name if c else None, "mobile": c.mobile if c else None,
            "scheme_id": s.scheme_id, "scheme": s.scheme.name, "folio_no": folios.get(s.folio_id),
            "amount": f(s.amount), "frequency": s.frequency, "day": s.day,
            "missed": missed, "missed_count": len(missed), "due_count": len(due),
            "last_paid": dates_paid[-1] if dates_paid else None, "checked_to": end,
            "bounce_reason": bounce.reason if bounce else None, "bounce_date": bounce.event_date if bounce else None,
        })
    return sorted(out, key=lambda r: (-r["missed_count"], r["client"] or ""))


def sip_mining(db: Session, firm_id: int, arn_id: int | None, today: date, *, kind: str = "SIP",
               maturing_days: int = 90, trend_months: int = 12, aum_by_client: dict[int, Decimal] | None = None) -> dict:
    """The SIP book cut every way an office asks about it."""
    sips = business_sips(db, firm_id, arn_id, kind)
    this_month = month_start(today)
    horizon = today + timedelta(days=maturing_days)
    names = {c.id: c for c in db.scalars(select(Client).where(Client.id.in_({s.client_id for s in sips})))} if sips else {}
    folios = {fo.id: fo.folio_no for fo in db.scalars(select(Folio).where(Folio.id.in_({s.folio_id for s in sips if s.folio_id})))}

    last_paid = last_instalments(db, firm_id, sips, today)
    rows = []
    for s in sips:
        state = sip_state(s, today)
        c = names.get(s.client_id)
        rows.append({
            "sip_id": s.id, "client_id": s.client_id, "client": c.name if c else None, "mobile": c.mobile if c else None,
            "scheme_id": s.scheme_id, "scheme": s.scheme.name, "category": s.scheme.category, "folio_no": folios.get(s.folio_id),
            "amount": f(s.amount), "frequency": s.frequency, "day": s.day, "start_date": s.start_date, "end_date": s.end_date,
            "registered_on": s.registered_on,
            # a cease date only when the registrar gave one, or an end date that has passed (never 31 Dec 2099)
            "ceased_on": s.ceased_on or (s.end_date if state == "ceased" and s.end_date and s.end_date <= today else None),
            # an ended SIP with no stop date: the last instalment on file stands in for it
            "last_paid": last_paid.get(s.id),
            "ceased_reason": s.ceased_reason, "source": s.source, "state": state,
            "new_this_month": state != "rejected" and this_month <= sip_began(s) <= today,
            "maturing": state in ("running", "paused") and s.end_date is not None and today <= s.end_date <= horizon,
        })

    def tally(pick) -> dict:
        chosen = [r for r in rows if pick(r)]
        return {"count": len(chosen), "amount": f(sum((Decimal(str(r["amount"])) for r in chosen), ZERO))}

    counts = {state: tally(lambda r, st=state: r["state"] == st) for state in SIP_STATES}
    counts["new_this_month"] = tally(lambda r: r["new_this_month"])
    counts["maturing"] = tally(lambda r: r["maturing"])
    stops = {s.id: known_stop(s, today, last_paid) for s in sips}
    counts["ceased_this_month"] = tally(lambda r: r["state"] == "ceased" and stops[r["sip_id"]] is not None
                                        and this_month <= stops[r["sip_id"]] <= today)

    # clients of the firm (in the ARN) with no running SIP
    cq = select(Client).where(Client.firm_id == firm_id)
    if arn_id is not None:
        cq = cq.where(Client.arn_id == arn_id)
    people = list(db.scalars(cq.order_by(Client.name)))
    running_clients = {r["client_id"] for r in rows if r["state"] == "running"}
    ever = {r["client_id"] for r in rows if r["state"] != "rejected"}
    aum = aum_by_client or {}
    no_sip = sorted(({"client_id": c.id, "client": c.name, "mobile": c.mobile, "email": c.email,
                      "aum": f(aum.get(c.id, ZERO)), "had_sip": c.id in ever}
                     for c in people if c.id not in running_clients), key=lambda r: (-(r["aum"] or 0), r["client"]))
    dates = data_dates(db, firm_id)
    missing = missing_sips(db, firm_id, sips, today, dates=dates)
    live = [s for s in sips if sip_state(s, today) == "running"]
    return {
        "as_on": today, "kind": kind, "month_start": this_month, "maturing_days": maturing_days,
        "counts": counts, "rows": rows,
        "book": {"count": len(live), "amount": f(sum((s.amount for s in live), ZERO)),
                 "investors": len({s.client_id for s in live}),
                 "average": f(sum((s.amount for s in live), ZERO) / len(live)) if live else None},
        "no_sip": no_sip, "no_sip_count": len(no_sip),
        "missing": missing, "missing_count": len(missing),
        # the Missing SIP list is checked against transactions up to these dates
        "data_date": dates.overall, "data_dates": {rta_label(k): v for k, v in sorted(dates.by_rta.items())},
        "trend": sip_trend(sips, trend_months, today, last_paid),
    }


# ---------------------------------------------------------------- registrar of a folio

def folio_rtas(db: Session, firm_id: int, folio_ids: set[int]) -> dict[int, str]:
    """CAMS or KFINTECH for each folio, from the strongest evidence there is: the registrar file a
    transaction came in, the registrar's own transaction or SIP reference, a change of broker row,
    then the fund house (every scheme of a fund house is serviced by one registrar, so a scheme
    code learned from any file names it). Folios with no evidence are left out."""
    ids = list(folio_ids)
    if not ids:
        return {}
    out: dict[int, str] = {}
    for fid, rta in db.execute(select(Transaction.folio_id, RtaUpload.rta).join(RtaUpload, RtaUpload.id == Transaction.upload_id)
                               .where(Transaction.firm_id == firm_id, Transaction.folio_id.in_(ids)).distinct()):
        out.setdefault(fid, rta)
    left = [i for i in ids if i not in out]
    if left:
        prefix = func.substr(Transaction.rta_ref, 1, 2)
        for fid, p in db.execute(select(Transaction.folio_id, prefix).where(
                Transaction.firm_id == firm_id, Transaction.folio_id.in_(left), prefix.in_(("C:", "K:"))).distinct()):
            out.setdefault(fid, "CAMS" if p == "C:" else "KFINTECH")
    left = [i for i in ids if i not in out]
    if left:
        for fid, rta in db.execute(select(BrokerChange.folio_id, BrokerChange.rta).where(
                BrokerChange.firm_id == firm_id, BrokerChange.folio_id.in_(left)).distinct()):
            out.setdefault(fid, rta)
    left = [i for i in ids if i not in out]
    if left:
        for fid, ref in db.execute(select(Sip.folio_id, Sip.rta_ref).where(
                Sip.firm_id == firm_id, Sip.folio_id.in_(left), Sip.rta_ref.is_not(None))):
            head = (ref or "").split(":", 1)[0].upper()
            if head in RTA_LABELS:
                out.setdefault(fid, head)
    left = [i for i in ids if i not in out]
    if left:
        amc_of = dict(db.execute(select(Folio.id, Folio.amc_id).where(Folio.id.in_(left))).all())
        by_amc: dict[int, str] = {}
        for amc_id, rta, n in db.execute(
                select(Scheme.amc_id, RtaSchemeCode.rta, func.count()).join(Scheme, Scheme.id == RtaSchemeCode.scheme_id)
                .where(Scheme.amc_id.in_(set(amc_of.values()))).group_by(Scheme.amc_id, RtaSchemeCode.rta)
                .order_by(func.count().desc())):
            by_amc.setdefault(amc_id, rta)
        for fid, amc_id in amc_of.items():
            if amc_id in by_amc:
                out[fid] = by_amc[amc_id]
    return out


def rta_label(code: str | None) -> str:
    return RTA_LABELS.get(code or "", UNKNOWN_RTA)


# ---------------------------------------------------------------- change of broker

def arn_key(code: str | None) -> str:
    text = re.sub(r"[^A-Z0-9]", "", (code or "").upper()).removeprefix("ARN")
    return text.lstrip("0") or text


def broker_changes(db: Session, firm_id: int, arn_id: int | None, start: date | None, end: date | None,
                   direction: str | None = None) -> dict:
    """Holdings that came to the firm (TICOB, in) or left it (TOCOB, out), with their value today."""
    q = select(BrokerChange).where(BrokerChange.firm_id == firm_id)
    if start:
        q = q.where(BrokerChange.date >= start)
    if end:
        q = q.where(BrokerChange.date <= end)
    if direction in ("in", "out"):
        q = q.where(BrokerChange.direction == direction)
    changes = list(db.scalars(q.order_by(BrokerChange.date.desc(), BrokerChange.id.desc())))
    if arn_id is not None:
        arn = db.scalar(select(Arn).where(Arn.id == arn_id, Arn.firm_id == firm_id))
        key = arn_key(arn.code) if arn else None
        folio_arn = dict(db.execute(select(Folio.id, Folio.arn_id).where(
            Folio.id.in_({c.folio_id for c in changes if c.folio_id}))).all())

        def ours(c: BrokerChange) -> bool:
            ours_code = c.to_arn if c.direction == "in" else c.from_arn
            if key and ours_code and arn_key(ours_code) == key:
                return True
            return not ours_code and c.folio_id is not None and folio_arn.get(c.folio_id) == arn_id
        changes = [c for c in changes if ours(c)]
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_({c.scheme_id for c in changes if c.scheme_id})))}
    people = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_({c.client_id for c in changes if c.client_id}))).all())

    rows, totals = [], {d: {"count": 0, "units": ZERO, "amount": ZERO, "value": ZERO, "folios": set()} for d in ("in", "out")}
    monthly: dict[date, dict] = {}
    for c in changes:
        s = schemes.get(c.scheme_id)
        value = (c.units or ZERO) * s.nav if s is not None and s.nav is not None and c.units is not None else None
        rows.append({
            "id": c.id, "date": c.date, "direction": c.direction, "rta": rta_label(c.rta), "client_id": c.client_id,
            "client": people.get(c.client_id), "folio_id": c.folio_id, "folio_no": c.folio_no, "scheme_id": c.scheme_id,
            "scheme": s.name if s else None, "scheme_code": c.scheme_code, "category": s.category if s else None,
            "from_arn": c.from_arn, "to_arn": c.to_arn, "units": round(float(c.units), 4) if c.units is not None else None,
            "amount": f(c.amount), "value": f(value),
        })
        t = totals[c.direction if c.direction in totals else "in"]
        t["count"] += 1
        t["units"] += c.units or ZERO
        t["amount"] += c.amount or ZERO
        t["value"] += value or ZERO
        t["folios"].add(c.folio_no)
        m = monthly.setdefault(c.date.replace(day=1), {"month": c.date.replace(day=1), "in": 0, "out": 0,
                                                        "in_amount": ZERO, "out_amount": ZERO})
        m[c.direction] = m.get(c.direction, 0) + 1
        m[f"{c.direction}_amount"] = m.get(f"{c.direction}_amount", ZERO) + (c.amount or ZERO)
    summary = {d: {"count": t["count"], "folios": len(t["folios"]), "amount": f(t["amount"]), "value": f(t["value"])}
               for d, t in totals.items()}
    return {
        "start": start, "end": end, "in": summary["in"], "out": summary["out"],
        "net_amount": f(totals["in"]["amount"] - totals["out"]["amount"]),
        "monthly": [{**m, "in_amount": f(m["in_amount"]), "out_amount": f(m["out_amount"])}
                    for _, m in sorted(monthly.items())],
        "rows": rows,
    }


# ---------------------------------------------------------------- redemptions and cross-sell

def redemption_analysis(db: Session, firm_id: int, arn_id: int | None, start: date, end: date,
                        names: dict[int, dict]) -> dict:
    """Redemptions and SWP in a period: by month, category, fund house and client, and which emptied a holding."""
    # the redemptions are the firm's own business rows; whether one emptied the holding is read from the
    # same rows the book (AUM) counts, CAS rows and opening lots included, so a holding built partly from
    # them is not taken for a full exit. Only holdings with a redemption in the period are replayed.
    cols = (Transaction.id, Transaction.date, Transaction.type, Transaction.client_id, Transaction.folio_id,
            Transaction.scheme_id, Transaction.amount)
    outs = db.execute(business_txns(firm_id, arn_id, *cols).where(
        Transaction.date >= start, Transaction.date <= end, Transaction.type.in_(FLOW_OUT))).all()
    out_ids = {r.id for r in outs}
    units: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    full_exit: dict[int, bool] = {}
    if outs:
        replay = scoped_transactions(Scope(firm_id, None, arn_id), end).with_only_columns(
            Transaction.id, Transaction.folio_id, Transaction.scheme_id, Transaction.type, Transaction.units
        ).where(Transaction.folio_id.in_({r.folio_id for r in outs}), Transaction.scheme_id.in_({r.scheme_id for r in outs}))
        for tid, folio_id, scheme_id, typ, u in db.execute(replay):
            key = (folio_id, scheme_id)
            if typ in TXN_IN:
                units[key] += u
            elif typ in TXN_OUT:
                units[key] -= u
            if tid in out_ids:
                full_exit[tid] = units[key] <= Decimal("0.001")
    outs.sort(key=lambda r: (r.date, r.id))
    picked = [(t, full_exit.get(t.id, False)) for t in outs]
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_({t.scheme_id for t, _ in picked})))}
    amcs = amc_names(db)
    folios = dict(db.execute(select(Folio.id, Folio.folio_no).where(Folio.id.in_({t.folio_id for t, _ in picked}))).all())

    def group(key_of) -> list[dict]:
        out: dict = {}
        for t, full in picked:
            k, name = key_of(t)
            b = out.setdefault(k, {"id": k, "name": name, "amount": ZERO, "count": 0, "full_exits": 0, "clients": set()})
            b["amount"] += t.amount
            b["count"] += 1
            b["full_exits"] += int(full)
            b["clients"].add(t.client_id)
        total = sum((b["amount"] for b in out.values()), ZERO)
        return sorted(({**b, "amount": f(b["amount"]), "clients": len(b["clients"]), "share": pct(b["amount"], total)}
                       for b in out.values()), key=lambda r: -r["amount"])

    rows = [{"txn_id": t.id, "date": t.date, "type": t.type, "client_id": t.client_id,
             "client": names.get(t.client_id, {}).get("name"), "folio_no": folios.get(t.folio_id),
             "scheme_id": t.scheme_id, "scheme": schemes[t.scheme_id].name if t.scheme_id in schemes else None,
             "category": schemes[t.scheme_id].category if t.scheme_id in schemes else None,
             "amount": f(t.amount), "full_exit": full} for t, full in reversed(picked)]
    total = sum((t.amount for t, _ in picked), ZERO)
    gross = flows(db, firm_id, arn_id, start, end)["gross"] or 0
    return {
        "start": start, "end": end, "total": f(total), "count": len(picked),
        "redemption": f(sum((t.amount for t, _ in picked if t.type == "redemption"), ZERO)),
        "swp": f(sum((t.amount for t, _ in picked if t.type == "swp"), ZERO)),
        "clients": len({t.client_id for t, _ in picked}), "full_exits": sum(1 for _, full in picked if full),
        "gross_sales": gross, "redemption_ratio": pct(total, gross),
        "monthly": sorted(group(lambda t: (t.date.replace(day=1), None)), key=lambda r: r["id"]),
        "by_category": group(lambda t: (schemes[t.scheme_id].category if t.scheme_id in schemes else "Other",) * 2),
        "by_amc": group(lambda t: (schemes[t.scheme_id].amc_id, amcs.get(schemes[t.scheme_id].amc_id, "Other"))
                        if t.scheme_id in schemes else (0, "Other")),
        "by_client": group(lambda t: (t.client_id, names.get(t.client_id, {}).get("name")))[:50],
        "rows": rows,
    }


def cross_sell(book: Book, names: dict[int, dict], clients: dict[int, Client]) -> dict:
    """Clients whose whole holding with the firm sits in one category (all Equity, all Debt …)."""
    by_client: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    schemes_of: dict[int, set[int]] = defaultdict(set)
    for h in book.open:
        by_client[h.client_id][book.schemes[h.scheme_id].category] += h.value
        schemes_of[h.client_id].add(h.scheme_id)
    rows = []
    for cid, cats in by_client.items():
        if len(cats) != 1:
            continue
        (category, value), = cats.items()
        c = clients.get(cid)
        rows.append({"client_id": cid, "client": names.get(cid, {}).get("name"), "mobile": c.mobile if c else None,
                     "email": c.email if c else None, "category": category, "aum": f(value),
                     "schemes": len(schemes_of[cid]), "missing": [k for k in ("Equity", "Debt", "Hybrid") if k != category]})
    rows.sort(key=lambda r: -(r["aum"] or 0))
    counts: dict[str, int] = defaultdict(int)
    for r in rows:
        counts[r["category"]] += 1
    return {"investors": len(by_client), "count": len(rows),
            "by_category": [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])],
            "rows": rows}


# ---------------------------------------------------------------- targets

@dataclass
class MonthActual:
    aum: float | None
    net_sales: float | None
    sip_book: float | None


def month_actuals(db: Session, firm_id: int, arn_id: int | None, months: list[date], today: date,
                  aum_at: dict[date, float]) -> dict[date, MonthActual]:
    """What was achieved in each month (first-of-month keys); months after today have none.
    `aum_at` maps a month-end date (or today) to the AUM then."""
    past = [m for m in months if m <= today]
    if not past:
        return {m: MonthActual(None, None, None) for m in months}
    sales = monthly_net_sales(db, firm_id, arn_id, min(past), min(month_end(max(past)), today))
    sips = business_sips(db, firm_id, arn_id, "SIP")
    last_paid = last_instalments(db, firm_id, sips, today)
    out = {}
    for m in months:
        if m > today:
            out[m] = MonthActual(None, None, None)
            continue
        point = min(month_end(m), today)
        book = sum((s.amount for s in sips if sip_live_on(s, point, today, last_paid.get(s.id))), ZERO)
        out[m] = MonthActual(aum_at.get(point), f(sales.get(m, ZERO)), f(book))
    return out
