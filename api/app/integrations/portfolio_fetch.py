"""Fetching an investor's mutual fund statement with their OTP.

The flow is the same whichever provider does it (MF Central's intermediary API,
an Account Aggregator, or a CAS-fetch service):

  1. start(pan, contact)   the provider sends an OTP to the investor's registered
                           mobile or email and gives back a reference
  2. verify(ref, otp)      the provider checks the OTP and returns the statement

The statement comes back in the shape `casparser` produces, so it goes through
the same `import_cas` as an uploaded PDF. The OTP is passed through, never kept.

Only the mock is built. It accepts the OTP 123456 and returns sample funds that
are made up from the PAN, so practise on a demo client, not a real one.

MF Central's third-party (intermediary) API is suspended, so FETCH_MODE=mock is the
working provider. `MfCentralFirmCredentials` is the shape of the route some
platforms use instead, where a firm signs in to MF Central with its own
distributor credentials: it is a stub, NOT LIVE, and refuses every call.

Honesty rule (`fetch_status`): a practice provider is never shown to real
investors as if it were real. With ENV=prod and FETCH_MODE=mock the OTP fetch is
switched off: the endpoints answer 404 and the screens hide it. Anywhere else the
mock is labelled "Practice mode" before the OTP is sent.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Protocol

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import NavHistory, Scheme

MOCK_OTP = "123456"


@dataclass
class Started:
    ref: str
    expires_in: int  # seconds


class FetchProvider(Protocol):
    name: str
    simulated: bool

    def start(self, pan: str, contact: str) -> Started: ...
    def verify(self, ref: str, pan: str, otp: str) -> dict: ...


class MockFetch:
    """Stands in for a real provider. Nothing leaves this machine."""

    name = "mock"
    simulated = True

    def __init__(self, db: Session) -> None:
        self.db = db

    def start(self, pan: str, contact: str) -> Started:
        return Started(ref=f"MOCK-{uuid.uuid4().hex[:16]}", expires_in=300)

    def verify(self, ref: str, pan: str, otp: str) -> dict:
        if otp.strip() != MOCK_OTP:
            raise ValueError("That OTP is not right. Check the latest message and try again.")
        return self._statement(pan)

    def _statement(self, pan: str) -> dict:
        """Two years of monthly SIPs in three funds, chosen from the PAN so a
        repeat fetch returns the same statement (and imports nothing new)."""
        cutoff = date.today() - timedelta(days=730)
        rows = self.db.execute(
            select(Scheme).join(NavHistory, NavHistory.scheme_id == Scheme.id)
            .where(Scheme.isin.is_not(None), Scheme.category == "Equity", Scheme.nav.is_not(None))
            .group_by(Scheme.id).having(func.min(NavHistory.date) <= cutoff).order_by(Scheme.id)
        ).scalars().all()
        if not rows:
            raise ValueError("The practice provider has no fund prices to build a statement from.")
        seed = int(hashlib.sha256(pan.encode()).hexdigest(), 16)
        picks = [rows[(seed >> (i * 8)) % len(rows)] for i in range(3)]
        picks = list({s.id: s for s in picks}.values())
        advisors = [("DIRECT", None), ("ARN-99999", "Sample Distributor"), ("DIRECT", None)]

        folios = []
        for i, scheme in enumerate(picks):
            navs = dict(self.db.execute(select(NavHistory.date, NavHistory.nav)
                                        .where(NavHistory.scheme_id == scheme.id, NavHistory.date >= cutoff - timedelta(days=10))).all())
            days = sorted(navs)
            txns, balance = [], Decimal(0)
            month = date(cutoff.year, cutoff.month, 5)
            while month <= date.today():
                nav_day = max((d for d in days if d <= month), default=None)
                if nav_day:
                    nav = navs[nav_day]
                    units = (Decimal(5000) / nav).quantize(Decimal("0.001"))
                    balance += units
                    txns.append({"date": nav_day, "description": "SIP Purchase", "amount": Decimal(5000), "units": units,
                                 "nav": nav, "balance": balance, "type": "PURCHASE_SIP"})
                month = date(month.year + (month.month // 12), month.month % 12 + 1, 5)
            code, adviser = advisors[i % len(advisors)]
            folios.append({"folio": f"{9100000 + seed % 89999 + i}", "amc": "", "PAN": pan, "schemes": [{
                "scheme": scheme.name, "advisor": code, "advisor_name": adviser, "isin": scheme.isin, "amfi": str(scheme.amfi_code),
                "rta_code": "", "rta": "MOCK", "open": Decimal(0), "close": balance, "close_calculated": balance,
                "valuation": {"date": scheme.nav_date, "nav": scheme.nav, "value": balance * scheme.nav, "cost": None},
                "transactions": txns,
            }]})
        return {"statement_period": {"from": cutoff.isoformat(), "to": date.today().isoformat()},
                "investor_info": {"name": None, "email": "", "address": "", "mobile": ""},
                "folios": folios, "cas_type": "DETAILED", "file_type": "MOCK"}


class FetchNotLive(RuntimeError):
    """A provider that is only a stub was asked to do real work."""


@dataclass
class FirmCredentials:
    """What a firm would keep to sign in to MF Central as itself. Never filled in today."""

    arn: str
    user_id: str
    secret_ref: str  # where the encrypted secret would live; the secret itself is never passed around


class MfCentralFirmCredentials:
    """STUB, NOT LIVE. The firm-credential route: the firm's own MF Central distributor login asks
    MF Central to send the investor an OTP and returns the investor's CAS once it is entered.

    Nothing here talks to MF Central. Building it needs MF Central's written terms for the route,
    the request and response formats from its documentation, a place to keep each firm's encrypted
    credentials, and a test login. Until then every call raises FetchNotLive."""

    name = "mfcentral_firm"
    simulated = False
    live = False

    def __init__(self, db: Session, credentials: FirmCredentials | None = None) -> None:
        self.db = db
        self.credentials = credentials

    def start(self, pan: str, contact: str) -> Started:
        raise FetchNotLive("Fetching through the firm's own MF Central login is not built yet.")

    def verify(self, ref: str, pan: str, otp: str) -> dict:
        raise FetchNotLive("Fetching through the firm's own MF Central login is not built yet.")


class EnvSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"  # ENV: dev | test | staging | prod


def environment() -> str:
    return EnvSettings().env.strip().lower()


def fetch_status() -> str:
    """"off": no OTP fetch at all (a practice provider in production, or a provider that is only a stub);
    "practice": the mock, labelled as practice on screen; "live": a real provider (none is built yet)."""
    mode = settings.fetch_mode.strip().lower()
    if mode == "mock":
        return "off" if environment() in ("prod", "production") else "practice"
    return "off"  # no live adapter exists; MfCentralFirmCredentials is a stub


def get_fetcher(db: Session) -> FetchProvider:
    mode = settings.fetch_mode.strip().lower()
    if mode == "mock":
        return MockFetch(db)
    if mode == "mfcentral_firm":
        return MfCentralFirmCredentials(db)
    raise RuntimeError(f"FETCH_MODE={settings.fetch_mode} has no adapter yet; only mock is built")
