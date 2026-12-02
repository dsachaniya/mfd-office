"""The dashboard's money held elsewhere and its birthdays follow the ARN switch, like every other figure."""

from decimal import Decimal

from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.deps import Scope
from app.models import Arn, Client, Folio, User
from app.services.portfolio import build_book
from app.services.rows import f


def test_held_elsewhere_and_occasions_follow_the_arn(partner):
    with SessionLocal() as db:
        firm_id = db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))
        arns = list(db.scalars(select(Arn.id).where(Arn.firm_id == firm_id).order_by(Arn.id)))
        expected = {}
        for arn_id in arns:
            ids = list(db.scalars(select(Client.id).where(Client.firm_id == firm_id, Client.arn_id == arn_id)))
            outside = {cid for cid in db.scalars(
                select(Folio.client_id).where(Folio.client_id.in_(ids), Folio.held_via == "external"))} if ids else set()
            value = sum((h.value for h in build_book(db, Scope(firm_id, ids, None, "external")).open), Decimal(0))
            expected[arn_id] = (set(ids), len(outside), f(value))

    whole = partner.get("/api/dashboard").json()
    assert arns, "the demo firm has at least one ARN"
    for arn_id, (ids, outside_clients, value) in expected.items():
        d = partner.get(f"/api/dashboard?arn_id={arn_id}").json()
        assert d["clients"] == len(ids)
        assert d["held_elsewhere_clients"] == outside_clients <= d["clients"]
        assert d["held_elsewhere"] == value <= whole["held_elsewhere"]
        assert {o["client_id"] for o in d["occasions"]} <= ids
    # the ARNs' shares add up to no more than the whole firm's (clients without an ARN make up the rest)
    assert sum(e[1] for e in expected.values()) <= whole["held_elsewhere_clients"]
    if len(arns) > 1:
        # one ARN's view is not the firm-wide figure (the bug this guards against)
        assert any(partner.get(f"/api/dashboard?arn_id={a}").json()["held_elsewhere_clients"]
                   != whole["held_elsewhere_clients"] for a in arns) or whole["held_elsewhere_clients"] == 0
