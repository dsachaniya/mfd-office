"""A firm's automatic greetings and reminders (scheduled at 08:00 IST for every active firm)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from ...config import settings
from ...integrations.mail import get_mailer
from ...models import Firm
from ...services import engage
from ..registry import Fatal, JobContext, handler

IST = ZoneInfo("Asia/Kolkata")


@handler("engage.greetings", timeout=900)
def send_greetings(ctx: JobContext) -> dict:
    """Runs services.engage.run_greetings for the job's firm on today's Indian date
    (or `payload["date"]`). Safe to repeat: already-sent messages are skipped.

    run_greetings records what it sent in one commit at its end, so the handler checks
    for a stop only before it starts: stopping it half-way would lose the record of
    messages already sent, and the next try would send them again."""
    if ctx.firm_id is None:
        raise Fatal("Greetings need a firm")
    firm = ctx.db.get(Firm, ctx.firm_id)
    if firm is None:
        raise Fatal("The firm no longer exists")
    if not firm.is_active:
        return {"skipped": "The firm is switched off"}
    ctx.check()
    day = date.fromisoformat(ctx.payload["date"]) if ctx.payload.get("date") else datetime.now(UTC).astimezone(IST).date()
    result = engage.run_greetings(ctx.db, get_mailer(), firm, today=day)
    return {**result, "simulated": settings.mail_mode == "mock"}
