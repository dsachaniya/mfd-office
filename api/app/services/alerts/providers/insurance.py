"""Insurance premiums and the dates money comes back from deposits and policies (package P38):
a premium falling due (or not recorded as paid and still within its grace period, shown as a
warning next to the advance notice of the premium after it), and a fixed deposit,
recurring deposit, bond, small savings scheme or policy reaching maturity or paying a money-back
instalment. Read from other_holdings; both close by themselves once the date has passed."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta

from sqlalchemy import select

from ....model_parts.other_holdings import OtherHolding
from ....models import Client
from ... import other_holdings as oh
from ...engage import rupees
from ..engine import Found, Param, Rule, RunContext

GROUP = "Insurance and deposits"
RULES = [
    Rule("premium_due", "Insurance premiums due",
         "A premium on a life, health, motor or other policy falls due, or was missed and is still within "
         "its grace period.", GROUP,
         {"days": Param("Warn this far ahead", 15, min=1, max=90),
          "mail_investor": Param("Email the investor too", True, kind="bool", unit="")}, auto_resolve=True, investor=True),
    Rule("holding_maturity", "Deposits and policies maturing",
         "A fixed deposit, recurring deposit, bond, small savings scheme or insurance policy matures, or a "
         "policy pays a money-back instalment.", GROUP,
         {"days": Param("Warn this far ahead", 30, min=1, max=365),
          "mail_investor": Param("Email the investor too", True, kind="bool", unit="")}, auto_resolve=True, investor=True),
]

FREQ_WORD = {"monthly": "monthly", "quarterly": "quarterly", "half_yearly": "half-yearly", "yearly": "yearly"}


def d(value: date) -> str:
    return f"{value:%d %b %Y}"


def ending(reference: str | None) -> str:
    """'policy ending 4321': enough to find it, without the whole number in an email."""
    ref = (reference or "").strip()
    return f" ending {ref[-4:]}" if len(ref) >= 4 else ""


def days_word(n: int) -> str:
    return f"{n} day{'s' if n != 1 else ''}"


def check(ctx: RunContext) -> Iterator[Found]:
    premium_on, maturity_on = ctx.on("premium_due"), ctx.on("holding_maturity")
    if not (premium_on or maturity_on):
        return
    rows = ctx.db.execute(
        select(OtherHolding, Client.arn_id).join(Client, Client.id == OtherHolding.client_id)
        .where(OtherHolding.firm_id == ctx.firm_id, Client.firm_id == ctx.firm_id, OtherHolding.status == "active",
               OtherHolding.kind.in_(oh.MATURING_KINDS))
        .order_by(OtherHolding.id)
    ).all()
    grace = oh.holdings_settings().premium_grace_days
    premium_until = ctx.today + timedelta(days=ctx.param("premium_due", "days")) if premium_on else None
    maturity_until = ctx.today + timedelta(days=ctx.param("holding_maturity", "days")) if maturity_on else None
    for h, arn_id in rows:
        if premium_until is not None:
            # a missed premium within its grace period, and the next one, each warned about on its own
            for e in oh.events(h, ctx.today, premium_until, grace):
                if e.what == "premium":
                    yield premium(ctx, h, arn_id, e.on)
        if maturity_until is not None:
            for e in oh.events(h, ctx.today, maturity_until, grace):
                if e.what in ("maturity", "money_back"):
                    yield maturity(ctx, h, arn_id, e)


def premium(ctx: RunContext, h: OtherHolding, arn_id: int | None, due: date) -> Found:
    left = (due - ctx.today).days
    kind = oh.SUBTYPES["insurance"].get(h.subtype or "", "Insurance").lower()
    what = f"{rupees(h.premium)} {FREQ_WORD.get(h.premium_frequency or '', '')} premium".replace("  ", " ")
    where = f" with {h.provider}" if h.provider else ""
    if left < 0:
        title = f"Premium overdue since {d(due)}: {h.name}"
        when = (f"was due {days_word(-left)} ago and is not recorded as paid. Pay it within the grace period "
                "to keep the cover, or mark it paid if it already is")
        severity = "warning"  # not known to be missed: it may be paid and not yet marked
    else:
        title = f"Premium due on {d(due)}: {h.name}"
        when = "is due today" if left == 0 else f"is due in {days_word(left)}"
        severity = "warning" if left <= 7 else "info"
    return Found(
        "premium_due", f"{h.id}:{due}", title, severity=severity,
        detail=f"The {what} on the {kind} policy{ending(h.reference)}{where} {when}.",
        client_id=h.client_id, arn_id=arn_id, due_on=due,
        payload={"holding_id": h.id, "amount": float(h.premium or 0), "days_left": left},
    )


def maturity(ctx: RunContext, h: OtherHolding, arn_id: int | None, e: oh.Event) -> Found:
    left = (e.on - ctx.today).days
    label = oh.KINDS.get(h.kind, "Holding").lower()
    amount = f" of about {rupees(e.amount)}" if e.amount else ""
    where = f" with {h.provider}" if h.provider else ""
    if e.what == "money_back":
        title = f"Money-back payout on {d(e.on)}: {h.name}"
        detail = f"The policy{ending(h.reference)}{where} pays out{amount} in {days_word(left)}."
    else:
        title = f"Matures on {d(e.on)}: {h.name}"
        detail = (f"The {label}{ending(h.reference)}{where} matures{amount} in {days_word(left)}. "
                  "Plan where the money goes next.")
    return Found(
        "holding_maturity", f"{h.id}:{e.what}:{e.on}", title, severity="warning" if left <= 7 else "info",
        detail=detail, client_id=h.client_id, arn_id=arn_id, due_on=e.on,
        payload={"holding_id": h.id, "what": e.what, "amount": float(e.amount) if e.amount else None, "days_left": left},
    )
