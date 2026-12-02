"""LIVE STUB: KFintech DSS report requests. NOT ENABLED. Every call raises LiveAdapterNotEnabled.

KFintech offers no official API for distributor report requests. Reports are requested on the
KFintech distributor portal (DSS / "MF Distributor Services"), which is protected by a captcha. This
platform must never bypass, solve or outsource a captcha, and must never scrape the portal.

The supported route is the registrar's own subscription: the agent sets up DSS "Subscription
Services" once (MFSD201/307, MFSD211/311, MFSD243/313, MFSD205) and the files arrive by email in the
firm's inbound mailbox (RTA level 2).

This adapter may be built out and enabled only when KFintech has given written permission for
automated requests, that permission is recorded by the platform owner (MAILBACK_LIVE_PERMISSION) and
MAILBACK_MODE=live. Until then it stays a stub.
"""

from __future__ import annotations

from .base import LiveAdapterNotEnabled, MailbackAdapter, Period, RequestResult

NOT_ENABLED = ("Live KFintech report requests are not enabled. KFintech has no official API for them, and "
               "the portal's captcha is never bypassed. Set up DSS Subscription Services on the KFintech "
               "portal instead; the files then arrive in your inbound mailbox.")


class KfintechLive(MailbackAdapter):
    """Stub. Raises LiveAdapterNotEnabled on every request, with or without recorded permission:
    no live implementation exists."""

    rta = "KFINTECH"
    name = "KFintech (live, not enabled)"
    simulated = False

    def __init__(self, permission: str | None = None):
        self.permission = permission

    def request(self, report: str, period: Period, zip_password: str, email: str, *,
                options: dict | None = None) -> RequestResult:
        raise LiveAdapterNotEnabled(NOT_ENABLED)
