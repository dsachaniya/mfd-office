"""Razorpay: plans, subscriptions, invoices and webhook signatures.

    from app.integrations.razorpay import get_razorpay, billing_settings
    rp = get_razorpay()                    # MockRazorpay with BILLING_MODE=mock (the default)
    sub = rp.create_subscription("plan_X", total_count=120, notes={"firm_id": "7"})
    rp.fetch_subscription(sub["id"])

BILLING_MODE
- mock (default): nothing leaves the machine. Subscriptions live in this process's memory and
  the billing page offers a practice payment, which plays the webhooks Razorpay would send.
- test: the real API with test keys (rzp_test_…). No money moves.
- live: the real API with live keys (rzp_live_…). Not switched on yet: the owner keeps Razorpay
  in test mode until the GST invoices and the refund flow have been checked.

Both real modes go over httpx to https://api.razorpay.com/v1 with the key id and secret as basic
auth. Every entity comes back as Razorpay's own JSON (a dict); amounts are in paise and times
are Unix seconds.

Webhooks are signed: X-Razorpay-Signature is the hex HMAC-SHA256 of the raw body with the webhook
secret. RAZORPAY_WEBHOOK_SECRET_PREVIOUS is accepted as well, so the secret can be rotated in the
Razorpay dashboard without losing the events sent meanwhile.

The built-in development secret (MOCK_WEBHOOK_SECRET), practice payments and self-signed Checkout
results work only with BILLING_MODE=mock AND ENV=dev. Anywhere else the webhook needs
RAZORPAY_WEBHOOK_SECRET and Checkout needs RAZORPAY_KEY_SECRET, so nobody can sign their own
events with a constant from the source code.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Any, Protocol

import httpx
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

API_BASE = "https://api.razorpay.com/v1"
CHECKOUT_JS = "https://checkout.razorpay.com/v1/checkout.js"
MOCK_WEBHOOK_SECRET = "mock-webhook-secret-for-local-development"


class BillingSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    env: str = "dev"  # ENV (dev | staging | prod), as app/config.py reads it
    billing_mode: str = "mock"  # BILLING_MODE: mock | test | live
    # BILLING_ENFORCE: read-only for unpaid firms and the plan limits; off only to rescue a firm by hand
    billing_enforce: bool = True
    # BILLING_TRIAL_DAYS (or TRIAL_DAYS): a new firm's trial, with no card
    billing_trial_days: int = Field(default=14, validation_alias=AliasChoices("BILLING_TRIAL_DAYS", "TRIAL_DAYS"))
    billing_trial_plan: str = "growth"  # BILLING_TRIAL_PLAN: the plan a trial has the limits of
    billing_auto_trial: bool = True  # BILLING_AUTO_TRIAL: start a trial for every new firm
    # BILLING_GRACE_DAYS: writable this long after a trial or a cancelled paid period ends
    billing_grace_days: int = 3
    # BILLING_HALT_GRACE_DAYS: writable this long after Razorpay gives up on a failed charge (halted).
    # Razorpay has already retried for days by then (the firm saw the "pending" banner meanwhile).
    billing_halt_grace_days: int = 0
    billing_gst_percent: int = 18  # BILLING_GST_PERCENT, added on top of plan prices
    # BILLING_READONLY_EXEMPT_PATHS: comma-separated /api path prefixes a read-only firm may still write to
    billing_readonly_exempt_paths: str = ""
    billing_total_count: int = 120  # BILLING_TOTAL_COUNT: charges a Razorpay subscription is made for

    razorpay_key_id: str = ""  # RAZORPAY_KEY_ID (rzp_test_… or rzp_live_…)
    razorpay_key_secret: str = ""  # RAZORPAY_KEY_SECRET
    razorpay_webhook_secret: str = ""  # RAZORPAY_WEBHOOK_SECRET
    razorpay_webhook_secret_previous: str = ""  # RAZORPAY_WEBHOOK_SECRET_PREVIOUS, during a rotation
    razorpay_api_base: str = API_BASE  # RAZORPAY_API_BASE
    razorpay_timeout_seconds: float = 20.0

    @property
    def mode(self) -> str:
        mode = (self.billing_mode or "mock").strip().lower()
        return mode if mode in ("mock", "test", "live") else "mock"

    @property
    def is_mock(self) -> bool:
        return self.mode == "mock"

    @property
    def environment(self) -> str:
        value = (self.env or "dev").strip().lower()
        return {"production": "prod", "development": "dev", "local": "dev", "stage": "staging"}.get(value, value)

    @property
    def practice_allowed(self) -> bool:
        """Practice payments, the built-in webhook secret and self-signed Checkout results: only
        BILLING_MODE=mock on a developer's machine (ENV=dev)."""
        return self.is_mock and self.environment == "dev"

    def webhook_secrets(self) -> list[str]:
        out = [s for s in (self.razorpay_webhook_secret, self.razorpay_webhook_secret_previous) if s]
        if not out and self.practice_allowed:
            out = [MOCK_WEBHOOK_SECRET]
        return out

    def problems(self, env: str) -> list[str]:
        """What is unsafe for a staging or production start (for app/settings_guard.py)."""
        if env not in ("staging", "prod"):
            return []
        out: list[str] = []
        if self.mode == "mock" and env == "prod":
            out.append("BILLING_MODE=mock in prod: practice payments are off outside dev, so no agent could pay and "
                       "every trial would end read-only. Use BILLING_MODE=test (or live) with Razorpay keys")
        if not self.razorpay_webhook_secret or len(self.razorpay_webhook_secret) < 16:
            out.append("RAZORPAY_WEBHOOK_SECRET must be set (16 characters or more), in every BILLING_MODE")
        if self.razorpay_webhook_secret_previous and len(self.razorpay_webhook_secret_previous) < 16:
            out.append("RAZORPAY_WEBHOOK_SECRET_PREVIOUS must be 16 characters or more (or empty)")
        if self.mode != "mock":
            if not (self.razorpay_key_id and self.razorpay_key_secret):
                out.append("BILLING_MODE needs RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET")
            prefix = "rzp_live_" if self.mode == "live" else "rzp_test_"
            if self.razorpay_key_id and not self.razorpay_key_id.startswith(prefix):
                out.append(f"BILLING_MODE={self.mode} needs a key id starting {prefix}")
        if not self.billing_enforce and env == "prod":
            out.append("BILLING_ENFORCE is off: unpaid firms keep full access")
        return out


billing_settings = BillingSettings()


class RazorpayError(Exception):
    """Razorpay refused or could not be reached. `message` is safe to show."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


# ---------------------------------------------------------------- signatures

def sign(body: bytes | str, secret: str) -> str:
    data = body.encode() if isinstance(body, str) else body
    return hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()


def verify_webhook(body: bytes, signature: str | None, secrets_: list[str] | None = None) -> bool:
    """True when `signature` is the HMAC-SHA256 of `body` under the current or the previous secret."""
    if not signature:
        return False
    for secret in secrets_ if secrets_ is not None else billing_settings.webhook_secrets():
        if hmac.compare_digest(sign(body, secret), signature.strip()):
            return True
    return False


def verify_checkout(payment_id: str, subscription_id: str, signature: str, key_secret: str | None = None) -> bool:
    """Checkout's handler signature for a subscription: HMAC-SHA256 of "<payment id>|<subscription id>"."""
    secret = key_secret if key_secret is not None else billing_settings.razorpay_key_secret
    if billing_settings.practice_allowed and not secret:
        secret = MOCK_WEBHOOK_SECRET
    if not (secret and signature):
        return False
    return hmac.compare_digest(sign(f"{payment_id}|{subscription_id}", secret), signature.strip())


# ---------------------------------------------------------------- adapters

class Razorpay(Protocol):
    simulated: bool

    def create_plan(self, *, name: str, amount_paise: int, period: str, interval: int = 1,
                    description: str | None = None, notes: dict | None = None) -> dict: ...

    def create_customer(self, *, name: str, email: str | None, contact: str | None = None,
                        gstin: str | None = None, notes: dict | None = None) -> dict: ...

    def create_subscription(self, plan_id: str, *, total_count: int, customer_id: str | None = None,
                            start_at: int | None = None, notes: dict | None = None) -> dict: ...

    def fetch_subscription(self, subscription_id: str) -> dict: ...

    def update_subscription(self, subscription_id: str, *, plan_id: str, schedule_change_at: str = "now") -> dict: ...

    def cancel_subscription(self, subscription_id: str, *, at_cycle_end: bool = True) -> dict: ...

    def subscription_invoices(self, subscription_id: str) -> list[dict]: ...


class HttpRazorpay:
    """The real API (test or live keys)."""

    simulated = False

    def __init__(self, s: BillingSettings | None = None, client: httpx.Client | None = None):
        self.s = s or billing_settings
        if not (self.s.razorpay_key_id and self.s.razorpay_key_secret):
            raise RazorpayError("Razorpay keys are not set (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)")
        self.client = client or httpx.Client(
            base_url=self.s.razorpay_api_base.rstrip("/"),
            auth=(self.s.razorpay_key_id, self.s.razorpay_key_secret),
            timeout=self.s.razorpay_timeout_seconds,
            headers={"Content-Type": "application/json"},
        )

    def _call(self, method: str, path: str, json: dict | None = None, params: dict | None = None) -> Any:
        try:
            r = self.client.request(method, path, json=json, params=params)
        except httpx.HTTPError as exc:
            raise RazorpayError("Razorpay could not be reached. Try again in a minute.") from exc
        if r.status_code >= 400:
            try:
                err = r.json().get("error", {})
            except ValueError:
                err = {}
            raise RazorpayError(err.get("description") or f"Razorpay refused the request ({r.status_code})",
                                r.status_code, err.get("code"))
        return r.json()

    def create_plan(self, *, name, amount_paise, period, interval=1, description=None, notes=None):
        return self._call("POST", "/plans", {
            "period": period, "interval": interval, "notes": notes or {},
            "item": {"name": name, "amount": int(amount_paise), "currency": "INR", "description": description or name},
        })

    def create_customer(self, *, name, email, contact=None, gstin=None, notes=None):
        body = {"name": name, "fail_existing": "0", "notes": notes or {}}
        if email:
            body["email"] = email
        if contact:
            body["contact"] = contact
        if gstin:
            body["gstin"] = gstin
        return self._call("POST", "/customers", body)

    def create_subscription(self, plan_id, *, total_count, customer_id=None, start_at=None, notes=None):
        body: dict[str, Any] = {"plan_id": plan_id, "total_count": total_count, "customer_notify": 1, "notes": notes or {}}
        if customer_id:
            body["customer_id"] = customer_id
        if start_at:
            body["start_at"] = int(start_at)
        return self._call("POST", "/subscriptions", body)

    def fetch_subscription(self, subscription_id):
        return self._call("GET", f"/subscriptions/{subscription_id}")

    def update_subscription(self, subscription_id, *, plan_id, schedule_change_at="now"):
        return self._call("PATCH", f"/subscriptions/{subscription_id}",
                          {"plan_id": plan_id, "schedule_change_at": schedule_change_at, "customer_notify": 1})

    def cancel_subscription(self, subscription_id, *, at_cycle_end=True):
        return self._call("POST", f"/subscriptions/{subscription_id}/cancel", {"cancel_at_cycle_end": 1 if at_cycle_end else 0})

    def subscription_invoices(self, subscription_id):
        return self._call("GET", "/invoices", params={"subscription_id": subscription_id, "count": 100}).get("items", [])


class MockRazorpay:
    """Razorpay in memory, for development and tests. Nothing is charged and nothing leaves the
    machine. `fetch_subscription` of an id it never made answers "not found", so the hourly
    reconcile leaves such rows alone."""

    simulated = True

    def __init__(self):
        self.plans: dict[str, dict] = {}
        self.customers: dict[str, dict] = {}
        self.subscriptions: dict[str, dict] = {}
        self.invoices: dict[str, list[dict]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _id(prefix: str) -> str:
        return f"{prefix}_mock{secrets.token_hex(6)}"

    def create_plan(self, *, name, amount_paise, period, interval=1, description=None, notes=None):
        plan = {"id": self._id("plan"), "entity": "plan", "period": period, "interval": interval,
                "item": {"name": name, "amount": int(amount_paise), "currency": "INR", "description": description},
                "notes": notes or {}, "created_at": int(time.time())}
        self.plans[plan["id"]] = plan
        return plan

    def create_customer(self, *, name, email, contact=None, gstin=None, notes=None):
        customer = {"id": self._id("cust"), "entity": "customer", "name": name, "email": email, "contact": contact,
                    "gstin": gstin, "notes": notes or {}, "created_at": int(time.time())}
        self.customers[customer["id"]] = customer
        return customer

    def create_subscription(self, plan_id, *, total_count, customer_id=None, start_at=None, notes=None):
        now = int(time.time())
        sub = {
            "id": self._id("sub"), "entity": "subscription", "plan_id": plan_id, "customer_id": customer_id,
            "status": "created", "current_start": None, "current_end": None, "ended_at": None, "quantity": 1,
            "notes": notes or {}, "charge_at": start_at or now, "start_at": start_at, "end_at": None,
            "auth_attempts": 0, "total_count": total_count, "paid_count": 0, "customer_notify": True,
            "created_at": now, "short_url": None, "has_scheduled_changes": False, "remaining_count": total_count,
        }
        with self._lock:
            self.subscriptions[sub["id"]] = sub
        return dict(sub)

    def fetch_subscription(self, subscription_id):
        sub = self.subscriptions.get(subscription_id)
        if sub is None:
            raise RazorpayError("The id provided does not exist", 400, "BAD_REQUEST_ERROR")
        return dict(sub)

    def update_subscription(self, subscription_id, *, plan_id, schedule_change_at="now"):
        sub = self.subscriptions.get(subscription_id)
        if sub is None:
            raise RazorpayError("The id provided does not exist", 400, "BAD_REQUEST_ERROR")
        with self._lock:
            if schedule_change_at == "now":
                sub["plan_id"] = plan_id
                sub["has_scheduled_changes"] = False
            else:
                sub["has_scheduled_changes"] = True
                sub["change_scheduled_at"] = sub.get("current_end")
                sub["_scheduled_plan_id"] = plan_id
        return dict(sub)

    def cancel_subscription(self, subscription_id, *, at_cycle_end=True):
        sub = self.subscriptions.get(subscription_id)
        if sub is None:
            raise RazorpayError("The id provided does not exist", 400, "BAD_REQUEST_ERROR")
        with self._lock:
            if at_cycle_end and sub["status"] in ("active", "authenticated"):
                sub["has_scheduled_changes"] = True
                sub["change_scheduled_at"] = sub.get("current_end")
            else:
                sub["status"] = "cancelled"
                sub["ended_at"] = int(time.time())
        return dict(sub)

    def subscription_invoices(self, subscription_id):
        return [dict(i) for i in self.invoices.get(subscription_id, [])]

    # practice payments: what Razorpay would do when a charge goes through or fails

    def simulate(self, subscription_id: str, status: str, *, amount_paise: int | None = None) -> tuple[dict, dict | None]:
        """Move a subscription to `status` as Razorpay would, and return (subscription, payment).
        "active" charges a period (a captured payment and a paid invoice); "pending" and "halted"
        record a failed charge."""
        sub = self.subscriptions.get(subscription_id)
        if sub is None:  # a subscription made by another process (the API restarted): carry on with a new record
            sub = {"id": subscription_id, "entity": "subscription", "plan_id": None, "status": "created", "paid_count": 0,
                   "current_start": None, "current_end": None, "notes": {}, "created_at": int(time.time())}
            self.subscriptions[subscription_id] = sub
        now = int(time.time())
        payment = None
        with self._lock:
            if status == "active":
                scheduled = sub.pop("_scheduled_plan_id", None)
                if scheduled and sub.get("current_end"):  # a downgrade takes effect at the renewal
                    sub["plan_id"] = scheduled
                    sub["has_scheduled_changes"] = False
                start = max(now, sub.get("current_end") or now)
                sub.update(status="active", current_start=start, current_end=start + 30 * 86400,
                           paid_count=(sub.get("paid_count") or 0) + 1)
                payment = {"id": self._id("pay"), "entity": "payment", "amount": int(amount_paise or 0), "currency": "INR",
                           "status": "captured", "captured": True, "method": "upi", "invoice_id": self._id("inv"),
                           "created_at": now, "error_description": None, "notes": sub.get("notes") or {}}
                self.invoices.setdefault(subscription_id, []).append({
                    "id": payment["invoice_id"], "entity": "invoice", "subscription_id": subscription_id,
                    "payment_id": payment["id"], "status": "paid", "amount": payment["amount"], "currency": "INR",
                    "billing_start": sub["current_start"], "billing_end": sub["current_end"], "paid_at": now,
                })
            elif status in ("pending", "halted"):
                sub["status"] = status
                payment = {"id": self._id("pay"), "entity": "payment", "amount": int(amount_paise or 0), "currency": "INR",
                           "status": "failed", "captured": False, "method": "upi", "invoice_id": None, "created_at": now,
                           "error_description": "Practice payment: the bank declined the charge", "notes": sub.get("notes") or {}}
            else:
                sub["status"] = status
                if status in ("cancelled", "completed", "expired"):
                    sub["ended_at"] = now
        return dict(sub), payment


_mock = MockRazorpay()


def get_razorpay(s: BillingSettings | None = None) -> Razorpay:
    s = s or billing_settings
    if s.is_mock:
        return _mock
    return HttpRazorpay(s)


def is_simulated(s: BillingSettings | None = None) -> bool:
    return (s or billing_settings).is_mock
