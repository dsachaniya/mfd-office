"""The alert engine: runs every provider for a firm, keeps one row per thing found, wakes snoozed
alerts, closes the ones whose condition went away, and sends the morning email.

    from app.services.alerts import engine
    summary = engine.run_firm(db, firm_id)          # flushes; the caller commits
    engine.mail_investors(db, firm_id)              # investor mail (bounce, maturity, premiums, deposits)
    engine.send_digests(db, firm_id)                # each partner's and staff member's morning email

A provider is any module in app/services/alerts/providers with `RULES` (a list of `Rule`) and
`check(ctx)` yielding `Found` items (firm alerts), or `PLATFORM_RULES` and `check_platform(ctx)`
(the platform owner's). New modules are picked up on their own.

Rules of the run:
- One row per (firm, dedupe_key). Finding it again updates the text, severity and due date and
  never makes a second row, whatever the row's state.
- A snoozed alert opens again once its date has come (the list endpoints also show it as open from
  that day, before the run).
- For a rule with `auto_resolve`, an open or snoozed alert that was not found again is closed
  (resolution "auto"). If its condition comes back the same row opens again. A done alert of such a
  rule opens again only when its condition went away and came back.
- A rule the firm switched off closes its open and snoozed alerts (resolution "off"). Switched
  on again, an alert found again opens again.
- A provider that fails is logged and skipped; its alerts are left as they were.
"""

from __future__ import annotations

import html as _html
import importlib
import logging
import pkgutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from types import ModuleType
from typing import Any
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from ...config import settings
from ...model_parts.alerts import ALERT_SEVERITIES, Alert, AlertPref, AlertRule
from ...models import Client, Firm, User
from .. import access

log = logging.getLogger("app.alerts")

IST = ZoneInfo("Asia/Kolkata")
SEVERITY_RANK = {s: i for i, s in enumerate(ALERT_SEVERITIES)}  # info 0, warning 1, critical 2
OFFICE_ROLES = access.OFFICE_ROLES


class AlertSettings(BaseSettings):
    """ALERTS_* settings. Every one has a safe default for local work."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="ALERTS_", extra="ignore")

    digest_max_rows: int = 60  # rows listed in a morning email; the rest are counted
    investor_mail_max_age_days: int = 3  # an alert older than this is never mailed to the investor
    platform_nav_business_days: int = 2  # the platform's latest NAV may be this many weekdays behind
    platform_mail_fail_rate: float = 0.10  # share of the last day's mail that failed or bounced
    platform_mail_min_count: int = 10  # fewer emails than this are too few to judge
    web_url: str = ""  # where the office opens links from email; MAIL_PUBLIC_URL or WEB_ORIGIN when empty


@lru_cache(maxsize=1)
def alert_settings() -> AlertSettings:
    return AlertSettings()


def today_ist() -> date:
    return datetime.now(UTC).astimezone(IST).date()


def now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- rules and findings

@dataclass(frozen=True)
class Param:
    label: str
    default: Any
    kind: str = "int"  # int | bool
    min: int = 0
    max: int = 3650
    unit: str = "days"


@dataclass(frozen=True)
class Rule:
    kind: str
    label: str
    description: str
    group: str
    params: dict[str, Param] = field(default_factory=dict)
    enabled: bool = True
    auto_resolve: bool = False
    investor: bool = False  # the investor sees these on /my/alerts
    platform: bool = False

    def defaults(self) -> dict[str, Any]:
        return {name: p.default for name, p in self.params.items()}


@dataclass
class Found:
    kind: str
    key: str  # unique within the kind; the row's dedupe_key is "<kind>:<key>"
    title: str
    severity: str = "warning"
    detail: str | None = None
    client_id: int | None = None
    arn_id: int | None = None
    due_on: date | None = None
    payload: dict = field(default_factory=dict)

    @property
    def dedupe_key(self) -> str:
        return f"{self.kind}:{self.key}"[:200]


@dataclass
class RunContext:
    db: Session
    firm_id: int | None
    today: date
    rules: dict[str, Rule]
    settings: dict[str, dict]  # kind → {"enabled": bool, "params": {...}}

    def on(self, kind: str) -> bool:
        return bool(self.settings.get(kind, {}).get("enabled"))

    def param(self, kind: str, name: str) -> Any:
        return self.settings[kind]["params"][name]


# ---------------------------------------------------------------- providers

@lru_cache(maxsize=1)
def providers() -> tuple[ModuleType, ...]:
    """Every module in app/services/alerts/providers, imported once."""
    from . import providers as package

    found = []
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name):
        found.append(importlib.import_module(f"{package.__name__}.{info.name}"))
    return tuple(found)


@lru_cache(maxsize=1)
def all_rules() -> dict[str, Rule]:
    rules: dict[str, Rule] = {}
    for module in providers():
        for rule in [*getattr(module, "RULES", []), *getattr(module, "PLATFORM_RULES", [])]:
            if rule.kind in rules:
                raise ValueError(f"Alert kind {rule.kind!r} is defined twice")
            rules[rule.kind] = rule
    return rules


def firm_rules() -> dict[str, Rule]:
    return {k: r for k, r in all_rules().items() if not r.platform}


def platform_rules() -> dict[str, Rule]:
    return {k: r for k, r in all_rules().items() if r.platform}


def clean_params(rule: Rule, values: dict | None) -> dict[str, Any]:
    """The rule's params with `values` laid over the defaults; unknown names and bad values dropped."""
    out = rule.defaults()
    for name, value in (values or {}).items():
        p = rule.params.get(name)
        if p is None:
            continue
        if p.kind == "bool":
            if isinstance(value, bool):
                out[name] = value
        elif isinstance(value, int) and not isinstance(value, bool) and p.min <= value <= p.max:
            out[name] = value
    return out


def rule_settings(db: Session, firm_id: int) -> dict[str, dict]:
    """kind → {"enabled", "params"} for the firm: the defaults with its own changes."""
    saved = {r.kind: r for r in db.scalars(select(AlertRule).where(AlertRule.firm_id == firm_id))}
    out = {}
    for kind, rule in firm_rules().items():
        row = saved.get(kind)
        out[kind] = {
            "enabled": rule.enabled if row is None else bool(row.enabled),
            "params": clean_params(rule, row.params if row else None),
        }
    return out


def platform_settings() -> dict[str, dict]:
    s = alert_settings()
    values = {
        "platform_nav_stale": {"business_days": s.platform_nav_business_days},
        "platform_mail_failures": {"rate_pct": round(s.platform_mail_fail_rate * 100), "min_count": s.platform_mail_min_count},
    }
    return {kind: {"enabled": rule.enabled, "params": clean_params(rule, values.get(kind))}
            for kind, rule in platform_rules().items()}


# ---------------------------------------------------------------- the run

def _lock(db: Session, firm_id: int | None) -> None:
    """One run per firm at a time (two runs would race to add the same rows)."""
    db.execute(select(func.pg_advisory_xact_lock(7_420_000_000 + (firm_id or 0))))


def wake_snoozed(db: Session, firm_id: int | None, today: date) -> int:
    q = select(Alert).where(Alert.state == "snoozed", Alert.snoozed_until <= today)
    q = q.where(Alert.firm_id.is_(None) if firm_id is None else Alert.firm_id == firm_id)
    rows = db.scalars(q).all()
    for a in rows:
        a.state, a.snoozed_until = "open", None
    return len(rows)


def _collect(ctx: RunContext, platform: bool) -> tuple[list[Found], set[str], list[dict]]:
    """What every provider found, the kinds that ran cleanly and the failures."""
    found: list[Found] = []
    ran: set[str] = set()
    failures: list[dict] = []
    for module in providers():
        rules = getattr(module, "PLATFORM_RULES" if platform else "RULES", None)
        fn: Callable[[RunContext], Iterable[Found]] | None = getattr(module, "check_platform" if platform else "check", None)
        if not rules or fn is None:
            continue
        kinds = {r.kind for r in rules}
        if not any(ctx.on(k) for k in kinds):
            continue
        try:
            with ctx.db.begin_nested():
                items = [f for f in fn(ctx) if f.kind in kinds and ctx.on(f.kind)]
        except Exception as exc:  # one broken provider must not hold up the rest
            log.exception("alerts: provider %s failed", module.__name__)
            failures.append({"provider": module.__name__.rsplit(".", 1)[-1], "error": str(exc)[:300]})
            continue
        found.extend(items)
        ran |= {k for k in kinds if ctx.on(k)}
    return found, ran, failures


def close_switched_off(db: Session, firm_id: int | None, kinds: Iterable[str]) -> int:
    """Close the open and snoozed alerts of rules that are switched off (resolution "off"), so
    they leave the lists, the bell and the morning email. Flushes."""
    kinds = list(kinds)
    if not kinds:
        return 0
    at = now()
    scope = Alert.firm_id.is_(None) if firm_id is None else Alert.firm_id == firm_id
    rows = db.scalars(select(Alert).where(scope, Alert.kind.in_(kinds), Alert.state != "done")).all()
    for a in rows:
        a.state, a.snoozed_until, a.done_at, a.done_by, a.resolution = "done", None, at, None, "off"
    db.flush()
    return len(rows)


def switched_off(ctx: RunContext) -> list[str]:
    return [k for k in ctx.rules if not ctx.on(k)]


def apply(db: Session, firm_id: int | None, found: list[Found], ran: set[str], rules: dict[str, Rule],
          today: date, off: Iterable[str] = ()) -> dict[str, Any]:
    """Write what was found: add, update, reopen, close. Flushes."""
    at = now()
    summary = {"found": 0, "opened": 0, "reopened": 0, "updated": 0, "resolved": 0, "new_ids": []}
    by_key: dict[str, Found] = {}
    for f in found:
        if f.severity not in SEVERITY_RANK:
            f.severity = "warning"
        by_key.setdefault(f.dedupe_key, f)  # the first wins when a provider repeats itself
    summary["found"] = len(by_key)
    scope = Alert.firm_id.is_(None) if firm_id is None else Alert.firm_id == firm_id
    keys = list(by_key)
    existing: dict[str, Alert] = {}
    for start in range(0, len(keys), 1000):
        for a in db.scalars(select(Alert).where(scope, Alert.dedupe_key.in_(keys[start:start + 1000]))):
            existing[a.dedupe_key] = a
    added: list[Alert] = []
    for key, f in by_key.items():
        a = existing.get(key)
        if a is None:
            a = Alert(firm_id=firm_id, kind=f.kind, dedupe_key=key, state="open", first_seen_at=at)
            db.add(a)
            added.append(a)
            _fill(a, f, at)
            continue
        rule = rules.get(f.kind)
        came_back = a.cleared_at is not None or a.resolution == "auto"
        if a.state == "done" and (a.resolution == "off" or (rule is not None and rule.auto_resolve and came_back)):
            a.state, a.done_at, a.done_by, a.resolution = "open", None, None, None
            a.first_seen_at = at
            summary["reopened"] += 1
        elif a.state == "snoozed" and a.snoozed_until is not None and a.snoozed_until <= today:
            a.state, a.snoozed_until = "open", None
            summary["reopened"] += 1
        else:
            summary["updated"] += 1
        a.cleared_at = None
        _fill(a, f, at)
    # conditions that went away: close what is still open; note it on what the office closed
    auto = [k for k in ran if rules.get(k) is not None and rules[k].auto_resolve]
    if auto:
        q = select(Alert).where(scope, Alert.kind.in_(auto), Alert.cleared_at.is_(None),
                                or_(Alert.state != "done", Alert.resolution == "user"))
        for a in db.scalars(q):
            if a.dedupe_key in by_key:
                continue
            if a.state == "done":
                a.cleared_at = at
            else:
                a.state, a.snoozed_until, a.done_at, a.done_by, a.resolution = "done", None, at, None, "auto"
                summary["resolved"] += 1
    summary["woken"] = wake_snoozed(db, firm_id, today)
    summary["switched_off"] = close_switched_off(db, firm_id, off)
    db.flush()
    summary["opened"] = len(added)
    summary["new_ids"] = [a.id for a in added]
    return summary


def _fill(a: Alert, f: Found, at: datetime) -> None:
    a.kind, a.severity, a.title = f.kind, f.severity, f.title[:300]
    a.detail, a.due_on, a.payload = f.detail, f.due_on, f.payload or None
    a.client_id, a.arn_id, a.last_seen_at = f.client_id, f.arn_id, at


def run_firm(db: Session, firm_id: int, today: date | None = None) -> dict[str, Any]:
    """Run every switched-on rule for the firm. Flushes; the caller commits."""
    today = today or today_ist()
    _lock(db, firm_id)
    rules = firm_rules()
    ctx = RunContext(db=db, firm_id=firm_id, today=today, rules=rules, settings=rule_settings(db, firm_id))
    found, ran, failures = _collect(ctx, platform=False)
    summary = apply(db, firm_id, found, ran, rules, today, off=switched_off(ctx))
    by_kind: dict[str, int] = {}
    for f in found:
        by_kind[f.kind] = by_kind.get(f.kind, 0) + 1
    return {**summary, "by_kind": by_kind, "failures": failures, "date": today.isoformat()}


def run_platform(db: Session, today: date | None = None) -> dict[str, Any]:
    """The platform owner's watchdog alerts (firm_id NULL). Flushes; the caller commits."""
    today = today or today_ist()
    _lock(db, None)
    rules = platform_rules()
    ctx = RunContext(db=db, firm_id=None, today=today, rules=rules, settings=platform_settings())
    found, ran, failures = _collect(ctx, platform=True)
    summary = apply(db, None, found, ran, rules, today, off=switched_off(ctx))
    return {**summary, "failures": failures, "date": today.isoformat()}


# ---------------------------------------------------------------- reading

def is_open(today: date):
    """Open, or snoozed until a day that has come."""
    return or_(Alert.state == "open", (Alert.state == "snoozed") & (Alert.snoozed_until <= today))


def effective_state(a: Alert, today: date) -> str:
    if a.state == "snoozed" and a.snoozed_until is not None and a.snoozed_until <= today:
        return "open"
    return a.state


def ordering():
    """Worst first, then the nearest date, then the newest."""
    rank = case(SEVERITY_RANK, value=Alert.severity, else_=0)
    return (rank.desc(), Alert.due_on.asc().nulls_last(), Alert.id.desc())


# ---------------------------------------------------------------- email

def web_url() -> str:
    s = alert_settings()
    if s.web_url:
        return s.web_url.rstrip("/")
    from ...integrations.mail import mail_settings

    return (mail_settings().public_url or settings.web_origin).rstrip("/")


def esc(value: Any) -> str:
    return _html.escape("" if value is None else str(value), quote=True)


SEVERITY_WORD = {"critical": "Urgent", "warning": "Needs action", "info": "For your information"}
SEVERITY_COLOUR = {"critical": "#b91c1c", "warning": "#b45309", "info": "#475569"}


def digest_rows(db: Session, firm_id: int, today: date, user: User, choice: str) -> list[tuple[Alert, str | None]]:
    q = (select(Alert, Client.name).outerjoin(Client, Client.id == Alert.client_id)
         .where(Alert.firm_id == firm_id, is_open(today)))
    if choice == "mine":
        q = q.where(Alert.assignee_id == user.id)
    # an RM or sub-broker hears only of their own clients (and of alerts about no client), as on /alerts
    ids = access.visible_client_ids(db, user)
    if ids is not None:
        q = q.where(or_(Alert.client_id.is_(None), access.ids_in(Alert.client_id, ids)))
    return [(a, name) for a, name in db.execute(q.order_by(*ordering())).all()]


def render_digest(firm: Firm, user: User, rows: list[tuple[Alert, str | None]], today: date,
                  limit: int) -> tuple[str, str, str]:
    """(subject, html, text) of one person's morning email."""
    from ..email_templates import wrap_html

    total = len(rows)
    urgent = sum(1 for a, _ in rows if a.severity == "critical")
    subject = f"{total} alert{'s' if total != 1 else ''} to look at today" + (f", {urgent} urgent" if urgent else "")
    link = f"{web_url()}/alerts"
    shown = rows[:limit]
    lines = [f"Good morning {user.name.split(' ')[0] if user.name else ''},".replace(" ,", ","), "",
             f"These alerts are open on {today:%d %b %Y}:", ""]
    parts = [f'<p style="margin:0 0 14px;">Good morning {esc(user.name.split(" ")[0] if user.name else "")},</p>',
             f'<p style="margin:0 0 14px;">These alerts are open on {today:%d %b %Y}:</p>']
    for severity in reversed(ALERT_SEVERITIES):
        group = [(a, n) for a, n in shown if a.severity == severity]
        if not group:
            continue
        lines.append(f"{SEVERITY_WORD[severity]} ({len(group)})")
        parts.append(f'<h3 style="margin:18px 0 6px;font-size:14px;color:{SEVERITY_COLOUR[severity]};">'
                     f'{SEVERITY_WORD[severity]} ({len(group)})</h3>')
        parts.append('<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;font-size:13px;">')
        for a, client in group:
            due = f"{a.due_on:%d %b %Y}" if a.due_on else ""
            who = client or ""
            lines.append(f"- {a.title}" + (f" · {who}" if who else "") + (f" · due {due}" if due else ""))
            parts.append(
                '<tr><td style="padding:6px 0;border-bottom:1px solid #e5e7eb;">'
                f'<div style="font-weight:600;">{esc(a.title)}</div>'
                + (f'<div style="color:#6b7280;">{esc(a.detail)}</div>' if a.detail else "")
                + "</td>"
                f'<td style="padding:6px 0 6px 12px;border-bottom:1px solid #e5e7eb;white-space:nowrap;vertical-align:top;color:#374151;">{esc(who)}</td>'
                f'<td style="padding:6px 0 6px 12px;border-bottom:1px solid #e5e7eb;white-space:nowrap;vertical-align:top;color:#6b7280;">{esc(due)}</td>'
                "</tr>"
            )
        parts.append("</table>")
        lines.append("")
    if total > len(shown):
        more = total - len(shown)
        lines.append(f"And {more} more on the Alerts page.")
        parts.append(f'<p style="margin:14px 0 0;">And {more} more on the Alerts page.</p>')
    lines += ["", f"Open the Alerts page: {link}", "",
              "You get this email each morning there are open alerts. Change it under Settings, Alerts."]
    parts.append(f'<p style="margin:18px 0 0;"><a href="{esc(link)}" style="color:inherit;font-weight:600;">Open the Alerts page</a></p>')
    parts.append('<p style="margin:14px 0 0;color:#6b7280;font-size:12px;">You get this email each morning there are open '
                 "alerts. Change it under Settings, Alerts.</p>")
    text = "\n".join(lines)
    html, text = wrap_html(firm, subject, "\n".join(parts), text, category="transactional",
                           preheader=f"{total} open alert{'s' if total != 1 else ''}")
    return subject, html, text


def send_digests(db: Session, firm_id: int, today: date | None = None, only_user: int | None = None) -> dict[str, Any]:
    """Queue each partner's and staff member's morning email (by their choice: every open alert,
    only theirs, or none). Once a day each: a second run the same day sends nothing. No email when
    there is nothing open. Joins the caller's transaction."""
    from ..mailer import MailInputError, send_email, valid_address

    today = today or today_ist()
    firm = db.get(Firm, firm_id)
    if firm is None or not firm.is_active:
        return {"sent": 0, "skipped": "firm"}
    limit = alert_settings().digest_max_rows
    q = select(User).where(User.firm_id == firm_id, User.role.in_(OFFICE_ROLES), User.is_active.is_(True))
    if only_user is not None:
        q = q.where(User.id == only_user)
    prefs = {p.user_id: p for p in db.scalars(select(AlertPref).where(AlertPref.firm_id == firm_id))}
    sent, nothing, off, done_today, bad = 0, 0, 0, 0, 0
    for user in db.scalars(q.order_by(User.id)):
        pref = prefs.get(user.id)
        choice = pref.digest if pref else "all"
        if choice == "off":
            off += 1
            continue
        if pref is not None and pref.last_digest_on == today:
            done_today += 1
            continue
        rows = digest_rows(db, firm_id, today, user, choice)
        if not rows:
            nothing += 1
            continue
        if not valid_address(user.email):
            bad += 1
            continue
        subject, html, text = render_digest(firm, user, rows, today, limit)
        try:
            send_email(db, firm_id, user.email, subject, html, text, "transactional")
        except MailInputError:
            bad += 1
            continue
        if pref is None:
            pref = AlertPref(user_id=user.id, firm_id=firm_id, digest="all")
            db.add(pref)
            prefs[user.id] = pref
        pref.last_digest_on = today
        sent += 1
    db.flush()
    return {"sent": sent, "nothing_open": nothing, "switched_off": off, "already_sent": done_today, "no_address": bad}


INVESTOR_MAIL_KINDS = ("sip_bounce", "maturity", "premium_due", "holding_maturity")


def mails_investor(rule_setting: dict | None) -> bool:
    """Whether a rule's alerts go to the investor by email: the rule is on and, when it has a
    "mail_investor" switch (SIP bounces, fund maturities: off until the firm turns it on), that switch
    is on. Premium and deposit reminders have no switch and go whenever the rule is on: they are about
    the investor's own policies and deposits, and the investor sees them on /my/alerts anyway."""
    if not rule_setting or not rule_setting.get("enabled"):
        return False
    params = rule_setting.get("params") or {}
    return bool(params["mail_investor"]) if "mail_investor" in params else True


def investor_message(a: Alert, client: Client, firm: Firm) -> tuple[str, str]:
    first = (client.name or "").split(" ")[0] or "there"
    contact = " or ".join(x for x in (firm.phone, firm.contact_email) if x)
    ask = f"Reply to this email{f' or reach us at {contact}' if contact else ''} if you have any questions."
    if a.kind == "sip_bounce":
        subject = "Your SIP instalment did not go through"
        body = (f"Dear {first},\n\n{a.title}.\n\n{a.detail or ''}\n\n"
                "Please keep enough balance in the bank account linked to the SIP before the next instalment date. "
                f"{ask}\n\n{firm.name}")
    elif a.kind == "premium_due":
        overdue = "overdue" in (a.title or "").lower()
        subject = "Your insurance premium is overdue" if overdue else "Your insurance premium is due soon"
        body = (f"Dear {first},\n\n{a.title}.\n\n{a.detail or ''}\n\n"
                "If you have already paid it, you can ignore this reminder. "
                f"{ask}\n\n{firm.name}")
    elif a.kind == "holding_maturity":
        payout = (a.payload or {}).get("what") == "money_back"
        subject = "A money-back payout is coming up" if payout else "Your deposit or policy is maturing soon"
        body = (f"Dear {first},\n\n{a.title}.\n\n{a.detail or ''}\n\n"
                f"We will be in touch about where the money goes next. {ask}\n\n{firm.name}")
    else:
        subject = "Your fund is maturing soon"
        body = (f"Dear {first},\n\n{a.title}.\n\n{a.detail or ''}\n\n"
                f"We will be in touch about where the money goes next. {ask}\n\n{firm.name}")
    return subject, body.replace("\n\n\n\n", "\n\n")


def mail_investors(db: Session, firm_id: int, settings_: dict[str, dict] | None = None) -> dict[str, Any]:
    """Email investors about new alerts of INVESTOR_MAIL_KINDS: SIP bounces and fund maturities when the
    firm switched that on (it is off by default), premiums due and deposits or policies maturing whenever
    those rules are on. An investor who said no to "Messages about your account" (communications) is
    not mailed. Each alert is mailed once, and only while it is fresh. Joins the caller's transaction."""
    from .. import consent
    from ..email_templates import render_text_email
    from ..mailer import MailInputError, send_email, valid_address

    settings_ = settings_ or rule_settings(db, firm_id)
    kinds = [k for k in INVESTOR_MAIL_KINDS if mails_investor(settings_.get(k))]
    if not kinds:
        return {"mailed": 0}
    firm = db.get(Firm, firm_id)
    if firm is None:
        return {"mailed": 0}
    since = now() - timedelta(days=alert_settings().investor_mail_max_age_days)
    rows = db.execute(
        select(Alert, Client).join(Client, Client.id == Alert.client_id)
        .where(Alert.firm_id == firm_id, Alert.kind.in_(kinds), Alert.state == "open",
               Alert.investor_mailed_at.is_(None), Alert.first_seen_at >= since)
        .order_by(Alert.id)
    ).all()
    mailed = 0
    withdrawn: dict[int, bool] = {}
    for a, client in rows:
        if not valid_address(client.email):
            continue
        if client.id not in withdrawn:
            withdrawn[client.id] = consent.has_withdrawn(db, client.id, "communications")
        if withdrawn[client.id]:
            continue
        subject, body = investor_message(a, client, firm)
        html, text = render_text_email(firm, subject, body, category="transactional")
        try:
            send_email(db, firm_id, client.email, subject, html, text, "transactional")
        except MailInputError:
            continue
        a.investor_mailed_at = now()
        mailed += 1
    db.flush()
    return {"mailed": mailed}
