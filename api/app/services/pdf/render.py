"""A branded statement page, drawn with fpdf2 (pure Python, no system libraries, so the Docker image needs
nothing new).

    pdf = StatementPdf(brand, "Valuation statement", "As on 30 Nov 2026", "Aarav Mehta · PAN XXXXX1000X")
    pdf.facts([("Current value", inr(1234567)), ("Gain", inr(34567))])
    pdf.heading("Holdings")
    pdf.grid([Col("Scheme", 3), Col("Value", 1, "R")], rows, totals=[...])
    body = pdf.finish(password="ABCDE1234F")   # AES-256; opens only with the PAN

Every page carries the firm's logo, name and colour at the top and its name, ARN and page number at the
foot; the disclaimer closes the last page. The built-in Helvetica covers Latin-1 only, so text goes
through `clean()` and money is written "Rs 12,34,567" (Indian grouping).
"""

from __future__ import annotations

import io
import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fpdf import FPDF, FontFace
from fpdf.enums import AccessPermission, EncryptionMethod, TableCellFillMode, XPos, YPos

log = logging.getLogger("app.pdf")

DEFAULT_COLOUR = (15, 118, 110)  # the platform's teal (#0f766e), as in the email template
HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")
INK = (31, 41, 55)
MUTED = (107, 114, 128)
ZEBRA = (244, 246, 246)
GAIN = (21, 128, 61)
LOSS = (185, 28, 28)
METHODS = {"aes256": EncryptionMethod.AES_256, "aes128": EncryptionMethod.AES_128, "rc4": EncryptionMethod.RC4}
# what Latin-1 Helvetica cannot draw, in words it can
SUBSTITUTES = {
    "\u20b9": "Rs ", "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"',
    "\u201d": '"', "\u2026": "...", "\u2022": "-", "\u2265": ">=", "\u2264": "<=", "\u2192": "->", "\u00a0": " ",
    "\u200b": "", "\u2009": " ", "\u202f": " ", "\u20ac": "EUR ",
}


def clean(text: Any) -> str:
    """Any value as text Helvetica can draw (Latin-1); what it cannot is replaced, never an error."""
    s = "" if text is None else str(text)
    for k, v in SUBSTITUTES.items():
        if k in s:
            s = s.replace(k, v)
    return s.encode("latin-1", "replace").decode("latin-1")


def hex_rgb(value: str | None) -> tuple[int, int, int]:
    found = HEX.match((value or "").strip())
    if not found:
        return DEFAULT_COLOUR
    h = found.group(1)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _group_indian(whole: int) -> str:
    s = str(whole)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts) + "," + tail


def inr(x: Any, places: int = 0) -> str:
    """12345678.9 → "Rs 1,23,45,679"; None → "-"."""
    if x is None:
        return "-"
    d = Decimal(str(x)).quantize(Decimal(1) if places == 0 else Decimal(10) ** -places)
    sign = "-" if d < 0 else ""
    whole, _, frac = f"{abs(d):f}".partition(".")
    return f"{sign}Rs {_group_indian(int(whole))}" + (f".{frac}" if places else "")


def num(x: Any, places: int = 2) -> str:
    if x is None:
        return "-"
    d = Decimal(str(x)).quantize(Decimal(10) ** -places)
    whole, _, frac = f"{abs(d):f}".partition(".")
    return ("-" if d < 0 else "") + _group_indian(int(whole)) + (f".{frac}" if places else "")


def pct(x: Any, places: int = 2) -> str:
    return "-" if x is None else f"{float(x):.{places}f}%"


def day(d: Any) -> str:
    """date or ISO string → "30 Nov 2026"."""
    if d is None or d == "":
        return "-"
    if isinstance(d, str):
        try:
            d = date.fromisoformat(d[:10])
        except ValueError:
            return d
    if isinstance(d, datetime):
        d = d.date()
    return d.strftime("%d %b %Y")


@dataclass
class Brand:
    firm_name: str
    colour: tuple[int, int, int] = DEFAULT_COLOUR
    logo: bytes | None = None
    tagline: str | None = None
    arn: str | None = None  # "ARN-12345"
    euin: str | None = None
    contact: list[str] = field(default_factory=list)
    disclaimer: str = ""


@dataclass
class Col:
    label: str
    width: float = 1.0  # share of the page width
    align: str = "L"  # L | R | C


class StatementPdf(FPDF):
    def __init__(self, brand: Brand, title: str, subtitle: str = "", for_line: str = ""):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.brand = brand
        self.doc_title = clean(title)
        self.subtitle = clean(subtitle)
        self.for_line = clean(for_line)
        self.logo_drawn = False
        self.set_margins(14, 14, 14)
        self.set_auto_page_break(True, margin=18)
        self.set_title(self.doc_title)
        self.set_author(clean(brand.firm_name))
        self.set_creator(clean(brand.firm_name))
        self.set_subject(self.subtitle or self.doc_title)
        self.add_page()

    # ------------------------------------------------------------ page furniture

    def header(self) -> None:
        b = self.brand
        top = 10
        x = self.l_margin
        if b.logo:
            try:
                info = self.image(io.BytesIO(b.logo), x=x, y=top, h=13)
                x += float(getattr(info, "rendered_width", 13) or 13) + 4
                self.logo_drawn = True
            except Exception:  # a logo that cannot be read must not stop the statement
                log.warning("pdf: the firm's logo could not be drawn", exc_info=True)
                b.logo = None
        self.set_xy(x, top)
        self.set_text_color(*b.colour)
        self.set_font("helvetica", "B", 14)
        self.cell(95 - (x - self.l_margin), 6.5, clean(b.firm_name), new_x=XPos.LEFT, new_y=YPos.NEXT)
        self.set_text_color(*MUTED)
        self.set_font("helvetica", "", 7.5)
        line = " · ".join(x for x in (b.arn and f"{b.arn}" + (f" · EUIN {b.euin}" if b.euin else ""),
                                      b.tagline) if x)
        if line:
            self.cell(95, 4, clean(line), new_x=XPos.LEFT, new_y=YPos.NEXT)
        # the statement's own name, on the right
        self.set_xy(self.w - self.r_margin - 85, top)
        self.set_text_color(*INK)
        self.set_font("helvetica", "B", 12)
        self.cell(85, 6.5, self.doc_title, align="R", new_x=XPos.LEFT, new_y=YPos.NEXT)
        self.set_font("helvetica", "", 8)
        self.set_text_color(*MUTED)
        if self.subtitle:
            self.cell(85, 4, self.subtitle, align="R", new_x=XPos.LEFT, new_y=YPos.NEXT)
        if self.for_line:
            self.cell(85, 4, self.for_line, align="R", new_x=XPos.LEFT, new_y=YPos.NEXT)
        y = max(self.get_y(), top + 14) + 2
        self.set_draw_color(*b.colour)
        self.set_line_width(0.6)
        self.line(self.l_margin, y, self.w - self.r_margin, y)
        self.set_line_width(0.2)
        self.set_xy(self.l_margin, y + 4)
        self.set_text_color(*INK)

    def footer(self) -> None:
        b = self.brand
        self.set_y(-12)
        self.set_font("helvetica", "", 7)
        self.set_text_color(*MUTED)
        left = " · ".join(x for x in (b.firm_name, b.arn, *(b.contact[:2])) if x)
        self.cell(self.epw * 0.78, 4, clean(left)[:150], new_x=XPos.RIGHT, new_y=YPos.TOP)
        self.cell(self.epw * 0.22, 4, f"Page {self.page_no()} of {{nb}}", align="R")

    # ------------------------------------------------------------ content

    def heading(self, text: str, note: str = "") -> None:
        if self.get_y() > self.h - 40:
            self.add_page()
        self.ln(2)
        self.set_font("helvetica", "B", 10.5)
        self.set_text_color(*self.brand.colour)
        self.cell(0, 6, clean(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        if note:
            self.set_font("helvetica", "", 7.5)
            self.set_text_color(*MUTED)
            self.multi_cell(0, 3.8, clean(note), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_text_color(*INK)
        self.ln(1)

    def facts(self, items: Sequence[tuple[str, str]], per_row: int = 4) -> None:
        """Figures in boxes: label above, value below."""
        if not items:
            return
        gap = 3
        width = (self.epw - gap * (per_row - 1)) / per_row
        for start in range(0, len(items), per_row):
            if self.get_y() > self.h - 40:
                self.add_page()
            y = self.get_y()
            for i, (label, value) in enumerate(items[start:start + per_row]):
                x = self.l_margin + i * (width + gap)
                self.set_fill_color(*ZEBRA)
                self.rect(x, y, width, 14, style="F")
                self.set_fill_color(*self.brand.colour)
                self.rect(x, y, 0.9, 14, style="F")
                self.set_xy(x + 3, y + 2)
                self.set_font("helvetica", "", 7)
                self.set_text_color(*MUTED)
                self.cell(width - 4, 3.5, clean(label))
                self.set_xy(x + 3, y + 6.5)
                self.set_font("helvetica", "B", 10.5)
                self.set_text_color(*INK)
                self.cell(width - 4, 5.5, clean(value))
            self.set_xy(self.l_margin, y + 14 + gap)
        self.set_text_color(*INK)

    def para(self, text: str, small: bool = False, muted: bool = False) -> None:
        self.set_font("helvetica", "", 7.5 if small else 9)
        self.set_text_color(*(MUTED if muted else INK))
        self.multi_cell(0, 3.8 if small else 4.6, clean(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_text_color(*INK)

    def grid(self, cols: Sequence[Col], rows: Sequence[Sequence[Any]], totals: Sequence[Any] | None = None,
              empty: str = "Nothing to show.", size: float = 7.5) -> None:
        """A table that repeats its heading on each page, with banded rows and an optional bold totals row."""
        if not rows:
            self.para(empty, small=True, muted=True)
            self.ln(2)
            return
        self.set_font("helvetica", "", size)
        self.set_text_color(*INK)
        self.set_draw_color(220, 224, 224)
        self.set_fill_color(255, 255, 255)  # rows between the bands; a colour left over would fill them
        heading = FontFace(emphasis="BOLD", color=(255, 255, 255), fill_color=self.brand.colour)
        bold = FontFace(emphasis="BOLD", fill_color=(232, 236, 236))
        with self.table(
            col_widths=tuple(c.width for c in cols), text_align=tuple(c.align for c in cols), width=self.epw,
            line_height=size * 0.48, headings_style=heading, cell_fill_color=ZEBRA,
            cell_fill_mode=TableCellFillMode.ROWS, borders_layout="NONE", padding=(0.9, 1.3), v_align="MIDDLE",
        ) as t:
            head = t.row()
            for c in cols:
                head.cell(clean(c.label))
            for r in rows:
                row = t.row()
                for v in r:
                    row.cell(clean(v))
            if totals is not None:
                row = t.row()
                for v in totals:
                    row.cell(clean(v), style=bold)
        self.ln(3)

    def finish(self, password: str | None = None, method: str = "aes256") -> bytes:
        """The disclaimer, then the file. With a password the PDF opens only with it (and printing and copying
        stay allowed); the owner password is random, so nobody can lift the lock without the user password."""
        if self.brand.disclaimer:
            if self.get_y() > self.h - 45:
                self.add_page()
            self.ln(3)
            self.set_draw_color(220, 224, 224)
            self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
            self.ln(2)
            self.set_font("helvetica", "B", 7.5)
            self.set_text_color(*MUTED)
            self.cell(0, 4, "Important", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            self.para(self.brand.disclaimer, small=True, muted=True)
        self.para(f"Amounts are in Indian rupees. Prepared on {day(date.today())} by {self.brand.firm_name}.",
                  small=True, muted=True)
        if password:
            self.set_encryption(
                owner_password=secrets.token_urlsafe(24), user_password=password,
                encryption_method=METHODS.get(method, EncryptionMethod.AES_256),
                permissions=AccessPermission.PRINT_LOW_RES | AccessPermission.PRINT_HIGH_RES | AccessPermission.COPY
                | AccessPermission.COPY_FOR_ACCESSIBILITY,
            )
        return bytes(self.output())


def tone_word(x: Any) -> str:
    """A plain sign for gains in text: "+Rs 1,200" or "-Rs 300"."""
    if x is None:
        return "-"
    return ("+" if float(x) > 0 else "") + inr(x)
