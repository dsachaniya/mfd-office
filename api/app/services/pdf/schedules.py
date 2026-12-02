"""Report schedules: when they run, which period a run covers, who gets it, and sending it once per period.

A schedule runs on `day` (1 to 28) of its months: every month (monthly), January, April, July and October
(quarterly), January (yearly) or April (fy_end). A run covers the period that has just ended: the month
before, the calendar quarter before, the calendar year before, or the financial year that ended on 31 March.
Each statement in the set takes its dates from that period: valuation as on its last day, transactions
inside it, capital gains and the tax package for the financial year its last day falls in; goals, SIPs and
net worth are as on the day the run makes them.

`run_due(db, firm_id, today)` (the daily `statements.run` job) sends each due schedule's latest period and
moves the schedule to its next date. A worker that was down for months sends only the latest period, not
every missed one. A schedule that fails (a segment whose rules no longer work, a database error) is noted
in its last_result and tried again the next day; the firm's other schedules still run. "Send now" ignores
the run day and sends the latest period that has ended. `report_runs` holds one row per schedule, investor and period, so a period goes to an
investor once, however often the job or "Send now" runs; a failed or skipped investor is tried again.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...deps import Scope
from ...model_parts.client_tags import ClientSegment
from ...model_parts.report_schedules import ReportRun, ReportSchedule
from ...models import Client, Firm
from ..portfolio import financial_year
from . import statements

log = logging.getLogger("app.pdf")
IST = ZoneInfo("Asia/Kolkata")

FREQUENCIES = {
    "monthly": "Every month, for the month before",
    "quarterly": "Every quarter (January, April, July, October), for the quarter before",
    "yearly": "Every January, for the year before",
    "fy_end": "Every April, for the financial year that ended on 31 March",
}
RUN_MONTHS = {"monthly": tuple(range(1, 13)), "quarterly": (1, 4, 7, 10), "yearly": (1,), "fy_end": (4,)}
TARGETS = ("client", "family", "segment")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def today_ist() -> date:
    return datetime.now(UTC).astimezone(IST).date()


# ---------------------------------------------------------------- dates


@dataclass(frozen=True)
class Period:
    key: str  # "2026-11-01..2026-11-30"
    label: str  # "November 2026"
    start: date
    end: date

    @property
    def fy(self) -> str:
        return financial_year(self.end)


def _run_dates(frequency: str, run_day: int, around: date) -> list[date]:
    """Run dates from a year before `around` to a year after, in order."""
    months = RUN_MONTHS[frequency]
    return [date(y, m, run_day) for y in (around.year - 1, around.year, around.year + 1) for m in months]


def next_run_on(frequency: str, run_day: int, on_or_after: date) -> date:
    """The first run date on or after the day given."""
    return next(d for d in _run_dates(frequency, run_day, on_or_after) if d >= on_or_after)


def latest_run_on(frequency: str, run_day: int, on_or_before: date) -> date:
    """The last run date on or before the day given."""
    return [d for d in _run_dates(frequency, run_day, on_or_before) if d <= on_or_before][-1]


def send_now_period(frequency: str, today: date) -> Period:
    """The latest period that has ended by `today`, whatever the schedule's run day ("Send now")."""
    return period_for(frequency, latest_run_on(frequency, 1, today))


def period_for(frequency: str, run_on: date) -> Period:
    """The period a run on `run_on` covers: the one that ended before it."""
    if frequency == "monthly":
        end = run_on.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
        label = end.strftime("%B %Y")
    elif frequency == "quarterly":
        end = run_on.replace(day=1) - timedelta(days=1)
        m = end.month - 2
        start = date(end.year, m, 1)
        label = f"{MONTHS[start.month - 1]} to {MONTHS[end.month - 1]} {end.year}"
    elif frequency == "yearly":
        start, end = date(run_on.year - 1, 1, 1), date(run_on.year - 1, 12, 31)
        label = str(start.year)
    elif frequency == "fy_end":
        end = date(run_on.year if run_on.month >= 4 else run_on.year - 1, 3, 31)
        start = date(end.year - 1, 4, 1)
        label = f"FY {financial_year(start)}"
    else:
        raise ValueError(f"Frequency must be one of: {', '.join(FREQUENCIES)}")
    return Period(f"{start.isoformat()}..{end.isoformat()}", label, start, end)


def window_for(kind: str, period: Period) -> statements.Window:
    return statements.Window(as_on=period.end, start=period.start, end=period.end, fy=period.fy)


# ---------------------------------------------------------------- recipients

def recipients(db: Session, schedule: ReportSchedule) -> list[Client]:
    """The investors a schedule sends to, right now (a family or segment may have changed since it was made)."""
    q = select(Client).where(Client.firm_id == schedule.firm_id)
    if schedule.target == "client":
        ids = [schedule.client_id] if schedule.client_id else []
    elif schedule.target == "family":
        if not schedule.family_id:
            return []
        return list(db.scalars(q.where(Client.family_id == schedule.family_id).order_by(Client.name)))
    elif schedule.target == "segment":
        seg = db.get(ClientSegment, schedule.segment_id) if schedule.segment_id else None
        if seg is None or seg.firm_id != schedule.firm_id:
            return []
        from .. import segments

        ids = [r["id"] for r in segments.run(db, schedule.firm_id, segments.clean_group(seg.rules))]
    else:
        return []
    if not ids:
        return []
    found = {c.id: c for c in db.scalars(q.where(Client.id.in_(ids)))}
    return [found[i] for i in ids if i in found][: statements.pdf_settings.max_recipients]


def target_label(db: Session, schedule: ReportSchedule) -> str:
    if schedule.target == "client":
        c = db.get(Client, schedule.client_id) if schedule.client_id else None
        return c.name if c else "A client no longer on file"
    if schedule.target == "family":
        from ...models import Family

        f = db.get(Family, schedule.family_id) if schedule.family_id else None
        return f"{f.name} (every member)" if f else "A family no longer on file"
    seg = db.get(ClientSegment, schedule.segment_id) if schedule.segment_id else None
    return f"Segment: {seg.name}" if seg else "A segment no longer on file"


# ---------------------------------------------------------------- sending

def why_not(db: Session, client: Client, schedule: ReportSchedule) -> str | None:
    """Why this investor cannot get the email, or None."""
    from ..consent import has_withdrawn
    from ..mailer import valid_address

    if not valid_address(client.email):
        return "No email address on file"
    if schedule.protect and len((client.pan or "").strip()) != 10:
        return "No PAN on file to lock the PDF with"
    if has_withdrawn(db, client.id, "communications"):
        return "The investor turned off messages about their account"
    return None


def email_for(firm: Firm, client: Client, period: Period, labels: list[str], protect: bool) -> tuple[str, str, str]:
    from ..email_templates import render_text_email

    first = (client.name or "").split(" ")[0] or "there"
    subject = f"Your statements for {period.label}"
    lines = [f"Dear {first},", "",
             f"Your statements for {period.label} from {firm.name} are attached:",
             *[f"- {x}" for x in labels], ""]
    if protect:
        lines += ["The files are locked. Open them with your PAN in capital letters, for example ABCDE1234F.", ""]
    lines += ["Reply to this email if anything looks wrong.", "", "Regards,", firm.name]
    html, text = render_text_email(firm, subject, "\n".join(lines), category="transactional")
    return subject, html, text


def send_one(db: Session, firm: Firm, schedule: ReportSchedule, client: Client, period: Period) -> str:
    """Make and queue one investor's email for the period, unless it already went. Returns the outcome:
    sent, already, skipped or failed. The caller commits."""
    from ..mailer import MailInputError, send_email

    run = db.scalar(select(ReportRun).where(ReportRun.schedule_id == schedule.id, ReportRun.client_id == client.id,
                                            ReportRun.period == period.key).with_for_update())
    if run is not None and run.status == "sent":
        return "already"
    if run is None:
        run = ReportRun(firm_id=firm.id, schedule_id=schedule.id, client_id=client.id, period=period.key,
                        period_label=period.label, status="failed")
        db.add(run)
    run.schedule_name = schedule.name
    reason = why_not(db, client, schedule)
    if reason:
        run.status, run.error, run.reports = "skipped", reason, None
        db.flush()
        return "skipped"
    scope = Scope(firm.id, [client.id], None, schedule.held if schedule.held in ("all", "agent") else "all")
    password = client.pan.strip().upper() if schedule.protect else None
    files, labels, notes = [], [], []
    for kind in schedule.reports or []:
        k = statements.KINDS.get(kind)
        if k is None:
            continue
        try:
            # a savepoint: a statement that breaks (even on a database error) leaves the investor's others
            with db.begin_nested():
                body = statements.build(db, firm, kind, scope, window_for(kind, period), password=password)
        except statements.StatementError as e:
            notes.append(f"{k.label}: {e}")
            continue
        except Exception:
            log.exception("statements: schedule %s, client %s, %s could not be made", schedule.id, client.id, kind)
            notes.append(f"{k.label}: could not be made")
            continue
        files.append({"filename": statements.filename(kind, client.name, period.end.isoformat()),
                      "content_type": "application/pdf", "content": body})
        labels.append(k.label)
    if not files:
        run.status, run.error = "failed", "; ".join(notes) or "No statement could be made"
        db.flush()
        return "failed"
    subject, html, text = email_for(firm, client, period, labels, bool(password))
    try:
        row = send_email(db, firm.id, client.email, subject, html, text, "transactional", attachments=files)
    except MailInputError as e:
        run.status, run.error = "failed", str(e)[:500]
        db.flush()
        return "failed"
    if row.status == "suppressed":
        run.status, run.error, run.outbox_id = "skipped", row.error, row.id
        db.flush()
        return "skipped"
    run.status, run.outbox_id = "sent", row.id
    run.reports = [k for k in schedule.reports if statements.KINDS.get(k) and statements.KINDS[k].label in labels]
    run.error = "; ".join(notes) or None
    db.flush()
    return "sent"


def send_period(db: Session, schedule: ReportSchedule, period: Period, check: Callable[[], None] | None = None) -> dict:
    """Send the period to every recipient, committing after each so a retry never sends twice."""
    firm = db.get(Firm, schedule.firm_id)
    counts = {"sent": 0, "already": 0, "skipped": 0, "failed": 0, "recipients": 0}
    if firm is None or not firm.is_active:
        return counts
    people = recipients(db, schedule)
    counts["recipients"] = len(people)
    for client in people:
        if check:
            check()
        try:
            outcome = send_one(db, firm, schedule, client, period)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("statements: schedule %s, client %s failed", schedule.id, client.id)
            outcome = "failed"
        counts[outcome] += 1
    return counts


def _finish(db: Session, schedule_id: int, period: Period, counts: dict, today: date, advance: bool) -> None:
    schedule = db.get(ReportSchedule, schedule_id)
    if schedule is None:
        return
    schedule.last_run_at = datetime.now(UTC)
    schedule.last_period = period.label
    schedule.last_result = {k: counts.get(k, 0) for k in ("recipients", "sent", "already", "skipped", "failed")}
    if advance:
        schedule.next_run_on = next_run_on(schedule.frequency, schedule.day, today + timedelta(days=1))
    db.commit()


def _why_failed(e: Exception) -> str:
    from ..segments import SegmentError

    if isinstance(e, SegmentError):
        return f"The segment's rules no longer work ({e}). Fix the segment; the schedule tries again each day."
    return "Something went wrong while sending. The schedule tries again tomorrow."


def _failed(db: Session, schedule_id: int, period: Period, e: Exception) -> str:
    """Note a schedule's failure on it (its next date stays, so the daily job tries again)."""
    db.rollback()
    log.exception("statements: schedule %s failed for %s", schedule_id, period.label, exc_info=e)
    why = _why_failed(e)
    schedule = db.get(ReportSchedule, schedule_id)
    if schedule is not None:
        schedule.last_run_at = datetime.now(UTC)
        schedule.last_period = period.label
        schedule.last_result = {"recipients": 0, "sent": 0, "already": 0, "skipped": 0, "failed": 0, "error": why}
        db.commit()
    return why


def _send(db: Session, schedule: ReportSchedule, period: Period, today: date, advance: bool,
          check: Callable[[], None] | None) -> dict:
    """One schedule's period, end to end; a failure is noted on the schedule instead of raised (a stopped
    job still stops)."""
    from ...jobs.registry import Stopped

    sid = schedule.id
    try:
        counts = send_period(db, schedule, period, check)
        _finish(db, sid, period, counts, today, advance=advance)
    except Stopped:
        raise
    except Exception as e:  # noqa: BLE001 - _failed logs it with the traceback and notes it on the schedule
        return {"schedule_id": sid, "period": period.label, "error": _failed(db, sid, period, e)}
    return {"schedule_id": sid, "period": period.label, **counts}


def run_schedule_now(db: Session, schedule: ReportSchedule, today: date | None = None,
                     check: Callable[[], None] | None = None) -> dict:
    """"Send now": the latest period that has ended (whatever the run day), to anyone who has not had it
    yet. The schedule's next date stays as it is."""
    today = today or today_ist()
    return _send(db, schedule, send_now_period(schedule.frequency, today), today, False, check)


def run_due(db: Session, firm_id: int, today: date | None = None, check: Callable[[], None] | None = None,
            only: list[int] | None = None) -> dict:
    """Every enabled schedule of the firm whose date has come (of `only`, when given): its latest period,
    then its next date."""
    today = today or today_ist()
    q = select(ReportSchedule.id).where(
        ReportSchedule.firm_id == firm_id, ReportSchedule.enabled.is_(True), ReportSchedule.next_run_on.is_not(None),
        ReportSchedule.next_run_on <= today)
    if only is not None:
        q = q.where(ReportSchedule.id.in_(only))
    ids = list(db.scalars(q.order_by(ReportSchedule.id)))
    done = []
    for sid in ids:
        if check:
            check()
        schedule = db.get(ReportSchedule, sid, with_for_update={"skip_locked": True}, populate_existing=True)
        if schedule is None or not schedule.enabled or schedule.next_run_on is None or schedule.next_run_on > today:
            db.rollback()
            continue
        period = period_for(schedule.frequency, latest_run_on(schedule.frequency, schedule.day, today))
        done.append(_send(db, schedule, period, today, True, check))
    return {"date": today.isoformat(), "schedules": done}


def describe(db: Session, schedule: ReportSchedule) -> dict:
    nxt = schedule.next_run_on
    return {
        "id": schedule.id, "name": schedule.name, "target": schedule.target, "client_id": schedule.client_id,
        "family_id": schedule.family_id, "segment_id": schedule.segment_id, "target_label": target_label(db, schedule),
        "reports": list(schedule.reports or []),
        "report_labels": [statements.KINDS[k].label for k in schedule.reports or [] if k in statements.KINDS],
        "frequency": schedule.frequency, "frequency_label": FREQUENCIES.get(schedule.frequency, schedule.frequency),
        "day": schedule.day, "held": schedule.held, "protect": schedule.protect, "enabled": schedule.enabled,
        "next_run_on": nxt, "next_period": period_for(schedule.frequency, nxt).label if nxt else None,
        "last_run_at": schedule.last_run_at, "last_period": schedule.last_period, "last_result": schedule.last_result,
        "created_at": schedule.created_at,
    }


def run_row(r: ReportRun, client_name: str | None, schedule_name: str | None) -> dict:
    return {
        "id": r.id, "schedule_id": r.schedule_id, "schedule": schedule_name or r.schedule_name, "client_id": r.client_id,
        "client": client_name, "period": r.period_label, "period_key": r.period, "status": r.status,
        "reports": [statements.KINDS[k].label for k in r.reports or [] if k in statements.KINDS],
        "report_keys": list(r.reports or []), "error": r.error, "created_at": r.created_at,
        "start": r.period.split("..")[0], "end": r.period.split("..")[-1],
    }


__all__ = ["FREQUENCIES", "TARGETS", "Period", "describe", "latest_run_on", "next_run_on", "period_for",
           "recipients", "run_due", "run_row", "run_schedule_now", "send_now_period", "send_one", "send_period",
           "today_ist"]
