"""The branded email every firm sends: its name and colour on top, the message, its contact
details and (for marketing mail) an unsubscribe link at the foot.

    html, text = render_text_email(firm, subject, body_text, category="marketing")
    html, text = wrap_html(firm, subject, content_html, text_version, category="transactional")

The unsubscribe link is written as UNSUBSCRIBE_MARK; `services.mailer` puts each
recipient's own link in its place when the email is sent.
"""

from __future__ import annotations

import html as _html
import re
from functools import lru_cache
from pathlib import Path
from string import Template

UNSUBSCRIBE_MARK = "%%UNSUBSCRIBE_URL%%"
DEFAULT_BRAND = "#0f766e"
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
URL = re.compile(r"(https?://[^\s<>\"']+)")


@lru_cache
def _base() -> Template:
    return Template((Path(__file__).parent / "base.html").read_text(encoding="utf-8"))


def esc(value: str | None) -> str:
    return _html.escape(value or "", quote=True)


def text_to_html(text: str) -> str:
    """Plain text typed in the office as email HTML: paragraphs on blank lines, line breaks kept,
    web addresses made into links. Everything is escaped first."""
    paragraphs = [p for p in re.split(r"\n\s*\n", (text or "").replace("\r\n", "\n").strip()) if p.strip()]
    out = []
    for p in paragraphs:
        body = esc(p.strip())
        body = URL.sub(lambda m: f'<a href="{m.group(1)}" style="color:inherit;">{m.group(1)}</a>', body)
        out.append(f'<p style="margin:0 0 14px;">{body.replace(chr(10), "<br>")}</p>')
    return "\n".join(out)


def _brand(firm) -> str:
    color = getattr(firm, "brand_color", None) or DEFAULT_BRAND
    return color if HEX.match(color) else DEFAULT_BRAND


def _contact_lines(firm) -> list[str]:
    if firm is None:
        return []
    return [x for x in (getattr(firm, "address", None), getattr(firm, "phone", None), getattr(firm, "contact_email", None)) if x]


def wrap_html(firm, subject: str, content_html: str, text: str, *, category: str = "transactional",
              preheader: str = "", platform_name: str = "MFD Office") -> tuple[str, str]:
    """The base template around `content_html` (already safe HTML), and the text version with the same footer."""
    name = getattr(firm, "name", None) or platform_name
    tagline = getattr(firm, "tagline", None)
    contact = _contact_lines(firm)
    marketing = category == "marketing"
    reason = (f"You are getting this email because you are a client of {name}." if firm is not None
              else f"This email was sent by {name}.")
    html = _base().substitute(
        title=esc(subject),
        preheader=esc(preheader),
        brand=_brand(firm),
        firm_name=esc(name),
        tagline_block=(f'<div style="font-size:13px;color:#ffffff;opacity:.85;margin-top:2px;">{esc(tagline)}</div>'
                       if tagline else ""),
        content=content_html,
        contact_block=(f'<p style="margin:0;">{"<br>".join(esc(x) for x in contact)}</p>' if contact else ""),
        reason=esc(reason),
        unsubscribe_block=(
            f'<p style="margin:8px 0 0;">Do not want these emails? <a href="{UNSUBSCRIBE_MARK}" '
            f'style="color:#6b7280;">Unsubscribe</a>. Statements and account emails will still reach you.</p>'
            if marketing else ""
        ),
    )
    foot = ["", "--", name, *contact, reason]
    if marketing:
        foot.append(f"Unsubscribe: {UNSUBSCRIBE_MARK}")
    return html, (text or "").rstrip() + "\n" + "\n".join(foot) + "\n"


def render_text_email(firm, subject: str, body_text: str, *, category: str = "transactional") -> tuple[str, str]:
    """A message typed as plain text (greetings, reminders, campaigns) as branded HTML plus text."""
    first_line = next((line.strip() for line in (body_text or "").splitlines() if line.strip()), "")
    return wrap_html(firm, subject, text_to_html(body_text), body_text, category=category, preheader=first_line[:120])
