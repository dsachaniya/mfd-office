"""Stale data: no registrar file from CAMS or KFintech for N days, late NAVs on schemes the firm's
clients hold, mailback requests that never arrived and inbound mail polling that keeps failing.

The mailback and inbound checks read the RTA automation tables directly:
- mailback: `mailback_requests` rows with status "overdue", unless a later request for the same
  registrar and report has arrived since;
- inbound: the firm's `inbound_settings` row with mailbox polling switched on and an
  `imap_last_error` from the last poll.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased

from ....model_parts.inbound_mail import InboundSettings
from ....model_parts.rta_credentials import MailbackRequest
from ....models import TXN_IN, TXN_OUT, Firm, RtaUpload, Scheme, Transaction
from ...rta.transactions import live
from ..engine import Found, Param, Rule, RunContext

GROUP = "Data"
RULES = [
    Rule("stale_rta", "No registrar file lately",
         "No CAMS or KFintech file loaded for the firm in this many days, so transactions and SIPs may be "
         "out of date.", GROUP, {"days": Param("Days without a file", 7, min=1, max=90)}, auto_resolve=True),
    Rule("nav_stale", "Late NAVs",
         "Schemes the firm's clients hold have a NAV older than this many business days, so values are "
         "out of date.", GROUP, {"business_days": Param("Business days", 3, min=1, max=30, unit="business days")},
         auto_resolve=True),
    Rule("mailback_overdue", "Mailback overdue",
         "A registrar mailback the firm asked for has not arrived in time.", GROUP, auto_resolve=True),
    Rule("inbound_errors", "Inbound mail errors",
         "Fetching registrar mail from the firm's mailbox keeps failing.", GROUP, auto_resolve=True),
]

RTAS = (("CAMS", "CAMS"), ("KFINTECH", "KFintech"))
LOADED = ("processed", "partial")  # an upload that brought data in


def check(ctx: RunContext) -> Iterator[Found]:
    if ctx.on("stale_rta"):
        yield from stale_rta(ctx)
    if ctx.on("nav_stale"):
        yield from nav_stale(ctx)
    if ctx.on("mailback_overdue"):
        yield from mailback_overdue(ctx)
    if ctx.on("inbound_errors"):
        yield from inbound_errors(ctx)


def stale_rta(ctx: RunContext) -> Iterator[Found]:
    days = ctx.param("stale_rta", "days")
    now = datetime.now(UTC)
    firm = ctx.db.get(Firm, ctx.firm_id)
    last = dict(ctx.db.execute(
        select(RtaUpload.rta, func.max(RtaUpload.uploaded_at))
        .where(RtaUpload.firm_id == ctx.firm_id, RtaUpload.status.in_(LOADED)).group_by(RtaUpload.rta)
    ).all())
    for code, name in RTAS:
        at = last.get(code)
        if at is None:
            if firm is not None and firm.created_at and firm.created_at > now - timedelta(days=days):
                continue  # a new firm has not had the time yet
            yield Found("stale_rta", code, f"No {name} file loaded yet", severity="info",
                        detail=f"Upload {name} files on the RTA files page, or have them mailed in, so the "
                               "book stays current.", payload={"rta": code, "last_file_at": None, "threshold_days": days})
            continue
        age = (now - at).days
        if age <= days:
            continue
        yield Found(
            "stale_rta", code, f"No {name} file for {age} days",
            severity="warning" if age < days * 2 else "critical",
            detail=f"The last {name} file was loaded on {at.astimezone(UTC):%d %b %Y}. Transactions, SIPs and "
                   f"values from {name} funds may be out of date.",
            due_on=(at + timedelta(days=days)).date(),
            payload={"rta": code, "last_file_at": at.isoformat(), "age_days": age, "threshold_days": days},
        )


def business_days_behind(nav_date, today) -> int:
    from ....routers.health import business_days_behind as behind

    return behind(nav_date, today)


def nav_stale(ctx: RunContext) -> Iterator[Found]:
    allowed = ctx.param("nav_stale", "business_days")
    signed = case((Transaction.type.in_(TXN_IN), Transaction.units), (Transaction.type.in_(TXN_OUT), -Transaction.units), else_=0)
    held = (select(Transaction.scheme_id).where(Transaction.firm_id == ctx.firm_id, live())
            .group_by(Transaction.scheme_id).having(func.sum(signed) > 0.001))
    rows = ctx.db.execute(select(Scheme.id, Scheme.name, Scheme.nav_date).where(Scheme.id.in_(held))).all()
    late = [(sid, name, nd) for sid, name, nd in rows
            if nd is None or business_days_behind(nd, ctx.today) > allowed]
    if not late:
        return
    late.sort(key=lambda r: (r[2] is not None, r[2]))
    oldest = next((nd for *_, nd in late if nd is not None), None)
    names = ", ".join(n for _, n, _ in late[:3]) + (f" and {len(late) - 3} more" if len(late) > 3 else "")
    yield Found(
        "nav_stale", "held", f"{len(late)} held scheme{'s' if len(late) != 1 else ''} with a late NAV",
        severity="warning",
        detail=f"{names}. " + (f"The oldest NAV is for {oldest:%d %b %Y}. " if oldest else "")
               + "Values shown for these funds are out of date until the NAVs come in.",
        payload={"schemes": [sid for sid, *_ in late[:50]], "count": len(late), "allowed_business_days": allowed},
    )


_overdue = aliased(MailbackRequest, name="overdue")


def mailback_overdue(ctx: RunContext) -> Iterator[Found]:
    later = select(MailbackRequest.id).where(
        MailbackRequest.firm_id == ctx.firm_id, MailbackRequest.rta == _overdue.rta,
        MailbackRequest.report == _overdue.report, MailbackRequest.status == "arrived",
        MailbackRequest.requested_at > _overdue.requested_at,
    ).exists()
    rows = ctx.db.execute(
        select(_overdue.id, _overdue.rta, _overdue.report, _overdue.requested_at)
        .where(_overdue.firm_id == ctx.firm_id, _overdue.status == "overdue", ~later)
        .order_by(_overdue.requested_at)
    ).all()
    if not rows:
        return
    count = len(rows)
    oldest = rows[0].requested_at
    reports = sorted({f"{'KFintech' if r.rta == 'KFINTECH' else r.rta} {r.report}" for r in rows})
    yield Found("mailback_overdue", "requests", f"{count} mailback request{'s' if count != 1 else ''} overdue",
                severity="warning",
                detail=f"{', '.join(reports[:4])}{' and more' if len(reports) > 4 else ''}: asked for since "
                       f"{oldest.astimezone(UTC):%d %b %Y} and not arrived. Check the RTA automation page and the "
                       "registered email's inbox.",
                payload={"count": count, "request_ids": [r.id for r in rows[:50]]})



def inbound_errors(ctx: RunContext) -> Iterator[Found]:
    row = ctx.db.execute(
        select(InboundSettings.imap_last_error, InboundSettings.imap_last_polled_at)
        .where(InboundSettings.firm_id == ctx.firm_id, InboundSettings.imap_enabled.is_(True),
               InboundSettings.imap_last_error.is_not(None), InboundSettings.imap_last_error != "")
    ).first()
    if row is None:
        return
    error, polled = row
    yield Found("inbound_errors", "mailbox", "Fetching registrar mail is failing", severity="warning",
                detail=f"The last try said: {str(error)[:200]}. Check the mailbox settings on the RTA inbox page.",
                payload={"last_polled_at": polled.isoformat() if polled else None})
