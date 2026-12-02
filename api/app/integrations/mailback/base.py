"""The interface every mailback adapter has, and what it hands back.

    adapter = get_adapter("CAMS")
    result = adapter.request("WBR2", Period(date(2026, 11, 26), date(2026, 11, 28)), zip_password, email)
    result.reference, result.status        # "SIM-CAMS-…", "accepted"

An adapter only *asks* a registrar to mail a report to the agent's registered email. The file itself
comes back later by email, through the firm's inbound mailbox (RTA level 2) or an upload, and is
matched to the request by report code and period (services/mailback_schedule.match_arrivals).

Adapters never log or return the email or the zip password they are given.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


class MailbackError(Exception):
    """The registrar (or the mock) refused the request; the message is safe to show."""


class LiveAdapterNotEnabled(MailbackError):
    """Live requests to a registrar are not switched on (and no live adapter is built)."""


@dataclass(frozen=True)
class Period:
    start: date
    end: date

    def __post_init__(self):
        if self.end < self.start:
            raise ValueError("A period cannot end before it starts")

    def label(self) -> str:
        return f"{self.start:%d %b %Y} to {self.end:%d %b %Y}"


@dataclass
class RequestResult:
    reference: str
    status: str  # "accepted" (the registrar took the request) | "refused"
    simulated: bool = False
    message: str | None = None
    options: dict = field(default_factory=dict)  # what was asked for besides the report (exclude TICOB …)


class MailbackAdapter:
    """One registrar's mailback service. Subclasses implement `request`."""

    rta: str = ""
    name: str = ""
    simulated: bool = False

    def request(self, report: str, period: Period, zip_password: str, email: str, *,
                options: dict | None = None) -> RequestResult:
        raise NotImplementedError
