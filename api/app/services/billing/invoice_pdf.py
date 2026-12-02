"""The PDF of a GST tax invoice or credit note: one A4 page, drawn with the PDF standard fonts.

No PDF library is needed: the page is a handful of text and line operators written straight into
a PDF content stream (Helvetica and Helvetica-Bold, WinAnsi encoding, which every PDF reader has).
The standard fonts have no rupee sign, so amounts read "Rs." here; the words line spells them out.

    from app.services.billing.invoice_pdf import render
    pdf_bytes = render(gst.document(invoice))     # the dict gst.document() builds

The layout: the supplier top left and the document title, number and date top right; the buyer
("Bill to") and the place of supply; one line for the subscription with its SAC and period; the
tax summary (CGST + SGST within a state, IGST across states); the amount in words; and the
signature block ("For <supplier>", Authorised signatory) bottom right.
"""

from __future__ import annotations

import zlib
from datetime import datetime

PAGE_W, PAGE_H = 595.28, 841.89  # A4 in points
MARGIN = 48

# Advance widths (per 1000 units of the font size) of the printable ASCII characters, 32 to 126,
# from the Adobe metrics of the two standard fonts. Anything else is measured as 556.
_HELV = [
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
]
_HELV_BOLD = [
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
    975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
    333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584,
]


def _clean(text: str) -> str:
    """Characters the WinAnsi standard fonts can show; the rupee sign becomes "Rs."."""
    text = str(text or "").replace("₹", "Rs.").replace("–", "-").replace("—", "-")
    return text.encode("cp1252", "replace").decode("cp1252")


def width(text: str, size: float, bold: bool = False) -> float:
    table = _HELV_BOLD if bold else _HELV
    total = 0
    for ch in _clean(text):
        code = ord(ch)
        total += table[code - 32] if 32 <= code <= 126 else 556
    return total * size / 1000


def wrap(text: str, size: float, max_width: float, bold: bool = False) -> list[str]:
    """Lines of `text` (its own line breaks kept) that each fit in `max_width`."""
    out: list[str] = []
    for para in str(text or "").splitlines() or [""]:
        line = ""
        for word in para.split():
            trial = f"{line} {word}".strip()
            if line and width(trial, size, bold) > max_width:
                out.append(line)
                line = word
            else:
                line = trial
        out.append(line)
    return [line for line in out if line.strip()] or [""]


def _esc(text: str) -> bytes:
    raw = _clean(text).encode("cp1252", "replace")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


class Page:
    """Drawing operators for one page, in points from the top-left corner."""

    def __init__(self) -> None:
        self.ops: list[bytes] = []

    def text(self, x: float, y: float, s: str, size: float = 9.5, *, bold: bool = False, align: str = "left",
             grey: bool = False) -> None:
        if align == "right":
            x -= width(s, size, bold)
        elif align == "center":
            x -= width(s, size, bold) / 2
        colour = b"0.42 g" if grey else b"0.1 g"
        font = b"/F2" if bold else b"/F1"
        self.ops.append(b"BT %s %s %.2f Tf %.2f %.2f Td (%s) Tj ET" % (colour, font, size, x, PAGE_H - y, _esc(s)))

    def lines(self, x: float, y: float, rows: list[str], size: float = 9.5, *, bold: bool = False,
              leading: float | None = None, grey: bool = False) -> float:
        """Draw `rows` downward from y; returns the y below the last one."""
        leading = leading or size * 1.35
        for row in rows:
            self.text(x, y, row, size, bold=bold, grey=grey)
            y += leading
        return y

    def rule(self, x1: float, y: float, x2: float, weight: float = 0.6, grey: float = 0.75) -> None:
        self.ops.append(b"%.2f G %.2f w %.2f %.2f m %.2f %.2f l S" % (grey, weight, x1, PAGE_H - y, x2, PAGE_H - y))

    def band(self, x: float, y: float, w: float, h: float, grey: float = 0.94) -> None:
        """A filled rectangle whose top edge is at y."""
        self.ops.append(b"%.2f g %.2f %.2f %.2f %.2f re f" % (grey, x, PAGE_H - y - h, w, h))

    def stream(self) -> bytes:
        return b"\n".join(self.ops)


def _pdf(content: bytes, title: str, created: datetime | None) -> bytes:
    """A one-page PDF around a content stream."""
    body = zlib.compress(content)
    when = (created or datetime(2000, 1, 1)).strftime("D:%Y%m%d%H%M%S")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> "
        b"/Contents 6 0 R >>" % (PAGE_W, PAGE_H),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(body) + body + b"\nendstream",
        b"<< /Title (%s) /Producer (MFD Office) /CreationDate (%s) >>" % (_esc(title), when.encode()),
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, len(objects), xref)
    return bytes(out)


def _money(paise: int) -> str:
    """12,34,567.89 (Indian grouping), no sign."""
    rupees, p = divmod(abs(int(paise)), 100)
    s = str(rupees)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups) + "," + tail
    return f"{s}.{p:02d}"


def render(doc: dict) -> bytes:
    """The PDF for one document (the dict from gst.document)."""
    page = Page()
    left, right = MARGIN, PAGE_W - MARGIN
    mid = PAGE_W / 2 + 10
    credit = doc["kind"] == "credit_note"
    sup, buyer = doc["supplier"], doc["buyer"]

    # header: the title on the right, the supplier on the left
    title = "CREDIT NOTE" if credit else "TAX INVOICE"
    if doc.get("practice"):
        title = "TEST CREDIT NOTE" if credit else "TEST INVOICE"
    page.text(right, 64, title, 17, bold=True, align="right")
    page.text(right, 80, "Original for recipient", 8, align="right", grey=True)
    y = page.lines(left, 60, wrap(sup["name"], 13, mid - left - 20, bold=True), 13, bold=True)
    y = page.lines(left, y + 1, wrap(sup["address"] or "", 9, mid - left - 20), 9, grey=True)
    sup_lines = [f"GSTIN: {sup['gstin'] or 'not set'}", f"State: {sup['state']} (code {sup['state_code']})"]
    if sup.get("email"):
        sup_lines.append(sup["email"])
    y = page.lines(left, y + 2, sup_lines, 9)

    # the document's facts on the right
    facts = [("Credit note no." if credit else "Invoice no.", doc["number"]), ("Date", doc["date_text"]),
             ("Place of supply", f"{doc['place_of_supply_name']} ({doc['place_of_supply']})"),
             ("Reverse charge", "No")]
    if credit and doc.get("original"):
        facts.append(("Against invoice", f"{doc['original']['number']} of {doc['original']['date_text']}"))
    fy = 104
    for label, value in facts:
        page.text(mid + 40, fy, label, 9, grey=True)
        page.text(right, fy, value, 9, bold=True, align="right")
        fy += 14
    y = max(y, fy) + 10
    page.rule(left, y, right)

    # bill to
    y += 18
    page.text(left, y, "Bill to", 8.5, bold=True, grey=True)
    y = page.lines(left, y + 14, wrap(buyer["name"], 11, right - left, bold=True), 11, bold=True)
    if buyer.get("address"):
        y = page.lines(left, y, wrap(buyer["address"], 9, mid - left), 9, grey=True)
    buyer_lines = [f"GSTIN: {buyer['gstin']}" if buyer.get("gstin") else "GSTIN: unregistered"]
    if buyer.get("state"):
        buyer_lines.append(f"State: {buyer['state']} (code {buyer['state_code']})")
    y = page.lines(left, y + 2, buyer_lines, 9) + 10

    # the line item
    page.band(left, y, right - left, 20)
    cols = (left + 8, left + 28, right - 150, right - 8)
    page.text(cols[0], y + 13.5, "#", 8.5, bold=True)
    page.text(cols[1], y + 13.5, "Description", 8.5, bold=True)
    page.text(cols[2], y + 13.5, "SAC", 8.5, bold=True)
    page.text(cols[3], y + 13.5, "Taxable value (Rs.)", 8.5, bold=True, align="right")
    y += 34
    page.text(cols[0], y, "1", 9.5)
    desc = wrap(doc["description"], 9.5, cols[2] - cols[1] - 12)
    if doc.get("period_text"):
        desc.append(f"Period: {doc['period_text']}")
    if credit and doc.get("reason"):
        desc.extend(wrap(f"Reason: {doc['reason']}", 9, cols[2] - cols[1] - 12))
    page.text(cols[2], y, doc["sac"], 9.5)
    page.text(cols[3], y, _money(doc["taxable_paise"]), 9.5, align="right")
    y = page.lines(cols[1], y, desc[:1], 9.5)
    y = page.lines(cols[1], y, desc[1:], 8.5, grey=True) + 6
    page.rule(left, y, right)

    # tax summary
    y += 18
    rate = doc["rate_percent"]
    rows = [("Taxable value", doc["taxable_paise"])]
    if doc["igst_paise"]:
        rows.append((f"IGST @ {rate}%", doc["igst_paise"]))
    else:
        half = f"{rate / 2:g}"
        rows += [(f"CGST @ {half}%", doc["cgst_paise"]), (f"SGST @ {half}%", doc["sgst_paise"])]
    for label, paise in rows:
        page.text(right - 190, y, label, 9.5, grey=True)
        page.text(right - 8, y, _money(paise), 9.5, align="right")
        y += 16
    page.rule(right - 196, y - 6, right, 0.8, 0.5)
    y += 10
    page.text(right - 190, y, "Total credited (Rs.)" if credit else "Total (Rs.)", 11, bold=True)
    page.text(right - 8, y, _money(doc["total_paise"]), 11, bold=True, align="right")
    y += 26
    page.text(left, y, "Amount in words", 8.5, bold=True, grey=True)
    y = page.lines(left, y + 14, wrap(doc["amount_words"], 9.5, right - left), 9.5) + 6
    if doc.get("payment_ref"):
        y = page.lines(left, y, [doc["payment_ref"]], 8.5, grey=True)
    if doc.get("practice"):
        y += 8
        page.band(left, y, right - left, 30, 0.9)
        page.text(left + 10, y + 13, "Test payment: this is not a tax invoice.", 8.5, bold=True)
        page.text(left + 10, y + 24, doc.get("practice_note") or "No GST is charged or claimed on it.", 8.5, grey=True)

    # signature block
    sy = PAGE_H - 170
    page.text(right, sy, f"For {sup['name']}", 9.5, bold=True, align="right")
    page.rule(right - 170, sy + 52, right, 0.6, 0.4)
    page.text(right, sy + 66, sup.get("signatory") or "Authorised signatory", 9, align="right")
    page.text(left, sy + 66, "This is a computer-generated document.", 8, grey=True)

    # foot
    page.rule(left, PAGE_H - 70, right)
    page.text(left, PAGE_H - 54, doc.get("footer") or "", 7.5, grey=True)
    name = ("Test credit note" if credit else "Test invoice") if doc.get("practice") else ("Credit note" if credit else "Tax invoice")
    return _pdf(page.stream(), f"{name} {doc['number']}", doc.get("created"))
