"""Risk profiling, model portfolios and drift.

Office (partner or staff):
- GET    /risk/questionnaire             the firm's questionnaire (or the built-in default) with scores and bands
- PUT    /risk/questionnaire             save the firm's own (questions, points, profile bands, review months)
- DELETE /risk/questionnaire             go back to the default
- GET    /risk/models                    the five model portfolios, the buckets and the drift threshold
- PUT    /risk/models/{profile}          set a profile's weights (they add up to 100)
- DELETE /risk/models/{profile}          back to the default weights
- GET    /risk/status                    every client: pending, link sent, submitted or expired, with drift
- POST   /risk/requests                  email clients a link to the questionnaire
- GET    /risk/clients/{id}              one client's profile, answers, history and fit against the model
- POST   /risk/clients/{id}/assessments  the office fills the questionnaire in with the client
- DELETE /risk/clients/{id}/request      withdraw an open link

Investor:
- GET  /risk/me    the questionnaire (without points), their profile and their fit against the model
- POST /risk/me    answer it
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import audit
from ..deps import CurrentUser, Db, Partner, get_client
from ..model_parts.risk import RiskAssessment, RiskModel, RiskQuestionnaire
from ..models import Client, Firm
from ..services import risk

router = APIRouter(prefix="/risk", tags=["risk"])


def _bad(exc: risk.RiskInputError) -> HTTPException:
    return HTTPException(422, str(exc))


# ---------------------------------------------------------------- questionnaire

class OptionIn(BaseModel):
    label: str = Field(max_length=160)
    score: int = Field(ge=0, le=20)


class QuestionIn(BaseModel):
    key: str | None = Field(default=None, max_length=40)
    text: str = Field(max_length=300)
    options: list[OptionIn] = Field(max_length=8)


class BandIn(BaseModel):
    profile: str
    min: int


class QuestionnaireIn(BaseModel):
    title: str = Field(max_length=160)
    questions: list[QuestionIn] = Field(max_length=30)
    bands: list[BandIn]
    review_months: int = Field(ge=1, le=60)


@router.get("/questionnaire")
def get_questionnaire(db: Db, user: Partner):
    return risk.questionnaire(db, user.firm_id)


@router.put("/questionnaire")
def put_questionnaire(body: QuestionnaireIn, request: Request, db: Db, user: Partner):
    try:
        cleaned = risk.clean_questionnaire(body.title, [q.model_dump() for q in body.questions],
                                           [b.model_dump() for b in body.bands], body.review_months)
    except risk.RiskInputError as exc:
        raise _bad(exc) from None
    before = risk.questionnaire(db, user.firm_id)
    row = risk.save_questionnaire(db, user.firm_id, user, cleaned)
    audit.record(db, request, "risk.questionnaire.save", "risk_questionnaire", row.id,
                 {"version": before["version"], "questions": len(before["questions"]), "bands": before["bands"]},
                 {"version": row.version, "questions": len(row.questions), "bands": row.bands,
                  "review_months": row.review_months})
    db.commit()
    return risk.questionnaire(db, user.firm_id)


@router.delete("/questionnaire")
def reset_questionnaire(request: Request, db: Db, user: Partner):
    row = db.scalar(select(RiskQuestionnaire).where(RiskQuestionnaire.firm_id == user.firm_id))
    if row is not None:
        audit.record(db, request, "risk.questionnaire.reset", "risk_questionnaire", row.id,
                     {"version": row.version, "questions": len(row.questions)}, None)
        db.delete(row)
        db.commit()
    return risk.questionnaire(db, user.firm_id)


# ---------------------------------------------------------------- model portfolios

class ModelIn(BaseModel):
    weights: dict[str, float]
    notes: str | None = Field(default=None, max_length=2000)


def _profile(value: str) -> str:
    if value not in risk.PROFILES:
        raise HTTPException(404, "No such risk profile")
    return value


def _models_out(db, firm_id: int) -> dict:
    models = risk.model_weights(db, firm_id)
    return {
        "buckets": [{"key": k, "label": label, "hint": hint} for k, label, hint in risk.BUCKETS],
        "threshold": risk.drift_threshold(db, firm_id),
        "models": [{"profile": p, "note": risk.PROFILE_NOTES[p], **models[p]} for p in risk.PROFILES],
    }


@router.get("/models")
def get_models(db: Db, user: Partner):
    return _models_out(db, user.firm_id)


@router.put("/models/{profile}")
def put_model(profile: str, body: ModelIn, request: Request, db: Db, user: Partner):
    profile = _profile(profile)
    try:
        weights = risk.clean_weights(body.weights)
    except risk.RiskInputError as exc:
        raise _bad(exc) from None
    before = risk.model_weights(db, user.firm_id)[profile]["weights"]
    row = risk.save_model(db, user.firm_id, profile, weights, body.notes, user)
    audit.record(db, request, "risk.model.save", "risk_model", row.id, {"profile": profile, "weights": before},
                 {"profile": profile, "weights": weights})
    db.commit()
    return _models_out(db, user.firm_id)


@router.delete("/models/{profile}")
def reset_model(profile: str, request: Request, db: Db, user: Partner):
    profile = _profile(profile)
    row = db.scalar(select(RiskModel).where(RiskModel.firm_id == user.firm_id, RiskModel.profile == profile))
    if row is not None:
        audit.record(db, request, "risk.model.reset", "risk_model", row.id, {"profile": profile, "weights": row.weights}, None)
        db.delete(row)
        db.commit()
    return _models_out(db, user.firm_id)


# ---------------------------------------------------------------- status and requests

@router.get("/status")
def status(db: Db, user: Partner, arn_id: Annotated[int | None, Query()] = None,
           status: Annotated[str | None, Query(pattern="^(pending|link_sent|submitted|expired)$")] = None):
    report = risk.status_report(db, user.firm_id, arn_id=arn_id)
    if status:
        report["items"] = [r for r in report["items"] if r["status"] == status]
    return report


class RequestsIn(BaseModel):
    client_ids: list[int] = Field(min_length=1, max_length=2000)


@router.post("/requests")
def send_requests(body: RequestsIn, request: Request, db: Db, user: Partner):
    ids = list(dict.fromkeys(body.client_ids))
    clients = list(db.scalars(select(Client).where(Client.firm_id == user.firm_id, Client.id.in_(ids))))
    if len(clients) != len(ids):
        raise HTTPException(404, "Client not found")
    firm = db.get(Firm, user.firm_id)
    result = risk.send_requests(db, firm, clients, user)
    audit.record(db, request, "risk.request.send", "client", ids[0] if len(ids) == 1 else None,
                 after={"sent": result["sent_ids"], "skipped": [s["client_id"] for s in result["skipped"]]})
    db.commit()
    return {"sent": result["sent"], "skipped": result["skipped"]}


@router.delete("/clients/{client_id}/request")
def cancel_request(client_id: int, request: Request, db: Db, user: Partner):
    client = get_client(db, user, client_id)
    n = risk.cancel_request(db, user.firm_id, client.id)
    if n:
        audit.record(db, request, "risk.request.cancel", "client", client.id, after={"cancelled": n})
    db.commit()
    return {"cancelled": n}


# ---------------------------------------------------------------- one client

def _history(db, firm_id: int, client_id: int) -> list[dict]:
    rows = db.scalars(select(RiskAssessment).where(
        RiskAssessment.firm_id == firm_id, RiskAssessment.client_id == client_id, RiskAssessment.status == "submitted",
    ).order_by(RiskAssessment.submitted_at.desc()).limit(20))
    return [risk.assessment_json(a) for a in rows]


@router.get("/clients/{client_id}")
def client_view(client_id: int, db: Db, user: Partner):
    client = get_client(db, user, client_id)
    out = risk.client_fit(db, user.firm_id, client)
    out["history"] = _history(db, user.firm_id, client.id)
    out["has_login"] = risk.has_login(db, client.id)
    return out


class AnswersIn(BaseModel):
    answers: dict[str, int]
    notes: str | None = Field(default=None, max_length=2000)


@router.post("/clients/{client_id}/assessments")
def office_fill(client_id: int, body: AnswersIn, request: Request, db: Db, user: Partner):
    client = get_client(db, user, client_id)
    before = client.risk_profile
    try:
        row = risk.submit(db, user.firm_id, client, body.answers, user, "office", notes=body.notes)
    except risk.RiskInputError as exc:
        raise _bad(exc) from None
    audit.record(db, request, "risk.assessment.office", "client", client.id, {"risk_profile": before},
                 {"risk_profile": row.profile, "score": row.score, "assessment_id": row.id})
    db.commit()
    return risk.assessment_json(row, with_answers=True)


# ---------------------------------------------------------------- the investor

def _investor(db, user) -> Client:
    if user.role != "client" or user.client_id is None:
        raise HTTPException(403, "Only an investor can answer their own risk profile")
    return get_client(db, user, user.client_id)


@router.get("/me")
def my_profile(db: Db, user: CurrentUser) -> dict[str, Any]:
    client = _investor(db, user)
    q = risk.questionnaire(db, user.firm_id)
    out = risk.client_fit(db, user.firm_id, client)
    if out["current"]:
        out["current"].pop("notes", None)  # the office's own notes stay with the office
    return {
        **out,
        "questionnaire": {"title": q["title"], "review_months": q["review_months"], "questions": risk.investor_questions(q)},
        "profiles": q["profiles"],
        "today": date.today(),
    }


@router.post("/me")
def answer(body: AnswersIn, request: Request, db: Db, user: CurrentUser):
    client = _investor(db, user)
    try:
        row = risk.submit(db, user.firm_id, client, body.answers, user, "investor")
    except risk.RiskInputError as exc:
        raise _bad(exc) from None
    audit.record(db, request, "risk.assessment.investor", "client", client.id, None,
                 {"risk_profile": row.profile, "score": row.score, "assessment_id": row.id})
    db.commit()
    out = risk.assessment_json(row, with_answers=True)
    out.pop("notes", None)
    return out
