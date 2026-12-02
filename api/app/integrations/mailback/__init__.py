"""RTA level 3: asking a registrar to mail a report, behind one adapter interface.

    from app.integrations.mailback import get_adapter, mailback_settings
    adapter = get_adapter("CAMS")          # MockMailback in mock mode; CamsLive (a stub) in live mode

MAILBACK_MODE
    mock (default)  the simulated registrar (mock.py): accepts every request and later delivers a
                    synthetic file through the RTA pipeline. Everything it makes says SIMULATED.
                    Refused in ENV=prod, so no invented transaction reaches a real firm.
    live            the live adapters (cams_live.py, kfintech_live.py). They are STUBS and raise
                    LiveAdapterNotEnabled: neither registrar has an official API, captchas are never
                    bypassed, and live requests need the registrar's written permission, recorded by
                    the platform owner in MAILBACK_LIVE_PERMISSION.
    off             no requests at all.

The supported route for real files is the registrar's own scheduled mailback (CAMS "Schedule this
job", KFintech DSS "Subscription Services") delivering to the firm's inbound mailbox (RTA level 2).
"""

from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from .base import LiveAdapterNotEnabled, MailbackAdapter, MailbackError, Period, RequestResult
from .cams_live import CamsLive
from .kfintech_live import KfintechLive
from .mock import MockMailback


class MailbackSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="MAILBACK_")

    # MAILBACK_MODE: mock | live | off
    mode: Literal["mock", "live", "off"] = "mock"
    # MAILBACK_LIVE_PERMISSION: the platform owner's record of the registrars' written permission
    # (for example "CAMS letter ref 123, 2027-01-10"). Empty = no permission. Even when set, the live
    # adapters are stubs and refuse.
    live_permission: str = ""
    # MAILBACK_EXPECTED_HOURS: when a requested file is expected, after the request
    expected_hours: float = 2.0
    # MAILBACK_OVERDUE_HOURS: no matching file this long after the request marks it overdue
    overdue_hours: float = 36.0
    # MAILBACK_MOCK_DELAY_SECONDS: how long the simulated registrar takes to "mail" the file
    mock_delay_seconds: int = 60
    # MAILBACK_MATCH_DAYS: an open request older than this no longer takes files that arrive (it stays
    # overdue in the log), so one missed file cannot shift every later file onto the wrong request
    match_days: float = 7.0


mailback_settings = MailbackSettings()


def _env() -> str:
    from ...settings_guard import current_env

    return current_env()


OFF_MESSAGE = "Mailback requests are switched off (MAILBACK_MODE=off)."
PROD_MOCK_MESSAGE = "Simulated mailback is switched off in production, and live requests are not enabled."


class Refused(MailbackAdapter):
    """MAILBACK_MODE=off, or mock mode in production (never put invented transactions into a real firm)."""

    name = "Mailback switched off"

    def __init__(self, rta: str, message: str):
        self.rta, self.message = rta, message

    def request(self, report, period, zip_password, email, *, options=None) -> RequestResult:
        raise LiveAdapterNotEnabled(self.message)


def effective_mode() -> str:
    """mock | live | off, after the production rule (mock is refused in prod)."""
    mode = mailback_settings.mode
    if mode == "mock" and _env() == "prod":
        return "off"
    return mode


def get_adapter(rta: str) -> MailbackAdapter:
    rta = rta.upper()
    if rta not in ("CAMS", "KFINTECH"):
        raise ValueError(f"Unknown registrar {rta!r}")
    mode = mailback_settings.mode
    if mode == "live":
        permission = mailback_settings.live_permission.strip() or None
        return CamsLive(permission) if rta == "CAMS" else KfintechLive(permission)
    if mode == "mock":
        return MockMailback(rta) if _env() != "prod" else Refused(rta, PROD_MOCK_MESSAGE)
    return Refused(rta, OFF_MESSAGE)


__all__ = [
    "CamsLive", "KfintechLive", "LiveAdapterNotEnabled", "MailbackAdapter", "MailbackError", "MailbackSettings",
    "MockMailback", "Period", "RequestResult", "effective_mode", "get_adapter", "mailback_settings",
]
