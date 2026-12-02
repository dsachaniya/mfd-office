"""Account links (package P19): the lookup and email behind POST /api/account/forgot.

The request only checks the address's shape and queues this job, so a known and an unknown address
take the same steps and the same time there; whether a link goes out is decided here."""

from __future__ import annotations

from ...services import auth_tokens
from ..registry import JobContext, handler


@handler("account.forgot", timeout=120, max_attempts=3)
def forgot(ctx: JobContext) -> dict:
    # Safe to repeat: a second run within a minute finds the link just sent and sends nothing.
    # The result says nothing about whether the address has a login (jobs can be listed).
    auth_tokens.request_reset(ctx.db, str(ctx.payload.get("email") or ""), ctx.payload.get("ip"))
    return {"ok": True}
