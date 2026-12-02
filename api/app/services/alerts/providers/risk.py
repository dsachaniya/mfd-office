"""Risk profiles: a profile due for review (lapsed, or lapsing soon), and a client whose funds
have drifted from their profile's model portfolio.

Both close by themselves: a new answer to the questionnaire gives a new assessment (the old
alert is not found again), and a rebalanced portfolio drops back under the threshold."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

from sqlalchemy import select

from ....models import Client
from ... import risk
from ..engine import Found, Param, Rule, RunContext

GROUP = "Risk profiles"
RULES = [
    Rule("risk_review_due", "Risk profile review due",
         "A client's risk profile has lapsed, or lapses soon, and needs answering again.", GROUP,
         {"days": Param("Warn this far ahead", 30, min=0, max=180)}, auto_resolve=True),
    Rule("model_drift", "Drift from the model portfolio",
         "A client's mix of funds has moved away from the model portfolio for their risk profile.", GROUP,
         {"drift_pct": Param("Alert at this much drift", risk.DEFAULT_DRIFT_PCT, min=1, max=100, unit="%"),
          "min_value": Param("Only for portfolios worth at least", 10000, min=0, max=100_000_000, unit="₹")},
         auto_resolve=True),
]


def d(value) -> str:
    return f"{value:%d %b %Y}"


def check(ctx: RunContext) -> Iterator[Found]:
    if ctx.on("risk_review_due"):
        yield from review_due(ctx)
    if ctx.on("model_drift"):
        yield from drift(ctx)


def review_due(ctx: RunContext) -> Iterator[Found]:
    until = ctx.today + timedelta(days=ctx.param("risk_review_due", "days"))
    clients = {c.id: c for c in ctx.db.scalars(select(Client).where(Client.firm_id == ctx.firm_id))}
    for cid, found in risk.latest(ctx.db, ctx.firm_id, clients).items():
        sub = found["submitted"]
        if sub is None or sub.valid_until is None or sub.valid_until > until:
            continue
        c = clients[cid]
        lapsed = sub.valid_until < ctx.today
        sent = found["request"]
        asked = f" A link to answer again was sent on {d(sent.requested_at)}." if sent and sent.requested_at else ""
        yield Found(
            "risk_review_due", f"{cid}:{sub.id}",
            f"Risk profile {'expired' if lapsed else 'due for review'} on {d(sub.valid_until)}",
            severity="warning" if lapsed else "info",
            detail=f"{sub.profile} (score {sub.score} of {sub.max_score}), answered on {d(sub.submitted_at)}. "
                   f"Send the questionnaire again or fill it in with the client.{asked}",
            client_id=cid, arn_id=c.arn_id, due_on=sub.valid_until,
            payload={"assessment_id": sub.id, "profile": sub.profile, "expired": lapsed},
        )


def drift(ctx: RunContext) -> Iterator[Found]:
    threshold = ctx.param("model_drift", "drift_pct")
    floor = ctx.param("model_drift", "min_value")
    clients = {c.id: c for c in ctx.db.scalars(
        select(Client).where(Client.firm_id == ctx.firm_id, Client.risk_profile.is_not(None)))}
    profiles = {cid: risk.normal_profile(c.risk_profile) for cid, c in clients.items()}
    profiles = {cid: p for cid, p in profiles.items() if p}
    if not profiles:
        return
    models = risk.model_weights(ctx.db, ctx.firm_id)
    values = risk.allocations(ctx.db, ctx.firm_id, list(profiles))
    for cid, profile in profiles.items():
        fit = risk.fit(profile, values.get(cid, {}), models, threshold)
        if not fit or fit["drift"] is None or fit["total"] < floor or fit["drift"] < threshold:
            continue
        gaps = sorted((r for r in fit["rows"] if r["diff_pct"]), key=lambda r: -abs(r["diff_pct"]))[:2]
        words = "; ".join(f"{r['label']} {r['actual_pct']:.0f}% against {r['target_pct']:.0f}%" for r in gaps)
        yield Found(
            "model_drift", str(cid), f"Drifted {fit['drift']:.0f}% from the {profile} model",
            severity="warning",
            detail=f"{words}. About {fit['drift']:.0f}% of the money would have to move to match the model "
                   f"(alert at {threshold}%).",
            client_id=cid, arn_id=clients[cid].arn_id,
            payload={"profile": profile, "drift": fit["drift"], "largest": fit["largest"], "value": fit["total"]},
        )
