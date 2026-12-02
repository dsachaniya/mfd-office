"""RTA level 3: a firm's mailback credentials, schedules and requests, and matching files that arrive.

The flow
1. A partner saves the firm's credentials for a registrar (encrypted, write-only, consent recorded;
   the router asks for a recent two-step code) and adds a schedule: which reports, daily (weekdays)
   or weekly, at what time (IST), covering the last N business days.
2. The `mailback.tick` job (a built-in schedule every 5 minutes) enqueues one `mailback.request` job
   for each schedule that is due and moves the schedule to its next time. It also matches files that
   arrived to open requests and marks requests with no file after 36 hours overdue.
3. `mailback.request` calls `run_schedule`: for each report it adds a `mailback_requests` row, puts the
   zip password in the firm's RTA password list and asks the adapter. In mock mode the simulated
   registrar accepts and a `mailback.mock_deliver` job "mails" a synthetic file a minute later
   (`deliver_mock`), which goes through the RTA pipeline like any other file. In live mode the stub
   adapters raise LiveAdapterNotEnabled and the request is logged as not enabled.
4. A file that arrives by the inbound mailbox or an upload, and was read (processed or partial), is
   matched to an open request by report code (the feed the reader found, or the code in the file
   name) and period (dates in the file name, else the trade dates the import saved). Of the requests
   that fit, the best fit and then the newest takes it, so a request whose file never came does not
   take the next day's file; requests older than MAILBACK_MATCH_DAYS (7) take none. A file that
   could not be read is noted on its request, which stays open and can go overdue. Simulated files
   are never matched to another request.

Business days are Monday to Friday; exchange holidays are not taken out, so a window over a holiday
asks for one day more than it needs, which does no harm.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..integrations.filestore import FileRejected, save_file
from ..integrations.mailback import (
    LiveAdapterNotEnabled,
    MailbackError,
    MockMailback,
    Period,
    effective_mode,
    get_adapter,
    mailback_settings,
)
from ..jobs import enqueue
from ..jobs.scheduler import next_run
from ..model_parts.rta_credentials import MailbackRequest, MailbackSchedule, RtaCredential
from ..model_parts.rta_intake import RtaPassword, RtaUploadFile
from ..models import RtaUpload, Transaction
from .rta import pipeline

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
TICK_KIND = "mailback.tick"
REQUEST_KIND = "mailback.request"
DELIVER_KIND = "mailback.mock_deliver"
OPEN = ("requested", "overdue")
MAX_SCHEDULES = 20
RTA_NAME = {"CAMS": "CAMS", "KFINTECH": "KFintech"}

CONSENT_VERSION = "2026-11"
CONSENT_TEXT = (
    "I authorise this office to keep these registrar credentials encrypted and to use them only to ask the "
    "registrar to mail this firm's own reports to the registered email. I can delete them at any time. "
    "Automated requests are made only where the registrar allows them in writing."
)


# ---------------------------------------------------------------- reports

@dataclass(frozen=True)
class Report:
    code: str
    rta: str
    name: str
    aliases: tuple[str, ...]  # codes a file name may carry for this report
    feed_kinds: frozenset[str]  # what services/rta/detect.py calls its tables
    options: tuple[tuple[str, object], ...] = ()


REPORTS: dict[str, Report] = {r.code: r for r in (
    Report("WBR2", "CAMS", "Transactions (WBR2, Exclude TICOB)", ("WBR2", "WBR2C"), frozenset({"cams_wbr2", "cams_wbr2c"}),
           (("exclude_ticob", True),)),
    Report("WBR9", "CAMS", "Investor and folio master (WBR9)", ("WBR9",), frozenset({"cams_wbr9"})),
    Report("WBR49", "CAMS", "SIP, STP and SWP register (WBR49)", ("WBR49",), frozenset({"cams_wbr49"})),
    Report("WBR77", "CAMS", "Brokerage (WBR77)", ("WBR77",), frozenset({"cams_wbr77"})),
    Report("MFSD201", "KFINTECH", "Transactions (MFSD201 / MFSD307)", ("MFSD201", "MFSD307"),
           frozenset({"kfin_txn_format1", "kfin_txn_format2", "kfin_txn_detailed", "kfin_txn_english", "kfin_mfsd307"})),
    Report("MFSD211", "KFINTECH", "Investor master (MFSD211 / MFSD311)", ("MFSD211", "MFSD311"), frozenset({"kfin_master"})),
    Report("MFSD243", "KFINTECH", "SIP register (MFSD243 / MFSD313)", ("MFSD243", "MFSD313"), frozenset({"kfin_sip"})),
    Report("MFSD205", "KFINTECH", "Brokerage (MFSD205)", ("MFSD205",), frozenset({"kfin_brokerage"})),
)}


def reports_of(rta: str) -> list[Report]:
    return [r for r in REPORTS.values() if r.rta == rta]


# ---------------------------------------------------------------- credentials

SECRET_FIELDS = ("registered_email", "mailback_password", "dss_user_id", "dss_password", "zip_password")
NEEDED = {
    "CAMS": ("registered_email", "zip_password"),
    "KFINTECH": ("registered_email", "dss_user_id", "dss_password", "zip_password"),
}
FIELD_NAME = {"registered_email": "registered email", "mailback_password": "CAMS mailback password",
              "dss_user_id": "KFintech DSS user id", "dss_password": "KFintech DSS password",
              "zip_password": "zip password"}


class MailbackRefused(Exception):
    """A request the office made is not possible; the message is safe to show."""


def mask_email(value: str | None) -> str | None:
    """d•••@example.com: enough to recognise, not enough to use."""
    if not value or "@" not in value:
        return None
    name, _, domain = value.partition("@")
    return f"{name[:1]}•••@{domain}"


def credential_of(db: Session, firm_id: int, rta: str) -> RtaCredential | None:
    return db.scalars(select(RtaCredential).where(RtaCredential.firm_id == firm_id, RtaCredential.rta == rta)).first()


def missing_fields(row: RtaCredential | None, rta: str) -> list[str]:
    return [f for f in NEEDED[rta] if row is None or not getattr(row, f)]


def credential_view(row: RtaCredential | None, rta: str, names: dict[int, str] | None = None) -> dict:
    """What the office may see: which values are saved, never the values (the email masked)."""
    names = names or {}
    missing = missing_fields(row, rta)
    return {
        "rta": rta,
        "saved": row is not None,
        "registered_email": mask_email(row.registered_email) if row else None,
        "fields": {f: bool(row is not None and getattr(row, f)) for f in SECRET_FIELDS},
        "needed": list(NEEDED[rta]),
        "missing": missing,
        "ready": row is not None and not missing and row.consent_at is not None,
        "consent_at": row.consent_at.isoformat() if row and row.consent_at else None,
        "consent_by": names.get(row.consent_by) if row and row.consent_by else None,
        "consent_version": row.consent_version if row else None,
        "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
        "updated_by": names.get(row.updated_by) if row and row.updated_by else None,
    }


def audit_summary(row: RtaCredential | None) -> dict | None:
    """For the audit log: which fields are saved and the consent, never a value."""
    if row is None:
        return None
    return {"rta": row.rta, "saved_fields": sorted(f for f in SECRET_FIELDS if getattr(row, f)),
            "consent_at": row.consent_at.isoformat() if row.consent_at else None, "consent_version": row.consent_version}


def save_credentials(db: Session, firm_id: int, user_id: int, rta: str, values: dict[str, str | None],
                     consent: bool, now: datetime | None = None) -> RtaCredential:
    """Set the given fields (a field left out or None keeps what is saved; "" clears it) and record
    the consent. Flushes; the caller commits."""
    if rta not in NEEDED:
        raise MailbackRefused("Choose CAMS or KFintech")
    if not consent:
        raise MailbackRefused("Tick the consent box to save registrar credentials.")
    row = credential_of(db, firm_id, rta)
    if row is None:
        row = RtaCredential(firm_id=firm_id, rta=rta)
        db.add(row)
    for name in SECRET_FIELDS:
        if name not in values or values[name] is None:
            continue
        value = values[name].strip() if name in ("registered_email", "dss_user_id") else values[name]
        setattr(row, name, value or None)
    if row.registered_email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", row.registered_email):
        raise MailbackRefused("The registered email does not look like an email address.")
    when = now or datetime.now(UTC)
    row.consent_at, row.consent_by, row.consent_version = when, user_id, CONSENT_VERSION
    row.updated_by = user_id
    row.updated_at = when
    db.flush()
    return row


# ---------------------------------------------------------------- the firm's zip password list

def ensure_zip_password(db: Session, firm_id: int, rta: str, secret: str, user_id: int | None = None) -> RtaPassword:
    """The firm's saved RTA password with this secret, added (labelled for mailback) when missing,
    so the file the registrar sends opens on arrival. Flushes."""
    for p in db.scalars(select(RtaPassword).where(RtaPassword.firm_id == firm_id).order_by(RtaPassword.id.desc())):
        if p.secret == secret:
            return p
    p = RtaPassword(firm_id=firm_id, rta=rta, label=f"{RTA_NAME[rta]} mailback request", secret=secret,
                    hint=secret[-2:], created_by=user_id)
    db.add(p)
    db.flush()
    return p


# ---------------------------------------------------------------- periods and times

def ist_today(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(IST).date()


def last_business_day(d: date) -> date:
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def rolling_period(days: int, today: date) -> Period:
    """The last `days` business days up to and including `today` (or the weekday before it)."""
    end = last_business_day(today)
    start, counted = end, 1
    while counted < days:
        start -= timedelta(days=1)
        if start.weekday() < 5:
            counted += 1
    return Period(start, end)


def parse_time(value: str) -> tuple[int, int]:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (value or "").strip())
    if not m:
        raise MailbackRefused("Give the time as HH:MM, for example 21:00")
    return int(m.group(1)), int(m.group(2))


def schedule_cron(s: MailbackSchedule) -> str:
    hour, minute = parse_time(s.time_of_day)
    if s.frequency == "weekly":
        return f"{minute} {hour} * * {((s.weekday or 0) + 1) % 7}"  # cron: 0 = Sunday
    return f"{minute} {hour} * * 1-5"


def describe_schedule(s: MailbackSchedule) -> str:
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    when = f"Every {days[s.weekday or 0]}" if s.frequency == "weekly" else "Every weekday"
    window = f"the last {s.window_days} business day{'s' if s.window_days != 1 else ''}"
    return f"{when} at {s.time_of_day} IST, covering {window}"


def plan_next(s: MailbackSchedule, after: datetime | None = None) -> None:
    s.next_run_at = next_run(schedule_cron(s), after) if s.enabled else None


def check_schedule(rta: str, reports: list[str], frequency: str, weekday: int | None, time_of_day: str,
                   window_days: int) -> list[str]:
    if rta not in NEEDED:
        raise MailbackRefused("Choose CAMS or KFintech")
    codes = list(dict.fromkeys(r.upper() for r in reports))
    if not codes:
        raise MailbackRefused("Choose at least one report")
    wrong = [c for c in codes if c not in REPORTS or REPORTS[c].rta != rta]
    if wrong:
        raise MailbackRefused(f"{', '.join(wrong)} is not a {RTA_NAME[rta]} report")
    if frequency not in ("daily", "weekly"):
        raise MailbackRefused("Choose daily or weekly")
    if frequency == "weekly" and (weekday is None or not 0 <= weekday <= 6):
        raise MailbackRefused("Choose the day of the week")
    parse_time(time_of_day)
    if not 1 <= window_days <= 30:
        raise MailbackRefused("The window is 1 to 30 business days")
    return codes


def schedule_view(s: MailbackSchedule) -> dict:
    return {
        "id": s.id, "rta": s.rta, "reports": list(s.reports or []), "frequency": s.frequency, "weekday": s.weekday,
        "time_of_day": s.time_of_day, "window_days": s.window_days, "enabled": s.enabled,
        "description": describe_schedule(s),
        "next_run_at": s.next_run_at.isoformat() if s.next_run_at else None,
        "last_run_at": s.last_run_at.isoformat() if s.last_run_at else None,
    }


# ---------------------------------------------------------------- firing schedules

def slot_of(when: datetime) -> str:
    return when.astimezone(IST).strftime("%Y-%m-%dT%H:%M")


def fire_due(db: Session, now: datetime | None = None) -> list[int]:
    """Enqueue a `mailback.request` job for every enabled schedule that is due (of active firms), and
    move each to its next time. A missed run runs once; runs are never stacked. Commits. Returns job ids."""
    from ..models import Firm

    now = now or datetime.now(UTC)
    q = (select(MailbackSchedule).join(Firm, Firm.id == MailbackSchedule.firm_id)
         .where(MailbackSchedule.enabled.is_(True), MailbackSchedule.next_run_at.is_not(None),
                MailbackSchedule.next_run_at <= now, Firm.is_active.is_(True))
         .order_by(MailbackSchedule.next_run_at).with_for_update(of=MailbackSchedule, skip_locked=True))
    jobs = []
    for s in db.scalars(q).all():
        slot = slot_of(s.next_run_at)
        job = enqueue(db, REQUEST_KIND, {"schedule_id": s.id, "slot": slot}, firm_id=s.firm_id,
                      dedupe_key=f"mailback:{s.id}:{slot}")
        jobs.append(job.id)
        s.last_run_at = now
        plan_next(s, now)
    # switched on without a time yet
    for s in db.scalars(select(MailbackSchedule).where(MailbackSchedule.enabled.is_(True),
                                                       MailbackSchedule.next_run_at.is_(None))).all():
        plan_next(s, now)
    db.commit()
    return jobs


def run_schedule(db: Session, firm_id: int, schedule_id: int, slot: str, *, now: datetime | None = None,
                 user_id: int | None = None) -> list[MailbackRequest]:
    """Ask for every report of one schedule run. Safe to repeat: a report already asked for in this
    slot is not asked again. Commits."""
    s = db.get(MailbackSchedule, schedule_id)
    if s is None or s.firm_id != firm_id:
        raise MailbackRefused("Schedule not found")
    now = now or datetime.now(UTC)
    period = rolling_period(s.window_days, ist_today(now))
    out = []
    for code in s.reports or []:
        out.append(request_report(db, firm_id, s.rta, code, period, dedupe_key=f"s{s.id}:{slot}:{code}",
                                  schedule_id=s.id, now=now, user_id=user_id))
    return out


def request_report(db: Session, firm_id: int, rta: str, code: str, period: Period, *, dedupe_key: str,
                   schedule_id: int | None = None, now: datetime | None = None,
                   user_id: int | None = None) -> MailbackRequest:
    """One request: log it, add the zip password to the firm's list, ask the adapter. Commits.
    Never raises for a refusal: the request is logged as failed or not enabled, with the reason."""
    dedupe_key = f"f{firm_id}:{dedupe_key}"[:160]
    existing = db.scalars(select(MailbackRequest).where(MailbackRequest.dedupe_key == dedupe_key)).first()
    if existing is not None:
        return existing
    now = now or datetime.now(UTC)
    report = REPORTS[code]
    mode = effective_mode()
    req = MailbackRequest(firm_id=firm_id, schedule_id=schedule_id, rta=rta, report=code, period_from=period.start,
                          period_to=period.end, mode=mode, simulated=mode == "mock", status="requested",
                          dedupe_key=dedupe_key, requested_at=now, created_by=user_id,
                          details={"options": dict(report.options)})
    db.add(req)
    try:
        db.flush()
    except IntegrityError:  # another run of the same job got there first
        db.rollback()
        return db.scalars(select(MailbackRequest).where(MailbackRequest.dedupe_key == dedupe_key)).one()

    cred = credential_of(db, firm_id, rta)
    missing = missing_fields(cred, rta)
    if cred is None or cred.consent_at is None or missing:
        req.status = "failed"
        req.message = ("Save the " + RTA_NAME[rta] + " credentials first"
                       + (f" (missing: {', '.join(FIELD_NAME[m] for m in missing)})" if missing else "") + ".")
        db.commit()
        return req

    password = ensure_zip_password(db, firm_id, rta, cred.zip_password, user_id)
    req.password_id = password.id
    adapter = get_adapter(rta)
    try:
        result = adapter.request(code, period, cred.zip_password, cred.registered_email, options=dict(report.options))
    except LiveAdapterNotEnabled as e:
        req.status, req.message = "not_enabled", str(e)[:400]
        req.simulated = False
        db.commit()
        return req
    except MailbackError as e:
        req.status, req.message = "failed", str(e)[:400]
        db.commit()
        return req
    req.reference = result.reference[:80]
    req.simulated = bool(result.simulated)
    req.message = (result.message or None) and result.message[:400]
    req.expected_by = now + timedelta(hours=mailback_settings.expected_hours)
    if result.status != "accepted":
        req.status = "failed"
    elif req.simulated:
        enqueue(db, DELIVER_KIND, {"request_id": req.id}, firm_id=firm_id, dedupe_key=f"mailback-deliver:{req.id}",
                run_after=now + timedelta(seconds=mailback_settings.mock_delay_seconds))
    db.commit()
    log.info("mailback request %s: firm %s %s %s %s", req.id, firm_id, rta, code, req.status)
    return req


# ---------------------------------------------------------------- the simulated delivery

SIMULATED_TAG = "_SIMULATED_"  # in every synthetic file name (MockMailback.synthetic_file)


def deliver_mock(db: Session, firm_id: int, request_id: int) -> MailbackRequest:
    """The simulated registrar "mails" the file: a synthetic SIMULATED zip is kept as a mailback file
    and imported through the RTA pipeline. Commits.

    The upload is made and labelled SIMULATED (log line, result.mailback_request_id, the request's
    details) and committed before anything is imported, so no unlabelled simulated upload ever exists.
    Safe to retry: a retry reuses the request's stored file and upload and reads it again; it never
    makes a second file. The request is marked arrived only when the file was read; a file that could
    not be read (no ARN, say) is noted on the request, which stays open and can go overdue."""
    req = db.get(MailbackRequest, request_id)
    if req is None or req.firm_id != firm_id:
        raise MailbackRefused("Request not found")
    if not req.simulated or req.status not in OPEN or req.upload_id is not None:
        return req
    sim_id = (req.details or {}).get("simulated_upload_id")
    upload = db.get(RtaUpload, sim_id) if sim_id else None
    if upload is None or upload.firm_id != firm_id:
        stored = None
        if req.stored_file_id:
            try:
                stored = pipeline.stored_file_of(db, firm_id, req.stored_file_id)
            except pipeline.IntakeError:
                stored = None
        if stored is None:
            password = db.get(RtaPassword, req.password_id) if req.password_id else None
            if password is None or password.firm_id != firm_id:
                req.status, req.message = "failed", "The zip password of this request was deleted, so the file could not be opened."
                db.commit()
                return req
            name, data = MockMailback(req.rta).synthetic_file(db, firm_id, req.report, Period(req.period_from, req.period_to),
                                                              password.secret, req.reference or f"R{req.id}")
            try:
                saved = save_file(db, firm_id=firm_id, kind="rta_raw", data=data, original_name=name, source="mailback")
            except FileRejected as e:
                db.rollback()
                req = db.get(MailbackRequest, request_id)
                req.status, req.message = "failed", f"The simulated file was refused: {e}"[:400]
                db.commit()
                return req
            stored = saved.file
            req.stored_file_id = stored.id
        upload = pipeline.new_upload(db, firm_id, stored, "mailback")
        req.details = {**(req.details or {}), "simulated_upload_id": upload.id}
        label_simulated(db, upload.id, req)
        db.commit()
    upload_id = upload.id
    try:
        if upload.status not in pipeline.DONE:  # queued, or left processing or failed by an earlier try
            pipeline.run_upload(db, firm_id, upload_id)
    finally:
        # the import rewrites the upload's log and result: label it again, whatever happened
        label_simulated(db, upload_id, db.get(MailbackRequest, request_id))
        db.commit()
    req, upload = db.get(MailbackRequest, request_id), db.get(RtaUpload, upload_id)
    if upload.status in pipeline.DONE:
        _arrived(req, upload, datetime.now(UTC), "delivered by the simulated registrar")
    else:
        link = db.get(RtaUploadFile, upload_id)
        reason = (link.result or {}).get("error") if link else None
        req.message = (f"The simulated file came but could not be read (upload #{upload_id})"
                       + (f": {reason}" if reason else ".") + " The request stays open.")[:400]
    db.commit()
    return req


def label_simulated(db: Session, upload_id: int, req: MailbackRequest) -> None:
    """Mark an upload as the simulated registrar's: a SIMULATED first log line and the request in its
    result. Safe to repeat. Does not commit."""
    upload, link = db.get(RtaUpload, upload_id), db.get(RtaUploadFile, upload_id)
    current = list(upload.log or [])
    if not (current and str(current[0].get("message", "")).startswith("SIMULATED")):
        note = {"row": 0, "level": "info",
                "message": f"SIMULATED: synthetic file from the practice registrar (request {req.reference}); the transactions are invented."}
        upload.log = [note, *current]
    if link is not None:
        link.result = {**(link.result or {}), "simulated": True, "mailback_request_id": req.id}
    db.flush()


def _arrived(req: MailbackRequest, upload: RtaUpload, when: datetime, how: str) -> None:
    late = req.status == "overdue"
    req.status, req.arrived_at, req.upload_id = "arrived", when, upload.id
    req.details = {**(req.details or {}), "matched": how, "arrived_late": late}
    if req.message and "could not be read" in req.message:
        req.message = None


# ---------------------------------------------------------------- arrivals and overdue requests

DATE_IN_NAME = re.compile(r"(?<!\d)(\d{8})(?!\d)")


def _dates_in(name: str) -> list[date]:
    out = []
    for token in DATE_IN_NAME.findall(name or ""):
        for fmt in ("%Y%m%d", "%d%m%Y"):
            try:
                d = datetime.strptime(token, fmt).date()
            except ValueError:
                continue
            if 2000 <= d.year <= 2100:
                out.append(d)
                break
    return out


def _codes_in(name: str) -> set[str]:
    return {m.upper() for m in re.findall(r"(?i)(WBR\d+C?|MFSD\d+)", name or "")}


def upload_reports(upload: RtaUpload, link: RtaUploadFile | None) -> set[str]:
    """The report codes a file holds: from the feeds its tables were read as, else its name."""
    kinds = {t.get("kind") for t in ((link.result or {}).get("tables") or [])} if link else set()
    if link and link.feed_kind:
        kinds.add(link.feed_kind)
    found = {r.code for r in REPORTS.values() if r.feed_kinds & kinds}
    names = _codes_in(upload.filename)
    found |= {r.code for r in REPORTS.values() if names & set(r.aliases)}
    return found


@dataclass(frozen=True)
class FileDates:
    """What a file says about its period: the range its name declares, or the trade dates it brought in."""

    start: date
    end: date
    declared: bool  # True: dates in the file name; False: trade dates of the rows the import saved


def file_dates(db: Session, upload: RtaUpload) -> FileDates | None:
    named = _dates_in(upload.filename)
    if len(named) >= 2:
        return FileDates(min(named), max(named), True)
    low, high = db.execute(select(func.min(Transaction.date), func.max(Transaction.date))
                           .where(Transaction.firm_id == upload.firm_id, Transaction.upload_id == upload.id)).one()
    if low is not None:
        return FileDates(low, high, False)
    return None


def fit(dates: FileDates | None, req: MailbackRequest) -> int:
    """How well a file's dates fit a request: 2 exactly, 1 loosely (no dates, or trade dates that
    overlap the period), 0 not at all."""
    if dates is None:
        return 1
    if dates.declared:
        return 2 if dates.start <= req.period_from and dates.end >= req.period_to else 0
    if req.period_from <= dates.start and dates.end <= req.period_to:
        return 2
    return 1 if dates.start <= req.period_to and dates.end >= req.period_from else 0


def best_request(reqs: list[MailbackRequest], report_codes: set[str], upload: RtaUpload, dates: FileDates | None,
                 taken: set[tuple[int, str]]) -> MailbackRequest | None:
    """The request a file answers: same report, asked for before the file came, the best period fit,
    and of those the newest (an older request whose file never came must not take today's file)."""
    best, key = None, None
    for req in reqs:
        if req.upload_id is not None or req.report not in report_codes or (upload.id, req.report) in taken:
            continue
        if upload.uploaded_at < req.requested_at - timedelta(minutes=5):
            continue
        score = fit(dates, req)
        if not score:
            continue
        k = (score, req.requested_at, req.id)
        if key is None or k > key:
            best, key = req, k
    return best


def is_simulated_upload(upload: RtaUpload, link: RtaUploadFile | None, sim_stored: set[int], sim_uploads: set[int]) -> bool:
    return (SIMULATED_TAG.lower() in (upload.filename or "").lower()
            or upload.id in sim_uploads
            or bool(link and ((link.result or {}).get("simulated") or (link.result or {}).get("mailback_request_id")))
            or bool(link and link.stored_file_id in sim_stored))


def match_arrivals(db: Session, firm_id: int | None = None, now: datetime | None = None) -> int:
    """Link files that arrived (inbound mailbox, mailback or upload) to open requests of the same firm
    by report code and period. Each file answers one request per report: the best period fit, newest
    first. Only files that were read count (processed or partial); a file that could not be read is
    noted on the request, which stays open. Simulated files belong to their own request and are never
    matched here. Requests older than MAILBACK_MATCH_DAYS take no more files. Does not commit."""
    now = now or datetime.now(UTC)
    oldest = now - timedelta(days=mailback_settings.match_days)
    q = select(MailbackRequest).where(MailbackRequest.status.in_(OPEN), MailbackRequest.upload_id.is_(None),
                                      MailbackRequest.requested_at >= oldest)
    if firm_id is not None:
        q = q.where(MailbackRequest.firm_id == firm_id)
    open_requests = list(db.scalars(q.order_by(MailbackRequest.requested_at)))
    if not open_requests:
        return 0
    matched = 0
    by_firm: dict[int, list[MailbackRequest]] = {}
    for r in open_requests:
        by_firm.setdefault(r.firm_id, []).append(r)
    for fid, reqs in by_firm.items():
        taken = {(u, r) for u, r in db.execute(select(MailbackRequest.upload_id, MailbackRequest.report)
                                               .where(MailbackRequest.firm_id == fid, MailbackRequest.upload_id.is_not(None)))}
        simulated = list(db.execute(select(MailbackRequest.stored_file_id, MailbackRequest.details)
                                    .where(MailbackRequest.firm_id == fid, MailbackRequest.simulated.is_(True))))
        sim_stored = {s for s, _ in simulated if s}
        sim_uploads = {(d or {}).get("simulated_upload_id") for _, d in simulated} - {None}
        since = min(r.requested_at for r in reqs) - timedelta(minutes=5)
        uploads = list(db.scalars(select(RtaUpload).where(RtaUpload.firm_id == fid, RtaUpload.uploaded_at >= since,
                                                          RtaUpload.status.in_((*pipeline.DONE, "failed")))
                                  .order_by(RtaUpload.uploaded_at, RtaUpload.id)))
        for upload in uploads:
            link = db.get(RtaUploadFile, upload.id)
            if is_simulated_upload(upload, link, sim_stored, sim_uploads):
                continue
            codes = upload_reports(upload, link)
            if not codes:
                continue
            dates = file_dates(db, upload) if upload.status in pipeline.DONE else None
            read = upload.status in pipeline.DONE
            for code in sorted(codes):
                req = best_request(reqs, {code}, upload, dates, taken)
                if req is None:
                    continue
                if not read:
                    _unreadable(req, upload)
                    continue
                _arrived(req, upload, upload.uploaded_at, f"{upload.source} file {upload.filename}")
                taken.add((upload.id, req.report))
                matched += 1
    db.flush()
    return matched


def _unreadable(req: MailbackRequest, upload: RtaUpload) -> None:
    """A file for this request came but could not be read: say so, and keep the request open."""
    seen = list((req.details or {}).get("unreadable_uploads") or [])
    if upload.id in seen:
        return
    req.details = {**(req.details or {}), "unreadable_uploads": [*seen, upload.id][-10:]}
    req.message = (f"A file came ({upload.filename}, upload #{upload.id}) but could not be read, so it does not count. "
                   "Open the upload to see why, fix it and reprocess.")[:400]


def mark_overdue(db: Session, firm_id: int | None = None, now: datetime | None = None) -> int:
    """Requests with no file `MAILBACK_OVERDUE_HOURS` (36) after they were made. Does not commit."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=mailback_settings.overdue_hours)
    q = select(MailbackRequest).where(MailbackRequest.status == "requested", MailbackRequest.upload_id.is_(None),
                                      MailbackRequest.requested_at <= cutoff)
    if firm_id is not None:
        q = q.where(MailbackRequest.firm_id == firm_id)
    rows = list(db.scalars(q))
    for r in rows:
        r.status, r.overdue_at = "overdue", now
        unread = (r.details or {}).get("unreadable_uploads") or (
            [(r.details or {}).get("simulated_upload_id")] if (r.details or {}).get("simulated_upload_id") else [])
        if unread:
            r.message = (f"No readable file arrived within {mailback_settings.overdue_hours:g} hours: upload "
                         f"#{unread[-1]} came but could not be read. Open it to see why, fix it and reprocess.")
        else:
            r.message = (f"No file arrived within {mailback_settings.overdue_hours:g} hours. Check the registrar's mailback "
                         "status and your inbound mailbox, or upload the file by hand.")
    db.flush()
    return len(rows)


def check_requests(db: Session, firm_id: int | None = None, now: datetime | None = None) -> dict:
    """Match arrivals, then mark what is still missing overdue. Commits."""
    matched = match_arrivals(db, firm_id, now)
    overdue = mark_overdue(db, firm_id, now)
    db.commit()
    return {"matched": matched, "overdue": overdue}


def request_view(r: MailbackRequest) -> dict:
    report = REPORTS.get(r.report)
    return {
        "id": r.id, "rta": r.rta, "report": r.report, "report_name": report.name if report else r.report,
        "period_from": r.period_from.isoformat(), "period_to": r.period_to.isoformat(), "mode": r.mode,
        "simulated": r.simulated, "reference": r.reference, "status": r.status, "message": r.message,
        "schedule_id": r.schedule_id,
        "requested_at": r.requested_at.isoformat() if r.requested_at else None,
        "expected_by": r.expected_by.isoformat() if r.expected_by else None,
        "arrived_at": r.arrived_at.isoformat() if r.arrived_at else None,
        "overdue_at": r.overdue_at.isoformat() if r.overdue_at else None,
        "upload_id": r.upload_id,
        "arrived_late": bool((r.details or {}).get("arrived_late")),
    }


def counts(db: Session, firm_id: int) -> dict[str, int]:
    rows = db.execute(select(MailbackRequest.status, func.count()).where(MailbackRequest.firm_id == firm_id)
                      .group_by(MailbackRequest.status)).all()
    return {s: n for s, n in rows}
