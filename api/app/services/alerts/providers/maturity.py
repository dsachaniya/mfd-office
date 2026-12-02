"""Dates money frees up: ELSS units leaving their three-year lock-in, and closed-ended funds
(FMPs, fixed-term plans) reaching maturity, for holdings that still have units.

Both close by themselves once the date has passed (the window no longer finds them), so an ELSS
SIP's monthly unlocks never pile up."""

from __future__ import annotations

import calendar
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import case, func, select

from ....models import TXN_IN, TXN_OUT, Client, Folio, Scheme, Transaction
from ...engage import rupees
from ...rta.transactions import live
from ..engine import Found, Param, Rule, RunContext

GROUP = "Maturities"
RULES = [
    Rule("elss_lockin", "ELSS lock-in ending",
         "ELSS units bought three years ago become free to redeem or switch.", GROUP,
         {"days": Param("Warn this far ahead", 30, min=1, max=180)}, auto_resolve=True, investor=True),
    Rule("maturity", "Closed-ended and FMP maturities",
         "A closed-ended fund or fixed maturity plan a client holds reaches its maturity date.", GROUP,
         {"days": Param("Warn this far ahead", 30, min=1, max=365),
          "mail_investor": Param("Email the investor too", False, kind="bool", unit="")},
         auto_resolve=True, investor=True),
]

LOCK_IN_YEARS = 3
EPSILON = Decimal("0.001")


def d(value: date) -> str:
    return f"{value:%d %b %Y}"


def add_years(day: date, years: int) -> date:
    y = day.year + years
    return date(y, day.month, min(day.day, calendar.monthrange(y, day.month)[1]))


def check(ctx: RunContext) -> Iterator[Found]:
    if ctx.on("elss_lockin"):
        yield from elss(ctx)
    if ctx.on("maturity"):
        yield from maturities(ctx)


def held_units(ctx: RunContext, *where) -> dict[tuple[int, int, int], Decimal]:
    """(client, folio, scheme) → units held now, for holdings that meet `where`."""
    signed = case((Transaction.type.in_(TXN_IN), Transaction.units),
                  (Transaction.type.in_(TXN_OUT), -Transaction.units), else_=0)
    rows = ctx.db.execute(
        select(Transaction.client_id, Transaction.folio_id, Transaction.scheme_id, func.sum(signed))
        .join(Scheme, Scheme.id == Transaction.scheme_id)
        .where(Transaction.firm_id == ctx.firm_id, live(), *where)
        .group_by(Transaction.client_id, Transaction.folio_id, Transaction.scheme_id)
    ).all()
    return {(c, f, s): Decimal(u or 0) for c, f, s, u in rows if Decimal(u or 0) > EPSILON}


def _client_arns(ctx: RunContext, ids: set[int]) -> dict[int, int | None]:
    if not ids:
        return {}
    return dict(ctx.db.execute(select(Client.id, Client.arn_id).where(Client.firm_id == ctx.firm_id, Client.id.in_(ids))).all())


def elss(ctx: RunContext) -> Iterator[Found]:
    """One alert per holding and unlock month: the first lot that frees up in the window, with
    the amount bought in all the lots that free up in it."""
    until = ctx.today + timedelta(days=ctx.param("elss_lockin", "days"))
    held = held_units(ctx, Scheme.is_elss.is_(True))
    if not held:
        return
    # lots bought between three years before today and three years before the window's end
    first, last = add_years(ctx.today, -LOCK_IN_YEARS), add_years(until, -LOCK_IN_YEARS)
    lots = ctx.db.execute(
        select(Transaction.client_id, Transaction.folio_id, Transaction.scheme_id, Transaction.date,
               Transaction.amount, Scheme.name, Folio.folio_no)
        .join(Scheme, Scheme.id == Transaction.scheme_id).join(Folio, Folio.id == Transaction.folio_id)
        .where(Transaction.firm_id == ctx.firm_id, Scheme.is_elss.is_(True), Transaction.type.in_(("purchase", "sip", "switch_in")),
               Transaction.date >= first, Transaction.date <= last, live())
        .order_by(Transaction.date)
    ).all()
    groups: dict[tuple[int, int, int], dict] = {}
    for c, f, s, bought, amount, scheme, folio_no in lots:
        if (c, f, s) not in held:
            continue
        g = groups.setdefault((c, f, s), {"unlock": add_years(bought, LOCK_IN_YEARS), "amount": Decimal(0), "lots": 0,
                                         "scheme": scheme, "folio": folio_no})
        g["amount"] += Decimal(amount or 0)
        g["lots"] += 1
    arns = _client_arns(ctx, {c for c, _, _ in groups})
    for (c, f, s), g in groups.items():
        unlock: date = g["unlock"]
        lots_word = f"{g['lots']} purchase{'s' if g['lots'] != 1 else ''}"
        yield Found(
            "elss_lockin", f"{f}:{s}:{unlock:%Y-%m}", f"ELSS lock-in ends on {d(unlock)}: {g['scheme']}",
            severity="info",
            detail=f"{lots_word} worth {rupees(g['amount'])} (at cost) {'become' if g['lots'] != 1 else 'becomes'} free to redeem or switch by {d(until)}. "
                   f"Folio {g['folio']}.",
            client_id=c, arn_id=arns.get(c), due_on=unlock,
            payload={"folio_id": f, "scheme_id": s, "amount": float(g["amount"]), "lots": g["lots"]},
        )


def maturities(ctx: RunContext) -> Iterator[Found]:
    until = ctx.today + timedelta(days=ctx.param("maturity", "days"))
    held = held_units(ctx, Scheme.is_closed_ended.is_(True), Scheme.maturity_date.is_not(None),
                      Scheme.maturity_date >= ctx.today, Scheme.maturity_date <= until)
    if not held:
        return
    schemes = {s.id: s for s in ctx.db.scalars(select(Scheme).where(Scheme.id.in_({s for _, _, s in held})))}
    folios = dict(ctx.db.execute(select(Folio.id, Folio.folio_no).where(Folio.id.in_({f for _, f, _ in held}))).all())
    arns = _client_arns(ctx, {c for c, _, _ in held})
    for (c, f, s), units in held.items():
        scheme = schemes[s]
        due: date = scheme.maturity_date
        days = (due - ctx.today).days
        value = f" (about {rupees(units * scheme.nav)} at the latest NAV)" if scheme.nav else ""
        yield Found(
            "maturity", f"{f}:{s}:{due}", f"Matures on {d(due)}: {scheme.name}",
            severity="warning" if days <= 7 else "info",
            detail=f"{units:,.3f} units{value} in folio {folios.get(f, '')}, {days} day{'s' if days != 1 else ''} to go. "
                   "Plan where the money goes next.",
            client_id=c, arn_id=arns.get(c), due_on=due,
            payload={"folio_id": f, "scheme_id": s, "units": float(units), "days_left": days},
        )
