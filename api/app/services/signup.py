"""Self-serve agent signup: apply, prove the email, upload the ARN card, wait for the owner.

    POST /signup                     the form: the firm, its partner login and its ARN are made, the
                                     firm switched off (status pending_review); the Terms and DPA are
                                     recorded through app.services.consent; a verify link is emailed
    POST /signup/verify              the link's token: the email is proved; returns an upload token
    POST /signup/arn-card            the ARN card (PDF or image) with that token: waits for review
    owner: approve                   the firm is switched on with a trial (BILLING_TRIAL_DAYS from now)
    owner: reject                    the reason is emailed; the firm stays off, its ARN is freed

Nobody has a session before approval (the firm is switched off, so sign-in refuses it); the
applicant's browser carries the upload token instead, and can get a new one with the email and
password (`resume`).

An ARN is on the platform once: no other firm may hold it and no other open application may claim
it. ARNs are compared by `arn_key` (the digits without leading zeros), the way the registrar and
brokerage matchers compare them, so ARN-000001, ARN-1 and "1" are the same ARN. An application whose email was never verified holds its ARN and email for SIGNUP_UNVERIFIED_DAYS
(7); after that a new signup with either removes it.

A firm still applying or refused is switched on only by approve(). `blocks_reactivation` says why
not (for the Agents page), and a flush that switches such a firm on anyway is refused with a 409
(`_guard_reactivation`), so Reactivate on the Agents page cannot open an unchecked or refused firm.

Settings (env, all optional; see SignupSettings):
    SIGNUP_ENABLED                 false closes the form (the owner still adds agents by hand)
    SIGNUP_PER_IP_HOUR / _DAY      signups from one address (5 an hour, 20 a day)
    SIGNUP_RESEND_PER_IP_HOUR      verify-link resends from one address (10)
    SIGNUP_RESUME_PER_IP_HOUR      wrong email/password on resume from one address (10)
    SIGNUP_UNVERIFIED_DAYS         how long an unverified application keeps its ARN and email (7)
    SIGNUP_UPLOAD_TOKEN_HOURS      how long the upload token works (48)
    SIGNUP_MAX_CARD_MB             the largest ARN card (5)
    SIGNUP_TURNSTILE_MODE          off | mock | live (Cloudflare Turnstile on the form)
    SIGNUP_TURNSTILE_SITE_KEY      the widget's site key (live)
    SIGNUP_TURNSTILE_SECRET        the secret for siteverify (live)
    SIGNUP_AMFI_SEARCH_URL         the AMFI page the owner checks an ARN on
    SIGNUP_NOTIFY_EMAIL            another address told of each new application (besides the owners)
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import delete, event, func, inspect, or_, select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from .. import audit
from ..integrations import filestore
from ..integrations.mail import mail_settings
from ..model_parts.auth_tokens import EmailToken
from ..model_parts.billing import Subscription
from ..model_parts.files import StoredFile
from ..model_parts.signup import ONBOARDING_ITEMS, OnboardingSkip, SignupApplication, SignupAttempt
from ..models import Arn, Firm, User
from ..security import hash_password, password_problem
from . import auth_tokens, sessions
from .billing.gstin import STATES
from .billing.gstin import problem as gstin_problem
from .email_templates import esc, wrap_html

log = logging.getLogger("app.signup")


class SignupSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="SIGNUP_")

    enabled: bool = True
    per_ip_hour: int = 5
    per_ip_day: int = 20
    resend_per_ip_hour: int = 10
    resume_per_ip_hour: int = 10
    unverified_days: int = 7
    upload_token_hours: int = 48
    max_card_mb: int = 5
    # off: no widget; mock: the widget is simulated (any token but "fail" passes, nothing leaves the
    # machine); live: Cloudflare's siteverify is called with SIGNUP_TURNSTILE_SECRET
    turnstile_mode: str = "off"
    turnstile_site_key: str = ""
    turnstile_secret: str = ""
    amfi_search_url: str = "https://www.amfiindia.com/locate-your-nearest-mutual-fund-distributor-details"
    notify_email: str = ""


signup_settings = SignupSettings()

ARN = re.compile(r"^ARN-\d{1,7}$")
EUIN = re.compile(r"^E\d{6}$")
MOBILE = re.compile(r"^[6-9]\d{9}$")
EMAIL = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+$")
SLUG_RESERVED = {"admin", "api", "login", "my", "p", "dashboard", "settings", "www", "app", "signup", "onboarding"}
OPEN = ("email_sent", "verified", "pending_review")
CARD_TYPES = (filestore.PDF, filestore.PNG, filestore.JPEG)

WRONG = "Email or password is wrong"
TAKEN_ARN = "This ARN is already registered on the platform. If it is yours, write to us and we will sort it out."
TAKEN_EMAIL = "An account with this email already exists. Sign in, or reset your password from the sign-in page."
REJECTED_EMAIL = "This email has an application that was not approved. Write to us to apply again."
TOO_MANY = "Too many attempts from your network. Try again in an hour."
EMAIL_MAX = 160  # firms.contact_email is String(160), the narrowest column the address goes into


class SignupError(HTTPException):
    def __init__(self, status: int, message: str, headers: dict | None = None):
        super().__init__(status, message, headers=headers)


def now() -> datetime:
    return datetime.now(UTC)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# ---------------------------------------------------------------- clean inputs

def clean_arn(value: str) -> str:
    """"arn 12345", "ARN12345" and "12345" all become "ARN-12345"; anything else is refused. Leading
    zeros are kept as written (compare with `arn_key`)."""
    raw = re.sub(r"\s+", "", (value or "").upper())
    if raw.isdigit():
        raw = f"ARN-{raw}"
    raw = re.sub(r"^ARN-?", "ARN-", raw)
    if not ARN.match(raw) or not raw[4:].strip("0"):
        raise SignupError(400, "An ARN looks like ARN-12345: the letters ARN, a hyphen and up to 7 digits")
    return raw


def arn_key(code: str | None) -> str:
    """The ARN as the platform compares it: digits only, leading zeros dropped ("ARN-000123" -> "123").
    The same as brokerage_recon.arn_key and the registrar feeds' matcher."""
    text_ = re.sub(r"[^A-Z0-9]", "", (code or "").upper()).removeprefix("ARN")
    return text_.lstrip("0") or text_


def arn_key_sql(column):
    """arn_key() in SQL, for comparing the codes other firms hold."""
    bare = func.regexp_replace(func.regexp_replace(func.upper(column), "[^A-Z0-9]", "", "g"), "^ARN", "")
    return func.coalesce(func.nullif(func.ltrim(bare, "0"), ""), bare)


def clean_euin(value: str | None) -> str | None:
    raw = re.sub(r"\s+", "", (value or "").upper())
    if not raw:
        return None
    if not EUIN.match(raw):
        raise SignupError(400, "An EUIN looks like E123456: the letter E and 6 digits")
    return raw


def clean_mobile(value: str) -> str:
    digits = re.sub(r"[\s\-()]", "", value or "")
    digits = re.sub(r"^(\+91|0091|91(?=\d{10}$)|0(?=\d{10}$))", "", digits)
    if not MOBILE.match(digits):
        raise SignupError(400, "Enter a 10-digit Indian mobile number")
    return digits


def clean_email(value: str) -> str:
    email = (value or "").strip().lower()
    if len(email) > EMAIL_MAX or not EMAIL.match(email):
        raise SignupError(400, "Enter a valid email address")
    return email


def make_slug(db: Session, name: str) -> str:
    """A free link name (/p/<slug>) from the firm's name; the partner can change it in Branding."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32].strip("-")
    if len(base) < 3 or base in SLUG_RESERVED:
        base = f"firm-{base}".strip("-") if base else "firm"
    for i in range(50):
        slug = base if i == 0 else f"{base}-{secrets.token_hex(2)}"
        if not db.scalar(select(Firm.id).where(func.lower(Firm.slug) == slug)):
            return slug
    return f"firm-{secrets.token_hex(6)}"


# ---------------------------------------------------------------- throttle and bot check

def ip_hash(ip: str | None) -> str:
    return _sha(f"signup|{ip or 'unknown'}")


def _count(db: Session, ip: str | None, kind: str, since: datetime) -> int:
    return db.scalar(select(func.count()).select_from(SignupAttempt).where(
        SignupAttempt.ip_hash == ip_hash(ip), SignupAttempt.kind == kind, SignupAttempt.at >= since)) or 0


def throttled(db: Session, ip: str | None, kind: str) -> bool:
    s = signup_settings
    at = now()
    if kind == "signup":
        return (_count(db, ip, kind, at - timedelta(hours=1)) >= s.per_ip_hour
                or _count(db, ip, kind, at - timedelta(days=1)) >= s.per_ip_day)
    limit = {"resend": s.resend_per_ip_hour, "resume": s.resume_per_ip_hour}[kind]
    return _count(db, ip, kind, at - timedelta(hours=1)) >= limit


def count_attempt(db: Session, ip: str | None, kind: str) -> None:
    """Count one attempt (committed on its own, so a refused signup still counts)."""
    db.add(SignupAttempt(ip_hash=ip_hash(ip), kind=kind, at=now()))
    db.execute(delete(SignupAttempt).where(SignupAttempt.at < now() - timedelta(days=1)))
    db.commit()


def check_throttle(db: Session, ip: str | None, kind: str) -> None:
    if throttled(db, ip, kind):
        raise SignupError(429, TOO_MANY, headers={"Retry-After": "3600"})


def turnstile_ok(token: str | None, ip: str | None) -> bool:
    """Whether the Turnstile answer passes. off: always. mock (simulated): any token but "fail".
    live: Cloudflare's siteverify (the only network call here; never made in mock or off)."""
    mode = signup_settings.turnstile_mode
    if mode == "off":
        return True
    if not token:
        return False
    if mode == "mock":
        return token != "fail"
    # LIVE: Cloudflare Turnstile siteverify. Runs only with SIGNUP_TURNSTILE_MODE=live and a secret.
    if not signup_settings.turnstile_secret:
        log.error("SIGNUP_TURNSTILE_MODE=live without SIGNUP_TURNSTILE_SECRET: refusing signups")
        return False
    import httpx

    try:
        r = httpx.post("https://challenges.cloudflare.com/turnstile/v0/siteverify", timeout=10,
                       data={"secret": signup_settings.turnstile_secret, "response": token, "remoteip": ip or ""})
        return bool(r.json().get("success"))
    except Exception:
        log.exception("Turnstile check failed")
        return False


def public_config() -> dict:
    s = signup_settings
    from .consent import consent_settings

    return {
        "enabled": s.enabled,
        "turnstile": {"mode": s.turnstile_mode, "site_key": s.turnstile_site_key if s.turnstile_mode == "live" else None,
                      "simulated": s.turnstile_mode == "mock"},
        "states": [{"code": c, "name": n} for c, n in sorted(STATES.items(), key=lambda kv: kv[1])],
        "terms_version": consent_settings.terms_version, "dpa_version": consent_settings.dpa_version,
        "max_card_mb": s.max_card_mb,
    }


def production_problems() -> list[str]:
    """For app/settings_guard.feature_problems: what must be set before ENV=prod."""
    s = signup_settings
    out = []
    if s.enabled and s.turnstile_mode == "mock":
        out.append("SIGNUP_TURNSTILE_MODE=mock simulates the bot check; use live (or off) in production")
    if s.enabled and s.turnstile_mode == "live" and not (s.turnstile_secret and s.turnstile_site_key):
        out.append("SIGNUP_TURNSTILE_MODE=live needs SIGNUP_TURNSTILE_SITE_KEY and SIGNUP_TURNSTILE_SECRET")
    if s.turnstile_mode not in ("off", "mock", "live"):
        out.append("SIGNUP_TURNSTILE_MODE must be off, mock or live")
    return out


# ---------------------------------------------------------------- email

def _platform() -> str:
    return mail_settings().platform_name


def _para(html: str) -> str:
    return f'<p style="margin:0 0 14px;">{html}</p>'


def _button(url: str, label: str) -> str:
    return (
        f'<p style="margin:22px 0;"><a href="{esc(url)}" style="display:inline-block;background:#0f766e;color:#ffffff;'
        f'text-decoration:none;font-weight:600;padding:12px 22px;border-radius:8px;">{esc(label)}</a></p>'
        f'<p style="margin:0 0 14px;font-size:13px;color:#6b7280;">If the button does not work, copy this link into your browser:<br>'
        f'<a href="{esc(url)}" style="color:#6b7280;word-break:break-all;">{esc(url)}</a></p>'
    )


def _render(subject: str, paras: list[str], button: tuple[str, str] | None, text_lines: list[str]) -> tuple[str, str, str]:
    content = "\n".join(paras[:1]) + ("\n" + _button(*button) if button else "") + "\n" + "\n".join(paras[1:])
    html, txt = wrap_html(None, subject, content, "\n\n".join(text_lines), category="transactional",
                          preheader=subject, platform_name=_platform())
    return subject, html, txt


def _send(db: Session, to: str, message: tuple[str, str, str]) -> int | None:
    """Queue a platform email (no firm: it comes from the platform, not the applicant's firm)."""
    from .mailer import MailInputError, send_email

    subject, html, txt = message
    try:
        return send_email(db, None, to, subject, html, txt, "transactional").id
    except MailInputError as e:
        log.warning("Signup email not queued: %s", e)
        return None


def verify_link(raw: str) -> str:
    return f"{auth_tokens.public_url()}/signup/verify?token={raw}"


def send_verify(db: Session, user: User, firm: Firm) -> EmailToken:
    """Email the applicant a link to /signup/verify (ACCOUNT_VERIFY_HOURS). Older links stop working."""
    row, raw = auth_tokens.issue(db, user, "verify")
    url = verify_link(raw)
    hours = auth_tokens.account_settings.verify_hours
    p = _platform()
    subject = f"Confirm your email to continue your {p} application"
    message = _render(subject, [
        _para(f"Hello {esc(user.name)},") + _para(f"Thank you for applying to {esc(p)} for {esc(firm.name)}. "
                                                  "Confirm your email address to continue."),
        _para(f"This link works once and lasts {hours} hours. Next you will upload your ARN card, and we will check it "
              "before your office opens."),
        _para("If you did not apply, you can ignore this email."),
    ], (url, "Confirm my email"), [
        f"Hello {user.name},", f"Thank you for applying to {p} for {firm.name}. Confirm your email address to continue:",
        url, (f"This link works once and lasts {hours} hours. Next you will upload your ARN card, and we will check it "
              "before your office opens."), "If you did not apply, you can ignore this email.",
    ])
    row.outbox_id = _send(db, row.email, message)
    db.flush()
    return row


def _approved_mail(user: User, firm: Firm, trial_ends: datetime | None) -> tuple[str, str, str]:
    p = _platform()
    url = f"{auth_tokens.public_url()}/login"
    ends = trial_ends.astimezone(UTC).strftime("%-d %B %Y") if trial_ends else None
    trial = f"Your free trial runs until {ends}." if ends else "Your free trial has started."
    subject = f"Your {p} office is open"
    return _render(subject, [
        _para(f"Hello {esc(user.name)},") + _para(f"We checked your ARN and approved {esc(firm.name)}. {esc(trial)}"),
        _para("Sign in with your email and the password you chose. A short checklist will help you set up "
              "your branding, registrar passwords and first upload."),
    ], (url, "Sign in"), [
        f"Hello {user.name},", f"We checked your ARN and approved {firm.name}. {trial}", f"Sign in: {url}",
        ("Sign in with your email and the password you chose. A short checklist will help you set up your branding, "
         "registrar passwords and first upload."),
    ])


def _rejected_mail(user: User, firm: Firm, reason: str) -> tuple[str, str, str]:
    p = _platform()
    subject = f"Your {p} application was not approved"
    return _render(subject, [
        _para(f"Hello {esc(user.name)},") + _para(f"We could not approve the application for {esc(firm.name)}."),
        _para(f"The reason: {esc(reason)}"),
        _para("If something can be put right, reply to this email or write to us and we will look again."),
    ], None, [
        f"Hello {user.name},", f"We could not approve the application for {firm.name}.", f"The reason: {reason}",
        "If something can be put right, reply to this email or write to us and we will look again.",
    ])


def _new_application_mail(app: SignupApplication, firm: Firm, user: User) -> tuple[str, str, str]:
    p = _platform()
    url = f"{auth_tokens.public_url()}/admin/approvals"
    subject = f"New agent application: {firm.name} ({app.arn_code})"
    return _render(subject, [
        _para(f"{esc(user.name)} applied for {esc(firm.name)} with {esc(app.arn_code)} and uploaded the ARN card."),
        _para(f"Check the ARN on AMFI and approve or reject it in {esc(p)}."),
    ], (url, "Review the application"), [
        f"{user.name} applied for {firm.name} with {app.arn_code} and uploaded the ARN card.",
        f"Review it: {url}",
    ])


# ---------------------------------------------------------------- applying

@dataclass
class SignupForm:
    firm_name: str
    name: str
    email: str
    mobile: str
    state_code: str
    gstin: str | None
    arn: str
    arn_valid_till: date
    euin: str | None
    password: str
    accept_terms: bool


def _lock(db: Session, key: str) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"signup:{key}"})


def _remove_application(db: Session, app: SignupApplication) -> None:
    """Delete an unverified application and everything made for it (the firm cascades: login, ARN,
    consent rows). It never got as far as an ARN card, so no stored bytes are left behind."""
    db.execute(delete(Firm).where(Firm.id == app.firm_id))
    db.flush()


def stale_unverified(db: Session, *, email: str | None = None, arn: str | None = None) -> list[SignupApplication]:
    """Applications never verified within SIGNUP_UNVERIFIED_DAYS (for `arn`, any way of writing it)."""
    cutoff = now() - timedelta(days=signup_settings.unverified_days)
    q = select(SignupApplication).where(SignupApplication.status == "email_sent", SignupApplication.created_at < cutoff)
    if email is not None or arn is not None:
        conds = []
        if arn is not None:
            conds.append(SignupApplication.arn_key == arn_key(arn))
        if email is not None:
            conds.append(SignupApplication.user_id.in_(select(User.id).where(User.email == email)))
        q = q.where(or_(*conds))
    return list(db.scalars(q.limit(50)))


def arn_taken(db: Session, code: str, *, except_firm: int | None = None) -> bool:
    """Whether another firm holds this ARN, or another open application claims it, however either
    was written ("ARN-1" is taken while a firm holds "ARN-000001")."""
    key = arn_key(code)
    q = select(Arn.id).where(arn_key_sql(Arn.code) == key)
    if except_firm is not None:
        q = q.where(Arn.firm_id != except_firm)
    if db.scalar(q.limit(1)):
        return True
    q2 = select(SignupApplication.id).where(SignupApplication.arn_key == key, SignupApplication.status != "rejected")
    if except_firm is not None:
        q2 = q2.where(SignupApplication.firm_id != except_firm)
    return bool(db.scalar(q2.limit(1)))


@dataclass
class CleanForm:
    firm_name: str
    name: str
    email: str
    mobile: str
    state: str
    gstin: str | None
    arn: str
    euin: str | None
    arn_valid_till: date
    password: str


def check_form(form: SignupForm) -> CleanForm:
    """The form's own checks (400 with the first problem). Touches nothing, so the router runs it
    before the bot check: a mistyped form does not use up a one-time Turnstile answer."""
    if not form.accept_terms:
        raise SignupError(400, "Accept the Terms of Service and the Data Processing Agreement to apply")
    firm_name = (form.firm_name or "").strip()
    name = (form.name or "").strip()
    if len(firm_name) < 2 or len(name) < 2:
        raise SignupError(400, "Enter your firm's name and your own name")
    email = clean_email(form.email)
    mobile = clean_mobile(form.mobile)
    state = (form.state_code or "").strip()
    if state not in STATES:
        raise SignupError(400, "Choose your state")
    gstin = (form.gstin or "").strip().upper() or None
    if gstin and (why := gstin_problem(gstin, state)):
        raise SignupError(400, why)
    arn = clean_arn(form.arn)
    euin = clean_euin(form.euin)
    if form.arn_valid_till <= date.today():
        raise SignupError(400, "Your ARN has expired. Renew it with AMFI, then apply with the new validity date.")
    if form.arn_valid_till > date.today() + timedelta(days=366 * 4):
        raise SignupError(400, "An ARN is valid for 3 years. Check the validity date on your ARN card.")
    if why := password_problem(form.password or ""):
        raise SignupError(400, why)
    return CleanForm(firm_name=firm_name, name=name, email=email, mobile=mobile, state=state, gstin=gstin,
                     arn=arn, euin=euin, arn_valid_till=form.arn_valid_till, password=form.password)


def apply(db: Session, request: Any, form: SignupForm | CleanForm, *, ip: str | None, user_agent: str | None) -> SignupApplication:
    """Check the form and make the firm (switched off), its partner login, its ARN, the Terms and DPA
    acceptance and the application; email the verify link. Commits."""
    f = form if isinstance(form, CleanForm) else check_form(form)
    firm_name, name, email, mobile, state, gstin, arn, euin = (
        f.firm_name, f.name, f.email, f.mobile, f.state, f.gstin, f.arn, f.euin)
    key = arn_key(arn)
    # counted once the form is well formed: what follows tells whether an ARN or email is taken
    count_attempt(db, ip, "signup")

    _lock(db, f"arn:{key}")
    _lock(db, email)
    for old in stale_unverified(db, email=email, arn=arn):
        _remove_application(db, old)
    if arn_taken(db, arn):
        raise SignupError(409, TAKEN_ARN)
    existing = db.scalar(select(User).where(User.email == email))
    if existing is not None:
        rejected = db.scalar(select(SignupApplication.id).where(SignupApplication.user_id == existing.id,
                                                               SignupApplication.status == "rejected"))
        raise SignupError(409, REJECTED_EMAIL if rejected else TAKEN_EMAIL)

    firm = Firm(name=firm_name[:160], slug=make_slug(db, firm_name), is_active=False, status="pending_review",
                contact_email=email, phone=mobile)
    db.add(firm)
    try:
        db.flush()
        user = User(firm_id=firm.id, email=email, name=name[:160], role="partner", password_hash=hash_password(f.password))
        db.add(user)
        db.add(Arn(firm_id=firm.id, code=arn, holder_name=firm.name, euin=euin, valid_till=f.arn_valid_till, is_primary=True))
        db.flush()
        app = SignupApplication(firm_id=firm.id, user_id=user.id, status="email_sent", mobile=mobile, state_code=state,
                                gstin=gstin, arn_code=arn, arn_key=key, arn_valid_till=f.arn_valid_till, euin=euin,
                                ip=(ip or None) and ip[:64], user_agent=(user_agent or None) and user_agent[:300])
        db.add(app)
        db.flush()
    except IntegrityError:
        db.rollback()
        raise SignupError(409, TAKEN_ARN if arn_taken(db, arn) else TAKEN_EMAIL) from None
    except DataError:  # a value longer than its column: the checks above should stop it first
        db.rollback()
        log.exception("Signup values did not fit")
        raise SignupError(400, "Something in the form is too long. Check it and try again.") from None
    # no trial clock while the firm waits: approve() starts the trial from the day it opens
    _end_trial(db, firm.id)

    from . import consent

    consent.accept_terms(db, request, firm, user, channel="web", send=False)
    audit.record(db, request, "signup.apply", "firm", firm.id, None,
                 {"firm": firm.name, "arn": arn, "email": email, "state": state}, user=user, firm_id=firm.id)
    send_verify(db, user, firm)
    db.commit()
    return app


def resend(db: Session, email: str) -> bool:
    """A new verify link for an application still waiting for it. Quiet about unknown addresses."""
    try:
        email = clean_email(email)
    except SignupError:
        return False
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        return False
    app = db.scalar(select(SignupApplication).where(SignupApplication.user_id == user.id))
    if app is None or app.status != "email_sent" or auth_tokens.too_soon(db, user.id, "verify"):
        return False
    send_verify(db, user, db.get(Firm, app.firm_id))
    db.commit()
    return True


# ---------------------------------------------------------------- verify, upload token, resume

def _issue_upload_token(app: SignupApplication) -> str:
    raw = secrets.token_urlsafe(32)
    app.upload_token_hash = _sha(raw)
    app.upload_token_expires_at = now() + timedelta(hours=signup_settings.upload_token_hours)
    return raw


GONE = "This link is not valid. Use the most recent email we sent, or continue with your email and password."


def verify(db: Session, raw: str) -> tuple[SignupApplication, str]:
    """Use a verify link: the email is proved and the application waits for the ARN card. Returns the
    application and a new upload token. Commits."""
    raw = (raw or "").strip()
    if not raw or len(raw) > 200:
        raise SignupError(400, GONE)
    row = db.scalar(select(EmailToken).where(EmailToken.token_hash == auth_tokens.hash_token(raw)).with_for_update())
    if row is None or row.purpose != "verify" or row.revoked_at is not None:
        raise SignupError(400, GONE)
    app = db.scalar(select(SignupApplication).where(SignupApplication.user_id == row.user_id).with_for_update())
    user = db.get(User, row.user_id)
    if app is None or user is None or row.email != (user.email or "").lower():
        raise SignupError(400, GONE)
    if row.used_at is not None:
        raise SignupError(400, "This link has already been used. Continue with your email and password.")
    if row.expires_at <= now():
        raise SignupError(400, "This link has expired. Ask for a new one below.")
    if app.status != "email_sent":
        raise SignupError(400, "This application has moved on. Continue with your email and password.")
    auth_tokens.confirm_email(db, row, user)
    app.status, app.verified_at = "verified", now()
    token = _issue_upload_token(app)
    audit.record(db, None, "signup.verify", "firm", app.firm_id, None, {"email": user.email}, user=user, firm_id=app.firm_id)
    db.commit()
    return app, token


def by_upload_token(db: Session, raw: str | None, *, lock: bool = False) -> SignupApplication:
    raw = (raw or "").strip()
    if not raw or len(raw) > 200:
        raise SignupError(403, "Continue with your email and password to upload your ARN card.")
    q = select(SignupApplication).where(SignupApplication.upload_token_hash == _sha(raw))
    if lock:
        q = q.with_for_update()
    app = db.scalar(q)
    if app is None or app.upload_token_expires_at is None or app.upload_token_expires_at <= now():
        raise SignupError(403, "This page has timed out. Continue with your email and password.")
    return app


def resume(db: Session, email: str, password: str) -> tuple[SignupApplication, str | None]:
    """The applicant's own email and password: where the application stands, with a new upload token
    while the card can still be uploaded, or a new verify link when the email is not proved yet.
    Raises 400 for a wrong email or password (the caller counts it). Commits."""
    from ..security import verify_dummy, verify_password

    try:
        email = clean_email(email)
    except SignupError:
        raise SignupError(400, WRONG) from None
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        verify_dummy()
        raise SignupError(400, WRONG)
    if not verify_password(password or "", user.password_hash):
        raise SignupError(400, WRONG)
    app = db.scalar(select(SignupApplication).where(SignupApplication.user_id == user.id).with_for_update())
    if app is None:
        raise SignupError(400, "This login has no application. Sign in on the sign-in page.")
    token = None
    if app.status in ("verified", "pending_review"):
        token = _issue_upload_token(app)
    elif app.status == "email_sent" and not auth_tokens.too_soon(db, user.id, "verify"):
        send_verify(db, user, db.get(Firm, app.firm_id))
    db.commit()
    return app, token


# ---------------------------------------------------------------- the ARN card

def save_card(db: Session, request: Any, app: SignupApplication, data: bytes, filename: str | None) -> SignupApplication:
    """Keep the ARN card and put the application in the owner's queue (a new upload replaces the
    old card while it waits). Tells the owners. Commits."""
    if app.status not in ("verified", "pending_review"):
        raise SignupError(409, "This application is no longer waiting for an ARN card.")
    cap = signup_settings.max_card_mb * filestore.MB
    if not data:
        raise SignupError(400, "The file is empty")
    if len(data) > cap:
        raise SignupError(413, f"The ARN card can be at most {signup_settings.max_card_mb} MB")
    kind = filestore.sniff(data)
    if kind not in CARD_TYPES:
        raise SignupError(415, f"Upload the ARN card as a PDF, JPEG or PNG; this file looks like {filestore.LABELS.get(kind, 'something else')}.")
    try:
        saved = filestore.save_file(db, firm_id=app.firm_id, kind="document", data=data,
                                    original_name=filename or f"{app.arn_code} card", source="upload",
                                    created_by=app.user_id, retention_until=None, on_duplicate="reuse")
    except filestore.FileRejected as e:
        raise SignupError(e.status, str(e)) from None
    old = app.arn_card_file_id
    first = app.status == "verified"
    app.arn_card_file_id = saved.file.id
    app.status = "pending_review"
    app.submitted_at = now()
    if old and old != saved.file.id and (prev := db.get(StoredFile, old)) is not None:
        filestore.soft_delete(db, prev)
    user = db.get(User, app.user_id)
    firm = db.get(Firm, app.firm_id)
    audit.record(db, request, "signup.arn_card", "firm", firm.id, None,
                 {"file_id": saved.file.id, "name": saved.file.original_name}, user=user, firm_id=firm.id)
    if first:
        message = _new_application_mail(app, firm, user)
        to = {u.email for u in db.scalars(select(User).where(User.role == "owner", User.is_active.is_(True)))}
        if signup_settings.notify_email.strip():
            to.add(signup_settings.notify_email.strip().lower())
        for address in sorted(to):
            _send(db, address, message)
    db.commit()
    return app


# ---------------------------------------------------------------- what the pages show

def stage(app: SignupApplication) -> dict:
    return {
        "status": app.status,
        "reject_reason": app.reject_reason if app.status == "rejected" else None,
        "submitted_at": app.submitted_at.isoformat() if app.submitted_at else None,
        "has_card": app.arn_card_file_id is not None,
    }


def applicant_view(db: Session, app: SignupApplication) -> dict:
    firm = db.get(Firm, app.firm_id)
    user = db.get(User, app.user_id)
    card = db.get(StoredFile, app.arn_card_file_id) if app.arn_card_file_id else None
    return {**stage(app), "firm_name": firm.name if firm else None, "name": user.name if user else None,
            "email": user.email if user else None, "arn": app.arn_code,
            "card_name": card.original_name if card else None, "max_card_mb": signup_settings.max_card_mb}


def owner_row(db: Session, app: SignupApplication, *, detail: bool = False) -> dict:
    firm = db.get(Firm, app.firm_id)
    user = db.get(User, app.user_id)
    card = db.get(StoredFile, app.arn_card_file_id) if app.arn_card_file_id else None
    decider = db.get(User, app.decided_by) if app.decided_by else None
    others = 0
    if detail:  # other firms holding the ARN (should be none); shown so the owner sees a clash
        others = db.scalar(select(func.count()).select_from(Arn).where(
            arn_key_sql(Arn.code) == app.arn_key, Arn.firm_id != app.firm_id)) or 0
    out = {
        "id": app.id, "status": app.status, "firm_id": app.firm_id, "firm_name": firm.name if firm else None,
        "slug": firm.slug if firm else None, "name": user.name if user else None, "email": user.email if user else None,
        "email_verified": bool(user and user.email_verified_at), "mobile": app.mobile, "state_code": app.state_code,
        "state": STATES.get(app.state_code), "gstin": app.gstin, "arn": app.arn_code,
        "arn_valid_till": app.arn_valid_till.isoformat(), "euin": app.euin,
        "card": card and {"id": card.id, "name": card.original_name, "content_type": card.content_type, "size": card.size},
        "created_at": app.created_at.isoformat() if app.created_at else None,
        "verified_at": app.verified_at.isoformat() if app.verified_at else None,
        "submitted_at": app.submitted_at.isoformat() if app.submitted_at else None,
        "decided_at": app.decided_at.isoformat() if app.decided_at else None,
        "decided_by": decider.name if decider else None, "reject_reason": app.reject_reason,
        "amfi_search_url": signup_settings.amfi_search_url,
    }
    if detail:
        out["arn_elsewhere"] = others
        out["ip"] = app.ip
        out["user_agent"] = app.user_agent
    return out


def owner_list(db: Session, status: str | None) -> dict:
    q = select(SignupApplication)
    if status == "unfinished":
        q = q.where(SignupApplication.status.in_(("email_sent", "verified")))
    elif status:
        q = q.where(SignupApplication.status == status)
    rows = list(db.scalars(q.order_by(SignupApplication.submitted_at.desc().nulls_last(), SignupApplication.id.desc()).limit(500)))
    counts = dict(db.execute(select(SignupApplication.status, func.count()).group_by(SignupApplication.status)).all())
    return {"applications": [owner_row(db, a) for a in rows],
            "counts": {s: counts.get(s, 0) for s in ("email_sent", "verified", "pending_review", "approved", "rejected")}}


def get_application(db: Session, app_id: int, *, lock: bool = False) -> SignupApplication:
    q = select(SignupApplication).where(SignupApplication.id == app_id)
    if lock:
        q = q.with_for_update()
    app = db.scalar(q)
    if app is None:
        raise SignupError(404, "Application not found")
    return app


# ---------------------------------------------------------------- the owner's decision

def _end_trial(db: Session, firm_id: int) -> None:
    """Drop the trial BILLING_AUTO_TRIAL gave the firm as it was made (never a subscription with a
    Razorpay mandate): a firm still applying or refused has no trial running."""
    db.execute(delete(Subscription).where(Subscription.firm_id == firm_id, Subscription.status == "trial",
                                          Subscription.razorpay_subscription_id.is_(None),
                                          Subscription.checkout_subscription_id.is_(None)))


def start_trial(db: Session, firm_id: int) -> Subscription | None:
    """A trial from today (BILLING_TRIAL_DAYS), whether or not the firm got one when it was made."""
    from .billing.limits import trial_plan_id, trial_values

    plan_id = trial_plan_id(db)
    if plan_id is None:
        log.warning("No plan to start firm %s's trial on", firm_id)
        return None
    values = trial_values(plan_id)
    sub = db.scalar(select(Subscription).where(Subscription.firm_id == firm_id))
    if sub is None:
        sub = Subscription(firm_id=firm_id, **values)
        db.add(sub)
    elif sub.status == "trial":
        for k, v in values.items():
            setattr(sub, k, v)
    db.flush()
    return sub


def approve(db: Session, request: Any, app: SignupApplication, owner: User) -> SignupApplication:
    if app.status != "pending_review":
        raise SignupError(409, "Only an application with its ARN card uploaded can be approved.")
    _lock(db, f"arn:{arn_key(app.arn_code)}")
    if arn_taken(db, app.arn_code, except_firm=app.firm_id):
        raise SignupError(409, "Another firm on the platform holds this ARN now. Reject this application or sort that out first.")
    firm = db.get(Firm, app.firm_id)
    user = db.get(User, app.user_id)
    app.status, app.decided_at, app.decided_by = "approved", now(), owner.id  # before any flush: see _guard_reactivation
    firm.is_active, firm.status = True, "active"
    user.is_active = True
    sub = start_trial(db, firm.id)
    app.upload_token_hash = app.upload_token_expires_at = None
    audit.record(db, request, "signup.approve", "firm", firm.id, {"status": "pending_review"},
                 {"status": "active", "trial_ends_at": sub.trial_ends_at if sub else None}, user=owner, firm_id=firm.id)
    _send(db, user.email, _approved_mail(user, firm, sub.trial_ends_at if sub else None))
    db.commit()
    return app


def reject(db: Session, request: Any, app: SignupApplication, owner: User, reason: str) -> SignupApplication:
    reason = (reason or "").strip()
    if len(reason) < 5:
        raise SignupError(400, "Write the reason the applicant will read (at least a few words).")
    if app.status not in OPEN:
        raise SignupError(409, "This application has already been decided.")
    firm = db.get(Firm, app.firm_id)
    user = db.get(User, app.user_id)
    firm.is_active, firm.status = False, "suspended"
    # the ARN is freed for its real holder; the application keeps the code on record
    db.execute(delete(Arn).where(Arn.firm_id == firm.id))
    _end_trial(db, firm.id)  # a refused firm is not a trial in the platform's numbers
    sessions.end_all(db, user, "rejected")
    auth_tokens.revoke_open(db, user.id, ("verify", "reset", "invite", "change_email"))
    app.status, app.decided_at, app.decided_by, app.reject_reason = "rejected", now(), owner.id, reason[:2000]
    app.upload_token_hash = app.upload_token_expires_at = None
    audit.record(db, request, "signup.reject", "firm", firm.id, {"status": "pending_review"},
                 {"status": "rejected", "reason": reason[:2000]}, user=owner, firm_id=firm.id)
    _send(db, user.email, _rejected_mail(user, firm, reason))
    db.commit()
    return app


def sign_in_refusal(db: Session, firm: Firm | None) -> str | None:
    """For the sign-in route (shared change): a plainer refusal for a firm still applying or refused."""
    if firm is None or firm.is_active:
        return None
    app = db.scalar(select(SignupApplication).where(SignupApplication.firm_id == firm.id))
    if app is None:
        return None
    if app.status in ("email_sent", "verified"):
        return "Your application is not finished yet. Continue it at /signup/verify."
    if app.status == "pending_review":
        return "Your application is waiting for our check of your ARN. We will email you when your office is open."
    if app.status == "rejected":
        return "Your application was not approved. Write to us if something can be put right."
    return None


APPROVE_FIRST = "This firm signed itself up and has not been approved. Approve it from Approvals."


def blocks_reactivation(db: Session, firm_id: int) -> str | None:
    """Why the Agents page may not switch this firm on (None when it may): it signed itself up and
    its application is not approved (still applying, waiting for review, or refused)."""
    status = db.scalar(select(SignupApplication.status).where(SignupApplication.firm_id == firm_id))
    return APPROVE_FIRST if status is not None and status != "approved" else None


def signup_states(db: Session, firm_ids: list[int] | None = None) -> dict[int, str]:
    """For the Agents list and metrics: firms whose signup is not approved, as
    {firm_id: "applying" | "pending_review" | "rejected"}. Firms not listed are ordinary firms."""
    q = select(SignupApplication.firm_id, SignupApplication.status).where(SignupApplication.status != "approved")
    if firm_ids is not None:
        q = q.where(SignupApplication.firm_id.in_(firm_ids))
    shown = {"email_sent": "applying", "verified": "applying", "pending_review": "pending_review", "rejected": "rejected"}
    return {fid: shown[status] for fid, status in db.execute(q).all()}


@event.listens_for(Session, "before_flush")
def _guard_reactivation(session: Session, flush_context, instances) -> None:
    """Refuse (409) a flush that switches on a firm whose signup is not approved, whoever does it
    (the Agents page's Reactivate or PATCH is_active). approve() marks the application approved first."""
    for obj in session.dirty:
        if not isinstance(obj, Firm) or not obj.is_active:
            continue
        hist = inspect(obj).attrs.is_active.history
        if not hist.has_changes() or True not in hist.added:
            continue
        with session.no_autoflush:
            app = session.scalar(select(SignupApplication).where(SignupApplication.firm_id == obj.id))
        if app is not None and app.status != "approved":
            raise SignupError(409, APPROVE_FIRST)


# ---------------------------------------------------------------- onboarding checklist

ONBOARDING = {
    "branding": ("Add your logo", "Your logo and colours on your sign-in page, statements and emails.", "/settings/branding"),
    "arns": ("Check your ARNs and EUINs", "Every ARN you use, each with its validity date and EUIN, so imports and renewal alerts work.", "/settings/arns"),
    "rta_passwords": ("Save your registrar passwords", "The CAMS and KFintech passwords that open the files they send you.", "/rta/passwords"),
    "inbound_mailbox": ("Forward registrar mail", "Forward CAMS and KFintech mail to your office address; ticked when the first one arrives.", "/rta/inbox"),
    "first_upload": ("Upload your first registrar file", "A CAMS or KFintech file brings in your clients, folios and transactions.", "/rta"),
    "invite_staff": ("Invite your team", "A login for each person who works with you.", "/settings/team"),
    "investor_invites": ("Invite your investors", "Investors see everything they own at your own sign-in link.", "/settings/investor-logins"),
}
assert tuple(ONBOARDING) == ONBOARDING_ITEMS


def _done(db: Session, firm: Firm) -> dict[str, bool]:
    from ..model_parts.inbound_mail import InboundMessage
    from ..model_parts.rta_credentials import RtaCredential

    def any_(q) -> bool:
        return db.scalar(q.limit(1)) is not None

    arns = list(db.scalars(select(Arn).where(Arn.firm_id == firm.id)))
    return {
        "branding": bool(firm.logo),
        "arns": bool(arns) and all(a.valid_till and a.euin for a in arns),
        "rta_passwords": any_(select(RtaCredential.id).where(RtaCredential.firm_id == firm.id)),
        "inbound_mailbox": any_(select(InboundMessage.id).where(InboundMessage.firm_id == firm.id)),
        "first_upload": any_(select(StoredFile.id).where(StoredFile.firm_id == firm.id, StoredFile.kind == "rta_raw")),
        "invite_staff": any_(select(User.id).where(User.firm_id == firm.id, User.role == "staff")),
        "investor_invites": any_(select(User.id).where(User.firm_id == firm.id, User.role == "client")),
    }


def checklist(db: Session, user: User) -> dict:
    firm = db.get(Firm, user.firm_id)
    done = _done(db, firm)
    skipped = {r.item for r in db.scalars(select(OnboardingSkip).where(OnboardingSkip.firm_id == firm.id))}
    items = [{"key": k, "label": label, "description": desc, "href": href, "done": done[k], "skipped": k in skipped and not done[k]}
             for k, (label, desc, href) in ONBOARDING.items()]
    sub = db.scalar(select(Subscription).where(Subscription.firm_id == firm.id))
    return {
        "firm": firm.name, "items": items,
        "complete": sum(1 for i in items if i["done"] or i["skipped"]), "total": len(items),
        "trial_ends_at": sub.trial_ends_at.isoformat() if sub and sub.status == "trial" and sub.trial_ends_at else None,
        "can_skip": user.role == "partner",
    }


def skip(db: Session, user: User, item: str, skipped: bool) -> None:
    if item not in ONBOARDING:
        raise SignupError(404, "No such step")
    if user.role != "partner":
        raise SignupError(403, "Only a partner can change the checklist")
    row = db.get(OnboardingSkip, (user.firm_id, item))
    if skipped and row is None:
        db.add(OnboardingSkip(firm_id=user.firm_id, item=item, by_user_id=user.id))
    elif not skipped and row is not None:
        db.delete(row)
    db.commit()
