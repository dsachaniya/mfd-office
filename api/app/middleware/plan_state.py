"""Read-only for firms that stopped paying.

A firm whose subscription is halted, cancelled, completed, expired or paused (once its grace is
over), or whose trial ended with no plan chosen, may still read everything and export it, but
every POST, PUT, PATCH and DELETE under /api is answered 423 with a plain message and
`"code": "billing_read_only"`, except:

- /api/auth/* and /api/account/* (signing in and out, passwords, two-step verification),
- /api/billing* (choosing a plan and paying is how the firm gets out of read-only),
- /api/consent* (accepting the terms the office asks for before anything else),
- /api/mail/events/, /api/mail/unsubscribe/ (provider webhooks, unsubscribing),
- any path with "export" in it (the firm's data is always theirs to take),
- prefixes in BILLING_READONLY_EXEMPT_PATHS.

A firm a plan move left over its plan's limits (subscriptions.access_with_limits: a scheduled
downgrade or move to Free, or a paid checkout, taking effect after the firm grew) is read-only the
same way once its grace is over, with `"reason": "over_limit"`.

Any read-only firm (whatever the reason) may still shrink: remove things (any DELETE) and switch
logins off (PATCH /api/settings/team/…, /api/settings/investor-logins/…), so it can fit a smaller
plan or Free, which choosing a plan requires. The middleware cannot read the body, so those PATCH
handlers themselves refuse anything but switching a login off while the firm is read-only
(app/routers/settings.py); switching a login back on is also checked against the plan (402).

A firm whose over-limit grace ended because it fits again (an owner raised the plan's limits, or rows
went in a way the flush listener in limits.py does not see) has the spent grace cleared here, on its
next write, so it is not counted again on every request and a later cut to the plan's limits does
not lock it at once.

The caller is read from the session cookie (signature only; app/deps.py still decides whether the
session is valid). The platform owner and firms that are not billed are never blocked.
Limits on adding clients, logins and ARNs (402) are enforced at insert time instead:
app/services/billing/limits.py.
"""

from __future__ import annotations

import json
import logging

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from starlette.requests import cookie_parser

from ..db import SessionLocal
from ..integrations.razorpay import billing_settings

log = logging.getLogger("app.billing")

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
EXEMPT = ("/api/auth/", "/api/account", "/api/billing", "/api/consent", "/api/data/", "/api/impersonation/", "/api/support-access",
          "/api/whatsapp/hooks/", "/api/signup", "/api/segments/run", "/api/segments/export",
          "/api/clients/import/preview", "/api/mail/events/", "/api/mail/unsubscribe/")
TRIM_PATCHES = ("/api/settings/team/", "/api/settings/investor-logins/")  # switching logins off


def may_trim(method: str, path: str) -> bool:
    """What a read-only firm may still do to shrink (to fit a smaller plan or Free)."""
    return method == "DELETE" or (method == "PATCH" and path.startswith(TRIM_PATCHES))


def exempt_paths() -> tuple[str, ...]:
    extra = tuple(p.strip() for p in billing_settings.billing_readonly_exempt_paths.split(",") if p.strip())
    return EXEMPT + extra


def is_exempt(path: str, exempt: tuple[str, ...] | None = None) -> bool:
    if not path.startswith("/api/"):
        return True
    if "export" in path.lower():
        return True
    return any(path.startswith(p) for p in (exempt if exempt is not None else exempt_paths()))


def lock_for_user(user_id: int) -> dict | None:
    """The firm's access when it is read-only, else None."""
    from ..model_parts.billing import Subscription
    from ..models import User
    from ..services.billing.limits import tables_ready
    from ..services.billing.subscriptions import access_with_limits, clear_spent_grace, spent_grace

    with SessionLocal() as db:
        if not tables_ready(db):
            return None
        firm_id = db.scalar(select(User.firm_id).where(User.id == user_id))
        if firm_id is None:
            return None
        sub = db.scalar(select(Subscription).where(Subscription.firm_id == firm_id))
        state = access_with_limits(db, sub)
        if state["reason"] != "over_limit" and spent_grace(sub) and clear_spent_grace(db, firm_id):
            db.commit()  # the firm fits again: the over-limit episode is over
        return state if state["read_only"] else None


class PlanStateMiddleware:
    def __init__(self, app, *, cookie_name: str, exempt: tuple[str, ...]):
        self.app = app
        self.cookie_name = cookie_name
        self.exempt = exempt

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] not in UNSAFE or not billing_settings.billing_enforce
                or is_exempt(scope.get("path", ""), self.exempt)):
            await self.app(scope, receive, send)
            return
        token = None
        for key, value in scope.get("headers", []):
            if key == b"cookie":
                token = cookie_parser(value.decode("latin-1")).get(self.cookie_name)
                break
        user_id = None
        if token:
            from ..security import read_token

            user_id = read_token(token)
        lock = None
        if user_id is not None:
            try:
                lock = await run_in_threadpool(lock_for_user, user_id)
            except Exception:  # never lock a firm out because the check itself failed
                log.exception("plan state check failed")
        if lock is None or may_trim(scope["method"], scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        body = json.dumps({"detail": lock["banner"], "code": "billing_read_only", "reason": lock["reason"]}).encode()
        await send({"type": "http.response.start", "status": 423,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"x-billing-state", b"read_only")]})
        await send({"type": "http.response.body", "body": body})


def install(app) -> None:
    from ..security import COOKIE

    app.add_middleware(PlanStateMiddleware, cookie_name=COOKIE, exempt=exempt_paths())
