"""LIVE STUB: CAMS mailback requests. NOT ENABLED. Every call raises LiveAdapterNotEnabled.

CAMS offers no official API for distributor mailback requests. Requests are made on the CAMS
distributor portal (MFDS / "Mailback services"), which is protected by a captcha. This platform must
never bypass, solve or outsource a captcha, and must never scrape the portal.

The supported route is the registrar's own scheduled mailback: the agent sets up "Schedule this job"
on the CAMS portal once (WBR2 with Exclude TICOB, WBR9, WBR49, WBR77; DBF; rolling business days)
and the files arrive by email in the firm's inbound mailbox (RTA level 2).

This adapter may be built out and enabled only when CAMS has given written permission for automated
requests, that permission is recorded by the platform owner (MAILBACK_LIVE_PERMISSION) and
MAILBACK_MODE=live. Until then it stays a stub.
"""

from __future__ import annotations

from .base import LiveAdapterNotEnabled, MailbackAdapter, Period, RequestResult

NOT_ENABLED = ("Live CAMS mailback requests are not enabled. CAMS has no official API for them, and the "
               "portal's captcha is never bypassed. Set up a scheduled mailback on the CAMS portal instead; "
               "the files then arrive in your inbound mailbox.")


class CamsLive(MailbackAdapter):
    """Stub. Raises LiveAdapterNotEnabled on every request, with or without recorded permission:
    no live implementation exists."""

    rta = "CAMS"
    name = "CAMS (live, not enabled)"
    simulated = False

    def __init__(self, permission: str | None = None):
        self.permission = permission

    def request(self, report: str, period: Period, zip_password: str, email: str, *,
                options: dict | None = None) -> RequestResult:
        raise LiveAdapterNotEnabled(NOT_ENABLED)
