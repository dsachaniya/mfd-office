"""SIP alerts: bounces and rejections the registrar reported (sip_events), SIPs stopped or paused,
SIPs ending soon, and SIPs with no instalment in the window their frequency expects.

Every rule here closes by itself: a bounce or stop once it is older than the look-back, an ending
SIP once its end date has passed, a missed SIP once an instalment arrives."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta

from sqlalchemy import func, or_, select

from ....model_parts.investor_master import SipEvent
from ....models import Client, Folio, Scheme, Sip, Transaction
from ...engage import rupees
from ...rta.transactions import live
from .. import registrars
from ..engine import Found, Param, Rule, RunContext

GROUP = "SIPs"
RULES = [
    Rule("sip_bounce", "SIP bounces and rejections",
         "The registrar reported an instalment that bounced or a registration that was rejected.", GROUP,
         {"lookback_days": Param("Look back", 30, min=1, max=365),
          "mail_investor": Param("Email the investor too", False, kind="bool", unit="")},
         auto_resolve=True, investor=True),
    Rule("sip_stopped", "SIPs stopped or paused",
         "A SIP was ceased, cancelled, rejected or paused at the registrar.", GROUP,
         {"lookback_days": Param("Look back", 30, min=1, max=365)}, auto_resolve=True, investor=True),
    Rule("sip_ending", "SIPs ending soon",
         "A running SIP reaches its end date: a good time to talk about renewing it.", GROUP,
         {"days": Param("Warn this far ahead", 30, min=1, max=365)}, auto_resolve=True, investor=True),
    Rule("sip_missed", "Missed SIP instalments",
         "A running SIP has no instalment in the window its frequency expects (a monthly SIP: a month "
         "plus the grace days).", GROUP,
         {"grace_days": Param("Grace days", 10, min=0, max=90)}, auto_resolve=True, investor=True),
]

# how often each frequency should bring an instalment, in days
CYCLE_DAYS = {"Daily": 1, "Weekly": 7, "Fortnightly": 14, "Monthly": 31, "Quarterly": 92, "Half-yearly": 183,
              "Yearly": 366}
INSTALMENT_TYPES = ("sip", "purchase")
EVENT_WORDS = {"bounce": "bounced", "rejected": "was rejected", "paused": "was paused"}


def d(value: date | None) -> str:
    return f"{value:%d %b %Y}" if value else "an unknown date"


def check(ctx: RunContext) -> Iterator[Found]:
    if ctx.on("sip_bounce") or ctx.on("sip_stopped"):
        yield from events(ctx)
    if ctx.on("sip_stopped"):
        yield from stopped(ctx)
    if ctx.on("sip_ending"):
        yield from ending(ctx)
    if ctx.on("sip_missed"):
        yield from missed(ctx)


def events(ctx: RunContext) -> Iterator[Found]:
    """Each bounce or rejection is its own alert (the same event never twice); a pause event is a
    stopped SIP."""
    db, firm_id, today = ctx.db, ctx.firm_id, ctx.today
    kinds = [k for k, rule in (("bounce", "sip_bounce"), ("rejected", "sip_bounce"), ("paused", "sip_stopped"))
             if ctx.on(rule)]
    lookback = max(ctx.param(r, "lookback_days") for r in ("sip_bounce", "sip_stopped") if ctx.on(r))
    since = today - timedelta(days=lookback)
    rows = db.execute(
        select(SipEvent, Sip, Scheme.name, Client.id, Client.arn_id)
        .outerjoin(Sip, (Sip.id == SipEvent.sip_id) & (Sip.firm_id == firm_id))
        .outerjoin(Scheme, Scheme.id == Sip.scheme_id)
        .outerjoin(Client, (Client.id == func.coalesce(SipEvent.client_id, Sip.client_id)) & (Client.firm_id == firm_id))
        .where(SipEvent.firm_id == firm_id, SipEvent.kind.in_(kinds),
               or_(SipEvent.event_date >= since, SipEvent.event_date.is_(None) & (func.date(SipEvent.created_at) >= since)))
        .order_by(SipEvent.id)
    ).all()
    for ev, sip, scheme, client_id, arn_id in rows:
        rule = "sip_stopped" if ev.kind == "paused" else "sip_bounce"
        if not ctx.on(rule) or (ev.event_date and ev.event_date < today - timedelta(days=ctx.param(rule, "lookback_days"))):
            continue
        what = "SIP registration" if ev.kind == "rejected" else "SIP" if ev.kind == "paused" else "SIP instalment"
        title = f"{what} {EVENT_WORDS.get(ev.kind, ev.kind)}" + (f": {scheme}" if scheme else "")
        head = " ".join(x for x in (rupees(ev.amount) if ev.amount else None,
                                    f"on {d(ev.event_date)}" if ev.event_date else None) if x)
        detail = ", ".join(x for x in (head, f"folio {ev.folio_no}" if ev.folio_no else None) if x)
        if ev.reason:
            detail = f"{detail}. Reason: {ev.reason}" if detail else f"Reason: {ev.reason}"
        yield Found(
            rule, f"event:{ev.id}", title, severity="warning" if ev.kind != "paused" else "info",
            detail=(detail[:1].upper() + detail[1:]) if detail else None, client_id=client_id, arn_id=arn_id,
            due_on=ev.event_date,
            payload={"sip_event_id": ev.id, "sip_id": ev.sip_id, "event": ev.kind, "rta": ev.rta,
                     "amount": float(ev.amount) if ev.amount is not None else None},
        )


def _sips(ctx: RunContext, *where):
    return ctx.db.execute(
        select(Sip, Scheme.name, Client.arn_id, Folio.folio_no)
        .join(Scheme, Scheme.id == Sip.scheme_id)
        .join(Client, Client.id == Sip.client_id)
        .outerjoin(Folio, Folio.id == Sip.folio_id)
        .where(Sip.firm_id == ctx.firm_id, Client.firm_id == ctx.firm_id, *where)
        .order_by(Sip.id)
    ).all()


def _label(sip: Sip) -> str:
    return {"SIP": "SIP", "STP": "STP", "SWP": "SWP"}.get(sip.kind or "SIP", "SIP")


def stopped(ctx: RunContext) -> Iterator[Found]:
    since = ctx.today - timedelta(days=ctx.param("sip_stopped", "lookback_days"))
    rows = _sips(ctx, or_(
        Sip.status.in_(("ceased", "rejected")) & (Sip.ceased_on >= since),
        Sip.status == "paused",
    ))
    for sip, scheme, arn_id, folio_no in rows:
        label = _label(sip)
        if sip.status == "paused":
            title, severity = f"{label} paused: {scheme}", "info"
        else:
            word = "rejected" if sip.status == "rejected" else "stopped"
            title, severity = f"{label} {word}: {scheme}", "warning"
        detail = f"{rupees(sip.amount)} {sip.frequency.lower()}"
        if sip.ceased_on:
            detail += f", stopped on {d(sip.ceased_on)}"
        if sip.ceased_reason:
            detail += f". Reason: {sip.ceased_reason}"
        yield Found(
            "sip_stopped", f"sip:{sip.id}:{sip.status}:{sip.ceased_on or ''}", title, severity=severity, detail=detail,
            client_id=sip.client_id, arn_id=arn_id, due_on=sip.ceased_on,
            payload={"sip_id": sip.id, "status": sip.status, "folio": folio_no},
        )


def ending(ctx: RunContext) -> Iterator[Found]:
    until = ctx.today + timedelta(days=ctx.param("sip_ending", "days"))
    rows = _sips(ctx, Sip.status == "active", Sip.end_date.is_not(None), Sip.end_date >= ctx.today, Sip.end_date <= until)
    for sip, scheme, arn_id, folio_no in rows:
        days = (sip.end_date - ctx.today).days
        yield Found(
            "sip_ending", f"sip:{sip.id}:{sip.end_date}", f"{_label(sip)} ends on {d(sip.end_date)}: {scheme}",
            severity="warning" if days <= 7 else "info",
            detail=f"{rupees(sip.amount)} {sip.frequency.lower()}, {days} day{'s' if days != 1 else ''} to go. "
                   "Renew it if the goal is still ahead.",
            client_id=sip.client_id, arn_id=arn_id, due_on=sip.end_date,
            payload={"sip_id": sip.id, "folio": folio_no, "days_left": days},
        )


def last_instalments(ctx: RunContext) -> dict[tuple[int, int, int], date]:
    """(client, scheme, folio) → the latest live instalment date, for the firm's whole book."""
    rows = ctx.db.execute(
        select(Transaction.client_id, Transaction.scheme_id, Transaction.folio_id, func.max(Transaction.date))
        .where(Transaction.firm_id == ctx.firm_id, Transaction.type.in_(INSTALMENT_TYPES), live())
        .group_by(Transaction.client_id, Transaction.scheme_id, Transaction.folio_id)
    ).all()
    return {(c, s, f): last for c, s, f, last in rows}


def missed(ctx: RunContext) -> Iterator[Found]:
    """The gap is measured to the day the firm's data from the SIP's registrar is known up to, not
    to today: a registrar file that has not been loaded for a while is a stale-data alert, not a
    missed instalment. A SIP with no data date to judge by is left out."""
    grace = ctx.param("sip_missed", "grace_days")
    rows = _sips(ctx, Sip.status == "active", Sip.kind == "SIP", Sip.start_date <= ctx.today)
    if not rows:
        return
    last = last_instalments(ctx)
    by_holding: dict[tuple[int, int], date] = {}
    for (c, s, _f), when in last.items():
        if by_holding.get((c, s)) is None or when > by_holding[(c, s)]:
            by_holding[(c, s)] = when
    amcs = dict(ctx.db.execute(select(Scheme.id, Scheme.amc_id).where(Scheme.id.in_({sip.scheme_id for sip, *_ in rows}))).all())
    amc_rta = registrars.amc_registrars(ctx.db, ctx.firm_id, set(amcs.values()))
    known, latest_any = registrars.data_dates(ctx.db, ctx.firm_id, amc_rta)
    # a fund house whose registrar the data does not show: the oldest registrar date (or, with no
    # registrar data at all, the latest transaction), so a lagging file never reads as a miss
    fallback = min(known.values()) if known else latest_any
    for sip, scheme, arn_id, folio_no in rows:
        cycle = CYCLE_DAYS.get(sip.frequency)
        if cycle is None:
            continue  # an unusual frequency is left out rather than guessed
        rta = amc_rta.get(amcs.get(sip.scheme_id))
        as_of = known.get(rta) if rta else fallback  # no data from its registrar at all: nothing to judge by
        if as_of is None:
            continue
        as_of = min(as_of, ctx.today)
        window = cycle + grace
        latest = last.get((sip.client_id, sip.scheme_id, sip.folio_id)) if sip.folio_id else by_holding.get(
            (sip.client_id, sip.scheme_id))
        since = max(latest, sip.start_date) if latest else sip.start_date
        if sip.end_date and sip.end_date < since + timedelta(days=cycle):
            continue  # it has run its course
        if (as_of - since).days <= window:
            continue
        gap = (ctx.today - since).days
        what = f"no instalment since {d(latest)}" if latest and latest >= sip.start_date else \
            f"no instalment since it started on {d(sip.start_date)}"
        yield Found(
            "sip_missed", f"sip:{sip.id}:{since}", f"Missed SIP: {scheme}",
            severity="warning",
            detail=f"{rupees(sip.amount)} {sip.frequency.lower()}, {what} ({gap} days). "
                   "Check the mandate and the bank balance.",
            client_id=sip.client_id, arn_id=arn_id, due_on=since + timedelta(days=cycle),
            payload={"sip_id": sip.id, "folio": folio_no, "last_instalment": latest.isoformat() if latest else None,
                     "days": gap, "window_days": window, "rta": rta, "data_as_of": as_of.isoformat()},
        )
