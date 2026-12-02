"""Click-to-chat sharing: a wa.me link with the text typed in, and a secret link to a report.

    link, token = create_link(db, firm, client, kind="portfolio", created_by=user.id)
    url = link_url(token)            # https://<web origin>/api/public/wa/<token>
    wa_me_url(number, text + "\n" + url)

The token is 32 random bytes; only its SHA-256 is stored, so the table alone opens nothing. A link
works for WHATSAPP_LINK_DAYS days (7 by default), can be revoked from Engage → WhatsApp, and counts how
often it was opened. The page it opens is a plain, printable statement of the funds the client holds
through the firm (or the document from their vault), with no script, not indexed and not cached.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, date, datetime, timedelta
from html import escape
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..model_parts.whatsapp import WhatsAppShareLink
from .whatsapp import whatsapp_settings

if TYPE_CHECKING:
    from ..models import Client, Firm

PUBLIC_PATH = "/api/public/wa/"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def link_url(token: str) -> str:
    return f"{settings.web_origin.rstrip('/')}{PUBLIC_PATH}{token}"


def create_link(db: Session, firm: Firm, client: Client, *, kind: str, document_id: int | None = None,
                created_by: int | None = None, days: int | None = None) -> tuple[WhatsAppShareLink, str]:
    token = secrets.token_urlsafe(32)
    days = days or whatsapp_settings.link_days
    row = WhatsAppShareLink(firm_id=firm.id, client_id=client.id, kind=kind, document_id=document_id,
                            token_hash=token_hash(token), created_by=created_by,
                            expires_at=datetime.now(UTC) + timedelta(days=max(1, min(days, 90))))
    db.add(row)
    db.flush()
    return row, token


def find_link(db: Session, token: str) -> WhatsAppShareLink | None:
    if not token or len(token) > 100:
        return None
    return db.scalar(select(WhatsAppShareLink).where(WhatsAppShareLink.token_hash == token_hash(token)))


def link_state(row: WhatsAppShareLink, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    if row.revoked_at is not None:
        return "revoked"
    return "expired" if row.expires_at <= now else "active"


# ---------------------------------------------------------------- the pages a link opens

STYLE = """
:root{color-scheme:light dark;--ink:#16202a;--muted:#5b6672;--line:#e3e7eb;--band:#f4f6f8;--brand:%(brand)s;--bg:#fff}
@media (prefers-color-scheme:dark){:root{--ink:#e8edf2;--muted:#9aa6b2;--line:#2a333c;--band:#1b2229;--bg:#11161b}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:860px;margin:0 auto;padding:24px 16px 48px}
header{border-bottom:3px solid var(--brand);padding-bottom:12px;margin-bottom:20px}
h1{font-size:20px;margin:0}h2{font-size:16px;margin:24px 0 8px}.muted{color:var(--muted);font-size:13px}
.figs{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:16px 0}
.fig{background:var(--band);border-radius:12px;padding:12px}.fig b{display:block;font-size:18px}
table{width:100%%;border-collapse:collapse;font-size:13px}th{text-align:left;color:var(--muted);font-weight:600;background:var(--band)}
th,td{padding:8px 6px;vertical-align:top}td.n,th.n{text-align:right;white-space:nowrap}tbody tr:nth-child(even){background:var(--band)}
.gain{color:#0f8a5f}.loss{color:#c0392b}footer{margin-top:28px;color:var(--muted);font-size:12px}
@media print{body{background:#fff;color:#000}}
"""


def _page(title: str, brand: str, body: str) -> str:
    colour = brand if brand.startswith("#") and len(brand) in (4, 7, 9) and all(c in "#0123456789abcdefABCDEF" for c in brand) else "#0f766e"
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><meta name=\"robots\" content=\"noindex,nofollow\">"
            f"<title>{escape(title)}</title><style>{STYLE % {'brand': colour}}</style></head><body><main>{body}</main></body></html>")


def rupees(x) -> str:
    from ..services.engage import rupees as fmt

    return fmt(x)


def message_page(firm_name: str | None, title: str, text: str, brand: str = "#0f766e") -> str:
    who = f"<p class=\"muted\">{escape(firm_name)}</p>" if firm_name else ""
    return _page(title, brand, f"<header>{who}<h1>{escape(title)}</h1></header><p>{escape(text)}</p>")


def statement_page(db: Session, row: WhatsAppShareLink) -> str:
    """The funds the client holds through the firm, valued today."""
    from ..deps import Scope
    from ..models import Client, Firm
    from ..services.portfolio import build_book

    firm, client = db.get(Firm, row.firm_id), db.get(Client, row.client_id)
    book = build_book(db, Scope(row.firm_id, [row.client_id], None, held="agent"))
    held = sorted(book.open, key=lambda h: h.value, reverse=True)
    value = sum((h.value for h in held), 0)
    cost = sum((h.cost for h in held), 0)
    gain = value - cost
    xirr = book.xirr(held) if held else None
    lines = []
    for h in held:
        s, folio = book.schemes[h.scheme_id], book.folios[h.folio_id]
        g = h.gain
        lines.append(
            f"<tr><td>{escape(s.name)}<div class=\"muted\">Folio ••{escape(folio.folio_no[-4:])}</div></td>"
            f"<td class=\"n\">{float(h.units):,.3f}</td><td class=\"n\">{float(h.nav):,.4f}"
            f"<div class=\"muted\">{h.nav_date.strftime('%d %b %Y') if h.nav_date else ''}</div></td>"
            f"<td class=\"n\">{rupees(h.cost)}</td><td class=\"n\">{rupees(h.value)}</td>"
            f"<td class=\"n {'gain' if g >= 0 else 'loss'}\">{rupees(g)}</td></tr>")
    table = ("<table><thead><tr><th>Fund</th><th class=\"n\">Units</th><th class=\"n\">NAV</th><th class=\"n\">Invested</th>"
             "<th class=\"n\">Value</th><th class=\"n\">Gain</th></tr></thead><tbody>" + "".join(lines) + "</tbody></table>"
             if lines else "<p>No funds are held through us right now.</p>")
    note = "<p class=\"muted\">Some values use an older NAV because the latest one was not available.</p>" if book.provisional else ""
    figs = (f"<div class=\"figs\"><div class=\"fig\"><span class=\"muted\">Current value</span><b>{rupees(value)}</b></div>"
            f"<div class=\"fig\"><span class=\"muted\">Invested</span><b>{rupees(cost)}</b></div>"
            f"<div class=\"fig\"><span class=\"muted\">Gain</span><b class=\"{'gain' if gain >= 0 else 'loss'}\">{rupees(gain)}</b></div>"
            + (f"<div class=\"fig\"><span class=\"muted\">Annual return (XIRR)</span><b>{xirr:.2f}%</b></div>" if xirr is not None else "")
            + "</div>")
    body = (f"<header><p class=\"muted\">{escape(firm.name)}</p><h1>Portfolio statement for {escape(client.name)}</h1>"
            f"<p class=\"muted\">Mutual funds held through {escape(firm.name)}, valued on {date.today().strftime('%d %b %Y')}</p></header>"
            f"{figs}<h2>Funds</h2>{table}{note}"
            f"<footer>Shared by {escape(firm.name)} on WhatsApp. This link stops working on "
            f"{row.expires_at.astimezone(UTC).strftime('%d %b %Y')}. Mutual fund investments are subject to market risks; "
            "past returns do not promise future returns. Values are worked out from the transactions on record and the "
            "published NAVs; your account statement from the registrar is the final record.</footer>")
    return _page(f"Portfolio statement – {client.name}", firm.brand_color or "#0f766e", body)
