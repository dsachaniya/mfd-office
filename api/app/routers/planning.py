"""Planning: calculators beyond the basic ones, and saved retirement cash-flow plans.

- GET /planning/calc/<name>: one calculator's answer from its inputs (query parameters). The
  maths is in services/planning.py; nothing is saved, so every signed-in user may use them
  (the office and the investor portal show the same calculators).
- /planning/retirement-plans: a retirement plan saved for one client, worked out again on
  every read. The office makes, changes and deletes them; an investor may read their family's.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..deps import ClientScope, CurrentUser, Db, Partner, get_client
from ..model_parts.planning import RetirementPlan
from ..models import Client, User
from ..services import planning as calc

router = APIRouter(prefix="/planning", tags=["planning"])


# ------------------------------------------------------------ calculators

@router.get("/calc/sip-stepup")
def sip_stepup(q: Annotated[calc.StepUpIn, Query()], _: CurrentUser):
    return calc.sip_stepup(**q.model_dump())


@router.get("/calc/sip-delay")
def sip_delay(q: Annotated[calc.DelayIn, Query()], _: CurrentUser):
    return calc.sip_delay(**q.model_dump())


@router.get("/calc/stp")
def stp(q: Annotated[calc.StpIn, Query()], _: CurrentUser):
    return calc.stp(**q.model_dump())


@router.get("/calc/swp")
def swp(q: Annotated[calc.SwpIn, Query()], _: CurrentUser):
    return calc.swp(**q.model_dump())


@router.get("/calc/lumpsum-sip")
def lumpsum_sip(q: Annotated[calc.LumpSipIn, Query()], _: CurrentUser):
    return calc.lumpsum_sip(**q.model_dump())


@router.get("/calc/retirement")
def retirement(q: Annotated[calc.RetirementInputs, Query()], _: CurrentUser):
    return calc.retirement(**q.model_dump())


@router.get("/calc/insurance")
def insurance(q: Annotated[calc.InsuranceIn, Query()], _: CurrentUser):
    return calc.insurance_need(**q.model_dump())


@router.get("/calc/income-tax")
def income_tax(q: Annotated[calc.TaxIn, Query()], _: CurrentUser):
    return calc.income_tax(**q.model_dump())


# ------------------------------------------------------------ saved retirement plans

class PlanIn(BaseModel):
    client_id: int
    name: str = Field(default="Retirement plan", min_length=2, max_length=160)
    inputs: calc.RetirementInputs
    notes: str | None = Field(default=None, max_length=4000)


class PlanPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=160)
    inputs: calc.RetirementInputs | None = None
    notes: str | None = Field(default=None, max_length=4000)


def plan_row(db, plan: RetirementPlan, result: bool = False) -> dict[str, Any]:
    client = db.get(Client, plan.client_id)
    inputs = calc.RetirementInputs(**plan.inputs)
    worked = calc.retirement(**inputs.model_dump())
    row: dict[str, Any] = {
        "id": plan.id, "client_id": plan.client_id, "client": client.name if client else None,
        "family": client.family.name if client and client.family else None,
        "name": plan.name, "notes": plan.notes, "inputs": inputs.model_dump(),
        "created_at": plan.created_at, "updated_at": plan.updated_at,
        "summary": {k: worked[k] for k in ("corpus_needed", "projected_corpus", "gap", "funded_pct", "additional_sip",
                                          "lumpsum_needed", "runs_out_at_age")},
    }
    if result:
        row["result"] = worked
        row["as_on"] = date.today()
    return row


def get_plan(db, user: User, plan_id: int) -> RetirementPlan:
    plan = db.get(RetirementPlan, plan_id)
    if not plan or plan.firm_id != user.firm_id:
        raise HTTPException(404, "Plan not found")
    try:
        get_client(db, user, plan.client_id)
    except HTTPException:
        raise HTTPException(404, "Plan not found") from None
    return plan


def check_inputs(inputs: calc.RetirementInputs) -> None:
    if inputs.retire_age < inputs.age:
        raise HTTPException(422, "The retirement age cannot be below the present age")
    if inputs.life_expectancy <= inputs.retire_age:
        raise HTTPException(422, "Plan until an age after retirement")


@router.get("/retirement-plans")
def list_plans(db: Db, scope: ClientScope):
    q = select(RetirementPlan).join(Client, Client.id == RetirementPlan.client_id).where(
        RetirementPlan.firm_id == scope.firm_id, Client.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        q = q.where(RetirementPlan.client_id.in_(scope.client_ids))
    if scope.arn_id is not None:
        q = q.where(Client.arn_id == scope.arn_id)
    return [plan_row(db, p) for p in db.scalars(q.order_by(RetirementPlan.updated_at.desc(), RetirementPlan.id.desc()))]


@router.post("/retirement-plans", status_code=201)
def create_plan(body: PlanIn, db: Db, user: Partner):
    client = get_client(db, user, body.client_id)
    check_inputs(body.inputs)
    plan = RetirementPlan(firm_id=user.firm_id, client_id=client.id, name=body.name.strip(), inputs=body.inputs.model_dump(),
                          notes=(body.notes or "").strip() or None, created_by=user.id)
    db.add(plan)
    db.commit()
    return plan_row(db, plan, result=True)


@router.get("/retirement-plans/{plan_id}")
def read_plan(plan_id: int, db: Db, user: CurrentUser):
    """The plan, its inputs and the whole cash flow."""
    return plan_row(db, get_plan(db, user, plan_id), result=True)


@router.patch("/retirement-plans/{plan_id}")
def update_plan(plan_id: int, body: PlanPatch, db: Db, user: Partner):
    plan = get_plan(db, user, plan_id)
    data = body.model_dump(exclude_unset=True)
    if body.name is not None:
        plan.name = body.name.strip()
    if body.inputs is not None:
        check_inputs(body.inputs)
        plan.inputs = body.inputs.model_dump()
    if "notes" in data:
        plan.notes = (body.notes or "").strip() or None
    db.commit()
    return plan_row(db, plan, result=True)


@router.delete("/retirement-plans/{plan_id}", status_code=204)
def delete_plan(plan_id: int, db: Db, user: Partner):
    db.delete(get_plan(db, user, plan_id))
    db.commit()
