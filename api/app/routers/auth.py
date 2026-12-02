from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import select

from ..config import settings
from ..deps import CurrentUser, Db
from ..models import Firm, User
from ..security import COOKIE, hash_password, make_token, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


class Login(BaseModel):
    email: str
    password: str


class PasswordChange(BaseModel):
    current: str
    new: str


def me_payload(db, user: User) -> dict:
    firm = db.get(Firm, user.firm_id)
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "role": user.role,
        "client_id": user.client_id,
        "firm": {
            "id": firm.id,
            "name": firm.name,
            "tagline": firm.tagline,
            "brand_color": firm.brand_color,
            "contact_email": firm.contact_email,
            "phone": firm.phone,
        },
    }


@router.post("/login")
def login(body: Login, response: Response, db: Db):
    user = db.scalar(select(User).where(User.email == body.email.strip().lower()))
    if not user or not user.is_active or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, "Email or password is wrong")
    user.last_login = datetime.now(UTC)
    db.commit()
    response.set_cookie(
        COOKIE,
        make_token(user.id),
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_hours * 3600,
        path="/",
    )
    return me_payload(db, user)


@router.post("/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: CurrentUser, db: Db):
    return me_payload(db, user)


@router.post("/password")
def change_password(body: PasswordChange, user: CurrentUser, db: Db):
    if not verify_password(body.current, user.password_hash):
        raise HTTPException(400, "Current password is wrong")
    if len(body.new) < 10:
        raise HTTPException(400, "Use at least 10 characters")
    user.password_hash = hash_password(body.new)
    db.commit()
    return {"ok": True}
