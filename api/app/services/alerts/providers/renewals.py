"""Renewals and records: ARNs (and EUINs, once a validity date is kept for them) running out at
60, 30 and 7 days, minors turning 18, and clients whose KYC is not verified or whose folios name
no nominee."""

from __future__ import annotations

import calendar
from collections.abc import Iterator
from datetime import date, timedelta

from sqlalchemy import func, or_, select

from ....model_parts.investor_master import FolioNominee
from ....models import Arn, Client, Folio
from .. import registrars
from ..engine import Found, Param, Rule, RunContext

RULES = [
    Rule("arn_expiry", "ARN and EUIN renewals",
         "An ARN (or EUIN) runs out. Warned three times: at the first, second and last mark.", "Renewals",
         {"first_days": Param("First warning", 60, min=1, max=365),
          "second_days": Param("Second warning", 30, min=1, max=365),
          "last_days": Param("Last warning", 7, min=0, max=365)},
         auto_resolve=True),
    Rule("minor_major", "Minors turning 18",
         "A minor investor turns 18: the folios need a change of status from minor to major, with the "
         "investor's own KYC and bank account.", "Clients",
         {"days": Param("Warn this far ahead", 60, min=1, max=365)}, auto_resolve=True, investor=True),
    Rule("kyc_nominee", "KYC or nominee missing",
         "A client's KYC is not marked verified, or a folio bought through the firm names no nominee "
         "(only folios at a registrar whose investor master file has brought nominees in are checked).", "Clients",
         auto_resolve=True),
]


def d(value: date) -> str:
    return f"{value:%d %b %Y}"


def add_years(day: date, years: int) -> date:
    y = day.year + years
    return date(y, day.month, min(day.day, calendar.monthrange(y, day.month)[1]))


def check(ctx: RunContext) -> Iterator[Found]:
    if ctx.on("arn_expiry"):
        yield from arn_expiry(ctx)
    if ctx.on("minor_major"):
        yield from minors(ctx)
    if ctx.on("kyc_nominee"):
        yield from kyc_nominee(ctx)


def stage(days_left: int, marks: list[int]) -> int | None:
    """The tightest warning mark already reached: 45 days left with marks 60/30/7 → 60."""
    reached = [m for m in marks if days_left <= m]
    return min(reached) if reached else None


def arn_expiry(ctx: RunContext) -> Iterator[Found]:
    marks = sorted({ctx.param("arn_expiry", k) for k in ("first_days", "second_days", "last_days")}, reverse=True)
    euin_till = getattr(Arn, "euin_valid_till", None)  # a column a later change may add
    for arn in ctx.db.scalars(select(Arn).where(Arn.firm_id == ctx.firm_id).order_by(Arn.id)):
        dates = [("ARN", arn.code, arn.valid_till)]
        if euin_till is not None and arn.euin:
            dates.append(("EUIN", arn.euin, getattr(arn, "euin_valid_till", None)))
        for what, code, till in dates:
            if till is None:
                continue
            days = (till - ctx.today).days
            if days < 0:
                yield Found(
                    "arn_expiry", f"{what.lower()}:{arn.id}:{till}:expired", f"{what} {code} expired on {d(till)}",
                    severity="critical", arn_id=arn.id, due_on=till,
                    detail="Business cannot be placed and trail commission can stop under a lapsed "
                           f"{what}. Renew it with AMFI and update the date under Settings, ARNs.",
                    payload={"what": what, "code": code, "days_left": days},
                )
                continue
            mark = stage(days, marks)
            if mark is None:
                continue
            severity = "critical" if mark == marks[-1] else "warning" if len(marks) > 1 and mark == marks[-2] else "info"
            yield Found(
                "arn_expiry", f"{what.lower()}:{arn.id}:{till}:{mark}",
                f"{what} {code} expires on {d(till)} ({days} day{'s' if days != 1 else ''})",
                severity=severity, arn_id=arn.id, due_on=till,
                detail=f"Renew it with AMFI before {d(till)} ({arn.holder_name}). Update the new date under "
                       "Settings, ARNs once it is renewed.",
                payload={"what": what, "code": code, "days_left": days, "mark": mark},
            )


def minors(ctx: RunContext) -> Iterator[Found]:
    """Clients whose 18th birthday falls between 30 days ago and the warning window."""
    days = ctx.param("minor_major", "days")
    born_after, born_before = add_years(ctx.today - timedelta(days=30), -18), add_years(ctx.today + timedelta(days=days), -18)
    rows = ctx.db.execute(
        select(Client.id, Client.name, Client.dob, Client.arn_id)
        .where(Client.firm_id == ctx.firm_id, Client.dob.is_not(None), Client.dob >= born_after, Client.dob <= born_before)
        .order_by(Client.dob)
    ).all()
    for cid, name, dob, arn_id in rows:
        turns = add_years(dob, 18)
        past = turns <= ctx.today
        yield Found(
            "minor_major", f"{cid}:{turns}",
            f"Turned 18 on {d(turns)}" if past else f"Turns 18 on {d(turns)}",
            severity="warning" if past else "info", client_id=cid, arn_id=arn_id, due_on=turns,
            detail="The folios held as a minor need a change of status to major: the investor's own KYC, "
                   "bank account and signature, sent to each fund house. Until then payouts and new "
                   "instalments can be held back.",
            payload={"dob": dob.isoformat()},
        )


def kyc_nominee(ctx: RunContext) -> Iterator[Found]:
    """One alert per client, naming what is missing."""
    db, firm_id = ctx.db, ctx.firm_id
    kyc = dict(db.execute(
        select(Client.id, Client.kyc_status).where(Client.firm_id == firm_id, func.lower(Client.kyc_status) != "verified")
    ).all())
    no_nominee: dict[int, list[str]] = {}
    amcs = covered_amcs(ctx)
    if amcs:
        named = select(FolioNominee.id).where(
            FolioNominee.firm_id == firm_id, FolioNominee.client_id == Folio.client_id,
            (FolioNominee.folio_id == Folio.id) | (FolioNominee.folio_no == Folio.folio_no),
        ).exists()
        for cid, folio_no in db.execute(
            select(Folio.client_id, Folio.folio_no).join(Client, Client.id == Folio.client_id)
            .where(Client.firm_id == firm_id, Folio.held_via == "agent", Folio.amc_id.in_(amcs), ~named)
            .order_by(Folio.client_id, Folio.folio_no)
        ).all():
            no_nominee.setdefault(cid, []).append(folio_no)
    ids = set(kyc) | set(no_nominee)
    if not ids:
        return
    arns = dict(db.execute(select(Client.id, Client.arn_id).where(Client.id.in_(ids))).all())
    for cid in sorted(ids):
        missing, parts = [], []
        if cid in kyc:
            missing.append("kyc")
            parts.append(f"KYC is {kyc[cid] or 'not recorded'}, not verified.")
        folios = no_nominee.get(cid, [])
        if folios:
            missing.append("nominee")
            shown = ", ".join(folios[:5]) + (f" and {len(folios) - 5} more" if len(folios) > 5 else "")
            parts.append(f"No nominee on folio{'s' if len(folios) != 1 else ''} {shown}.")
        title = ("KYC not verified and nominee missing" if len(missing) == 2
                 else "KYC not verified" if missing == ["kyc"] else "Nominee missing")
        yield Found("kyc_nominee", f"{cid}:{'+'.join(missing)}", title, severity="info", client_id=cid,
                    arn_id=arns.get(cid), detail=" ".join(parts), payload={"missing": missing, "folios": folios[:20]})


def covered_amcs(ctx: RunContext) -> set[int]:
    """Fund houses whose folios an investor master file has covered: those with a nominee the
    registrar sent for one of the firm's folios, and the others served by the same registrar. A
    folio elsewhere is never called nominee-less only because its registrar's master was not loaded."""
    db, firm_id = ctx.db, ctx.firm_id
    seen = set(db.scalars(
        select(Folio.amc_id).distinct().join(FolioNominee, (FolioNominee.client_id == Folio.client_id) & or_(
            FolioNominee.folio_id == Folio.id, FolioNominee.folio_no == Folio.folio_no))
        .join(Client, Client.id == Folio.client_id)
        .where(FolioNominee.firm_id == firm_id, FolioNominee.source == "rta", Client.firm_id == firm_id)
    ))
    if not seen:
        return set()
    held = set(db.scalars(
        select(Folio.amc_id).distinct().join(Client, Client.id == Folio.client_id)
        .where(Client.firm_id == firm_id, Folio.held_via == "agent")
    ))
    amc_rta = registrars.amc_registrars(db, firm_id, held | seen)
    loaded = {amc_rta[a] for a in seen if a in amc_rta}
    return seen | {a for a in held if amc_rta.get(a) in loaded}
