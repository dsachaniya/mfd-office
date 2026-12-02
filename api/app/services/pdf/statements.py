"""The statements a firm can hand out as branded PDFs, filled from the reports the app already computes.

    pdf = build(db, firm, "valuation", scope, Window(as_on=date(2026, 11, 30)), password=client.pan)

No figure is worked out here: valuation and transactions read the /portfolio endpoints, capital gains, the
tax package, SIPs and net worth the /reports endpoints, and goal status the /goals rows (services/portfolio,
services/tax and tax_rules underneath). A statement for one client, a family or (office downloads only)
the whole firm takes the same `deps.Scope` those endpoints take, so it shows exactly what they show.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from fastapi import HTTPException
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...deps import Scope
from ...model_parts.report_schedules import StatementSettings
from ...models import TXN_IN, TXN_OUT, Arn, Client, Family, Firm
from .render import Brand, Col, StatementPdf, day, hex_rgb, inr, num, pct


def amt(x: Any, places: int = 0) -> str:
    """Rupees in a table cell: the column heading says Rs, so the cell carries the number only."""
    return num(x, places)

log = logging.getLogger("app.pdf")

DEFAULT_DISCLAIMER = (
    "Mutual fund investments are subject to market risks; read all scheme related documents carefully. "
    "This statement is prepared from the registrar data and the details on record with us and is for your "
    "information only: the fund house's or registrar's account statement prevails over it. Past performance "
    "does not guarantee future returns. Values use the latest NAV on record for the date shown."
)


class PdfSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="STATEMENTS_")

    # STATEMENTS_ENCRYPTION: how a PAN-locked PDF is encrypted: aes256 (default), aes128 or rc4 (old readers)
    encryption: str = "aes256"
    # STATEMENTS_MAX_RECIPIENTS: investors one schedule run emails at most (a segment can be large)
    max_recipients: int = 2000
    # STATEMENTS_MAX_TRANSACTIONS: rows a transaction statement lists at most
    max_transactions: int = 10000
    # STATEMENTS_MAX_CLIENTS: clients a downloaded transaction or capital gains statement may cover at most
    max_clients: int = 200


pdf_settings = PdfSettings()


class StatementError(ValueError):
    """The statement cannot be made as asked (no PAN to lock it with, a report that needs one client ...)."""


@dataclass(frozen=True)
class Kind:
    key: str
    label: str
    description: str
    period: str  # as_on | range | fy | now
    one_client: bool = False  # the tax package is one investor's return
    needs_subject: bool = False  # goals: a client or a family, never the whole firm


KINDS: dict[str, Kind] = {k.key: k for k in (
    Kind("valuation", "Valuation statement", "Every fund held on a date: units, cost, value, gain and XIRR.", "as_on"),
    Kind("transactions", "Transaction statement", "Every purchase, redemption, switch and dividend between two dates.",
         "range"),
    Kind("capital_gains", "Capital gains statement", "Gains on units sold in a financial year, short and long term.",
         "fy"),
    Kind("tax_package", "Tax package", "Schedule CG, Schedule 112A and unrealised gains, for one investor's return.",
         "fy", one_client=True),
    Kind("goals", "Goal status", "Each goal's cost, what is put aside, the projection and any shortfall.", "now",
         needs_subject=True),
    Kind("sips", "SIP statement", "Registered SIPs, STPs and SWPs with what has gone through so far.", "now"),
    Kind("net_worth", "Net worth statement", "Mutual funds by category, other assets and loans.", "now"),
)}


@dataclass
class Window:
    """The dates a statement covers. Unset means: today (as_on), the current financial year (fy)."""
    as_on: date | None = None
    start: date | None = None
    end: date | None = None
    fy: str | None = None


# ---------------------------------------------------------------- branding

def disclaimer_for(db: Session, firm_id: int) -> str:
    row = db.get(StatementSettings, firm_id)
    text = (row.disclaimer or "").strip() if row else ""
    return text or DEFAULT_DISCLAIMER


DATA_URL = re.compile(r"^data:image/(png|jpeg|jpg|webp);base64,([A-Za-z0-9+/=\s]+)$")


def logo_bytes(db: Session, firm: Firm) -> bytes | None:
    """The firm's logo: a stored file (/api/public/logos/<id>) or an older data: URL. None when it has none or
    it cannot be read."""
    value = (firm.logo or "").strip()
    if not value:
        return None
    try:
        found = DATA_URL.match(value)
        if found:
            return base64.b64decode(found.group(2))
        from ...integrations.filestore import read_bytes
        from ...model_parts.files import StoredFile
        from ..agent_admin import logo_file_id

        file_id = logo_file_id(value)
        stored = db.get(StoredFile, file_id) if file_id else None
        if stored is None or stored.firm_id != firm.id or stored.deleted_at is not None:
            return None
        return read_bytes(stored)
    except Exception:
        log.warning("pdf: firm %s logo could not be read", firm.id, exc_info=True)
        return None


def brand_for(db: Session, firm: Firm, arn_id: int | None = None) -> Brand:
    """The firm's name, colour, logo, ARN (the client's, else the primary one) and disclaimer."""
    q = select(Arn).where(Arn.firm_id == firm.id)
    arn = db.scalar(q.where(Arn.id == arn_id)) if arn_id else None
    arn = arn or db.scalar(q.order_by(Arn.is_primary.desc(), Arn.id).limit(1))
    return Brand(
        firm_name=firm.name, colour=hex_rgb(firm.brand_color), logo=logo_bytes(db, firm), tagline=firm.tagline,
        arn=arn.code if arn else None, euin=arn.euin if arn else None,
        contact=[x for x in (firm.phone, firm.contact_email) if x], disclaimer=disclaimer_for(db, firm.id),
    )


def mask(pan: str | None) -> str | None:
    """ABCDE1234F → XXXXX1234X, as the audit log shows it."""
    p = (pan or "").strip().upper()
    return f"XXXXX{p[5:9]}X" if len(p) == 10 else None


# ---------------------------------------------------------------- who a statement is for

def scope_clients(db: Session, scope: Scope) -> list[Client]:
    if scope.client_ids is None:
        return []
    return list(db.scalars(select(Client).where(Client.firm_id == scope.firm_id, Client.id.in_(scope.client_ids))
                           .order_by(Client.name)))


def subject_line(db: Session, scope: Scope, family_id: int | None = None) -> str:
    if scope.client_ids is None:
        return "All clients"
    clients = scope_clients(db, scope)
    if len(clients) == 1:
        c = clients[0]
        return c.name + (f" · PAN {mask(c.pan)}" if mask(c.pan) else "")
    family = db.get(Family, family_id) if family_id else None
    name = (family.name or "").strip() if family and family.firm_id == scope.firm_id else ""
    if not name.lower().endswith("family"):
        name = f"{name} family".strip().capitalize() if name else "Family"
    return f"{name} · {len(clients)} members"


def password_for(db: Session, scope: Scope) -> str:
    """The PAN that opens a locked statement: the client's, or for a family the family head's.
    StatementError when there is none to use."""
    clients = scope_clients(db, scope)
    if not clients:
        raise StatementError("Choose a client or a family to lock the PDF with a PAN")
    owner = clients[0] if len(clients) == 1 else next((c for c in clients if c.is_family_head), None)
    if owner is None:
        raise StatementError("This family has no head, so there is no PAN to lock the PDF with")
    pan = (owner.pan or "").strip().upper()
    if len(pan) != 10:
        raise StatementError(f"{owner.name} has no PAN on file, so the PDF cannot be locked with it")
    return pan


def filename(kind: str, label: str, when: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (label or "").lower()).strip("-")[:40] or "statement"
    return f"{kind.replace('_', '-')}-{slug}-{when}.pdf"


# ---------------------------------------------------------------- the statements

def _many(scope: Scope) -> bool:
    return scope.client_ids is None or len(scope.client_ids) > 1


def _held_note(scope: Scope) -> str:
    return {"all": "Every fund held, through us and elsewhere.", "agent": "Funds held through us only.",
            "external": "Funds held elsewhere only."}.get(scope.held, "")


def _valuation(db: Session, pdf: StatementPdf, scope: Scope, w: Window) -> None:
    from ...routers import portfolio as api

    s = api.summary(db, scope, w.as_on)
    rows = api.holdings(db, scope, w.as_on)
    pdf.facts([("Current value", inr(s["value"])), ("Cost of units held", inr(s["cost"])),
               ("Unrealised gain", inr(s["gain"]) + (f"  ({pct(s['abs_return'])})" if s["abs_return"] is not None else "")),
               ("XIRR", pct(s["xirr"]))])
    if s["by_category"]:
        pdf.heading("By category")
        total = s["value"] or 0
        pdf.grid([Col("Category", 3), Col("Value", 1.2, "R"), Col("Share", 0.8, "R")],
                 [[c["name"], amt(c["value"]), pct(c["value"] / total * 100 if total else None, 1)] for c in s["by_category"]])
    many = _many(scope)
    cols = ([Col("Investor", 1.4)] if many else []) + [
        Col("Scheme", 3.1), Col("Folio", 1.2), Col("Units", 1.2, "R"), Col("NAV", 1.2, "R"), Col("Cost", 1.15, "R"),
        Col("Value", 1.15, "R"), Col("Gain", 1.1, "R"), Col("XIRR", 0.8, "R")]
    table = [([r["client"] or ""] if many else []) + [
        r["scheme"], r["folio_no"], num(r["units"], 3), num(r["nav"], 4), amt(r["cost"]), amt(r["value"]),
        amt(r["gain"]), pct(r["xirr"])] for r in rows]
    totals = ([""] if many else []) + ["Total", "", "", "", amt(s["cost"]), amt(s["value"]), amt(s["gain"]), pct(s["xirr"])]
    pdf.heading("Holdings", _held_note(scope))
    pdf.grid(cols, table, totals, empty="No funds were held on this date.")
    if s.get("provisional"):
        pdf.para("Some funds are valued at the last NAV on record because the NAV for the date was not yet available.",
                 small=True, muted=True)


def _transactions(db: Session, pdf: StatementPdf, scope: Scope, w: Window) -> None:
    from ...routers import portfolio as api

    rows = api.transactions(db, scope, w.start, w.end, None, None, pdf_settings.max_transactions)
    rows = sorted(rows, key=lambda r: (r["date"], r["id"]))
    money_in = sum(r["amount"] or 0 for r in rows if r["type"] in TXN_IN)
    money_out = sum(r["amount"] or 0 for r in rows if r["type"] in TXN_OUT)
    pdf.facts([("Transactions", str(len(rows))), ("Bought (incl. switches in)", inr(money_in)),
               ("Sold (incl. switches out)", inr(money_out)), ("Net", inr(money_in - money_out))])
    many = _many(scope)
    cols = ([Col("Investor", 1.4)] if many else []) + [
        Col("Date", 1.1), Col("Scheme", 3.6), Col("Folio", 1.2), Col("Type", 1.2), Col("Amount", 1.3, "R"),
        Col("Units", 1.1, "R"), Col("NAV", 1, "R")]
    table = [([r["client"] or ""] if many else []) + [
        day(r["date"]), r["scheme"], r["folio_no"], r["type"].replace("_", " ").capitalize(), amt(r["amount"], 2),
        num(r["units"], 3), num(r["nav"], 4)] for r in rows]
    pdf.heading("Transactions", _held_note(scope))
    pdf.grid(cols, table, empty="No transactions in this period.")
    if len(rows) >= pdf_settings.max_transactions:
        pdf.para(f"Only the latest {pdf_settings.max_transactions} transactions are listed.", small=True, muted=True)


def _cg_lines(pdf: StatementPdf, cg: dict) -> None:
    pdf.heading("Schedule CG in short")
    pdf.grid([Col("Line", 4), Col("Rate", 0.8, "R"), Col("Sale value", 1.2, "R"), Col("Cost", 1.2, "R"),
              Col("Cost for tax", 1.2, "R"), Col("Taxable gain", 1.2, "R")],
             [[r["label"] + (f" ({'before' if r['period'] == 'before' else 'on or after'} 23 Jul 2024)" if r.get("period") else ""),
               r["rate"], amt(r["proceeds"]), amt(r["cost"]), amt(r["cost_for_tax"]), amt(r["taxable_gain"])]
              for r in cg["lines"]], empty="Nothing was sold in this year.")


def _unexplained(pdf: StatementPdf, gaps: list[dict], warnings: list[str], many: bool) -> list[str]:
    """Sales that took more units than the purchases on file explain: they are in no line above, so they get
    their own table. Returns the other warnings, for the notes at the foot."""
    if not gaps:
        return warnings
    cols = ([Col("Investor", 1.3)] if many else []) + [
        Col("Scheme", 3), Col("Folio", 1.1), Col("Sold", 1.05), Col("Units not explained", 1.2, "R"),
        Col("Sale value left out", 1.3, "R")]
    pdf.heading("Sales the history does not explain",
                "These units have no purchase on file, so no cost and no gain: they are not in Schedule CG or "
                "Schedule 112A. Add the missing purchase or work them out by hand before filing.")
    pdf.grid(cols, [([g["client"] or ""] if many else []) + [
        g["scheme"] or "", g["folio_no"] or "", day(g["date"]), num(g["units"], 3), amt(g["sale_value"])]
        for g in gaps])
    shown = {g["message"] for g in gaps}
    return [x for x in warnings if x not in shown]


def _capital_gains(db: Session, pdf: StatementPdf, scope: Scope, w: Window) -> None:
    from ...routers import reports as api
    from ...services import tax

    r = api.capital_gains(db, scope, w.fy)
    s, t = r["summary"], r["taxable"]
    pdf.facts([("Sale value", inr(s["proceeds"])), ("Cost", inr(s["cost"])), ("Gain", inr(s["gain"])),
               ("Taxable gain", inr(t["gain"])), ("Short term (taxable)", inr(t["short"])),
               ("Long term (taxable)", inr(t["long"])), ("112A exemption used", inr(r["schedule_cg"]["exemption_used"])),
               ("Lots sold", str(len(r["rows"])))])
    _cg_lines(pdf, r["schedule_cg"])
    many = _many(scope)
    cols = ([Col("Investor", 1.3)] if many else []) + [
        Col("Scheme", 3), Col("Bought", 1.05), Col("Sold", 1.05), Col("Units", 1, "R"), Col("Sale value", 1.15, "R"),
        Col("Cost for tax", 1.15, "R"), Col("Gain", 1.1, "R"), Col("Term", 0.7)]
    rows = sorted(r["rows"], key=lambda x: (x["sell_date"], x["scheme"]))
    table = [([x["client"] or ""] if many else []) + [
        x["scheme"], day(x["buy_date"]), day(x["sell_date"]), num(x["units"], 3), amt(x["proceeds"]),
        amt(x["cost_for_tax"]), amt(x["taxable_gain"]), "Long" if x["term"] == "long" else "Short"] for x in rows]
    pdf.heading("Lots sold", _held_note(scope))
    pdf.grid(cols, table, empty="Nothing was sold in this year.")
    for note in _unexplained(pdf, r.get("data_gaps") or [], r.get("warnings") or [], many):
        pdf.para(note, small=True, muted=True)
    pdf.para(tax.DISCLAIMER, small=True, muted=True)


def _tax_package(db: Session, pdf: StatementPdf, scope: Scope, w: Window) -> None:
    from ...routers import reports as api

    package, _, _ = api.tax_package_data(db, scope, w.fy)
    t, cg, u = package["realised"]["taxable"], package["schedule_cg"], package["unrealised"]
    pdf.facts([("Assessment year", package["assessment_year"]), ("Short term (taxable)", inr(t["short"])),
               ("Long term (taxable)", inr(t["long"])), ("112A exemption used", inr(cg["exemption_used"])),
               ("112A taxable", inr(cg["ltcg_112a_taxable"])), ("Unrealised gain", inr(u["gain"])),
               ("ELSS still locked", inr(u["elss_locked"]["value"])), ("Lots sold", str(package["realised"]["lots"]))])
    pdf.para(_held_note(scope), small=True, muted=True)
    _cg_lines(pdf, cg)
    pdf.heading("Schedule 112A", "Long-term gains on equity-oriented funds, ISIN by ISIN, as the return asks.")
    pdf.grid([Col("ISIN", 1.3), Col("Scheme", 3), Col("Units", 1, "R"), Col("Sale value", 1.2, "R"),
              Col("Cost", 1.2, "R"), Col("FMV 31 Jan 2018", 1.2, "R"), Col("Gain", 1.1, "R")],
             [[x.get("isin") or "", x.get("scheme") or x.get("name") or "", num(x.get("units"), 3),
               amt(x.get("full_value")), amt(x.get("cost_without_indexation")), amt(x.get("fmv_total")),
               amt(x.get("balance"))] for x in package["schedule_112a"]],
             empty="No long-term gains on equity-oriented funds in this year.")
    pdf.heading("Unrealised position today")
    pdf.grid([Col("Part", 3), Col("Cost", 1.2, "R"), Col("Value", 1.2, "R"), Col("Short term", 1.2, "R"),
              Col("Long term", 1.2, "R")],
             [[label, amt(p["cost"]), amt(p["value"]), amt(p["short"]), amt(p["long"])]
              for label, p in (("ELSS still locked", u["elss_locked"]), ("ELSS free to sell", u["elss_free"]),
                               ("Other funds", u["not_elss"]))],
             totals=["Total", amt(u["cost"]), amt(u["value"]), amt(u["short"]), amt(u["long"])])
    for note in _unexplained(pdf, package.get("data_gaps") or [], package.get("warnings") or [], False):
        pdf.para(note, small=True, muted=True)
    pdf.para(package["disclaimer"], small=True, muted=True)


def _goals(db: Session, pdf: StatementPdf, scope: Scope, w: Window) -> None:
    from ...routers import goals as api

    goals = [g for g in api.scoped_goals(db, scope) if g.status != "dropped"]
    _, rows = api.rows_for(db, scope, goals)
    tot = api.totals(rows)
    pdf.facts([("Goals", str(tot["goals"])), ("Cost then", inr(tot["future_cost"])),
               ("Put aside today", inr(tot["funded_today"])), ("Shortfall", inr(tot["shortfall"]))])
    many = _many(scope)
    words = {"on_track": "On track", "achieved": "Achieved", "behind": "Behind",
             "dropped": "Dropped"}
    cols = ([Col("Investor", 1.3)] if many else []) + [
        Col("Goal", 2.2), Col("Target", 1), Col("Cost then", 1.2, "R"), Col("Today", 1.2, "R"),
        Col("Projected", 1.2, "R"), Col("Shortfall", 1.2, "R"), Col("Funded", 0.8, "R"), Col("Status", 1)]
    table = []
    for r in rows:
        a = r["analysis"]
        table.append(([r["client"] or ""] if many else []) + [
            r["name"], day(r["target_date"]), amt(a["future_cost"]), amt(a["current_value"]), amt(a["projected"]),
            amt(a["shortfall"]), pct(a["funded_pct"], 0),
            words.get(r["progress"], str(r["progress"]).replace("_", " ").capitalize())])
    pdf.heading("Goals")
    pdf.grid(cols, table, empty="No goals are set up yet.")
    gaps = [r for r in rows if r["analysis"]["shortfall"] > 0 and r["analysis"].get("additional_sip")]
    if gaps:
        pdf.heading("To close the gaps")
        pdf.grid([Col("Goal", 3), Col("Extra SIP a month", 1.4, "R"), Col("Or a lump sum today", 1.4, "R")],
                 [[r["name"], amt(r["analysis"]["additional_sip"]), amt(r["analysis"]["lumpsum_needed"])] for r in gaps])
    pdf.para("Projections assume each goal's expected return and inflation; markets do not move in straight lines.",
             small=True, muted=True)


def _sips(db: Session, pdf: StatementPdf, scope: Scope, w: Window) -> None:
    from ...routers import reports as api

    rows = api.sip_report(db, scope)
    active = [r for r in rows if r["status"] == "active"]
    monthly = sum(r["amount"] or 0 for r in active if r["kind"] == "SIP" and (r["frequency"] or "").lower() == "monthly")
    pdf.facts([("Active", str(len(active))), ("Monthly SIPs", inr(monthly)),
               ("Gone through so far", inr(sum(r["transacted"] or 0 for r in rows))),
               ("Value of those holdings", inr(sum(r["value"] or 0 for r in rows)))])
    many = _many(scope)
    cols = ([Col("Investor", 1.3)] if many else []) + [
        Col("Type", 0.6), Col("Scheme", 3.2), Col("Amount", 1.1, "R"), Col("Every", 0.9), Col("Started", 1.05),
        Col("Instalments", 0.9, "R"), Col("Gone through", 1.2, "R"), Col("Status", 0.9)]
    table = [([r["client"] or ""] if many else []) + [
        r["kind"], r["scheme"] + (f" -> {r['target_scheme']}" if r.get("target_scheme") else ""), amt(r["amount"]),
        (r["frequency"] or "").capitalize(), day(r["start_date"]), str(r["installments"]), amt(r["transacted"]),
        (r["status"] or "").capitalize()] for r in rows]
    pdf.heading("Instructions")
    pdf.grid(cols, table, empty="No SIP, STP or SWP is registered.")


def _net_worth(db: Session, pdf: StatementPdf, scope: Scope, w: Window) -> None:
    from ...routers import reports as api

    r = api.net_worth(db, scope)
    pdf.facts([("Net worth", inr(r["net_worth"])), ("Mutual funds", inr(r["mf_total"])),
               ("Other assets", inr(r["other_assets_total"])), ("Loans", inr(r["liabilities_total"]))])
    pdf.heading("Mutual funds by category", _held_note(scope))
    pdf.grid([Col("Category", 3), Col("Value", 1.2, "R")], [[x["name"], amt(x["value"])] for x in r["mutual_funds"]],
             totals=["Total", amt(r["mf_total"])], empty="No mutual funds held.")
    many = _many(scope)
    for title, items, total in (("Other assets", r["assets"], r["other_assets_total"]),
                                ("Loans and other liabilities", r["liabilities"], r["liabilities_total"])):
        if not items:
            continue
        cols = ([Col("Investor", 1.4)] if many else []) + [Col("Name", 2.6), Col("Kind", 1.4), Col("As on", 1.1),
                                                          Col("Value", 1.2, "R")]
        pdf.heading(title)
        pdf.grid(cols, [([x["client"] or ""] if many else []) + [x["name"], x["category"], day(x["as_on"]), amt(x["value"])]
                        for x in items], totals=([""] if many else []) + ["Total", "", "", amt(total)])


RENDERERS = {"valuation": _valuation, "transactions": _transactions, "capital_gains": _capital_gains,
             "tax_package": _tax_package, "goals": _goals, "sips": _sips, "net_worth": _net_worth}


def subtitle(kind: Kind, w: Window) -> str:
    from ..portfolio import financial_year

    today = date.today()
    if kind.period == "as_on":
        return f"As on {day(w.as_on or today)}"
    if kind.period == "range":
        if w.start and w.end:
            return f"{day(w.start)} to {day(w.end)}"
        return f"Up to {day(w.end)}" if w.end else (f"From {day(w.start)}" if w.start else "All transactions")
    if kind.period == "fy":
        fy = w.fy or financial_year(today)
        return f"Financial year {fy}" + (" so far" if fy == financial_year(today) else "")
    return f"As on {day(today)}"


def build(db: Session, firm: Firm, kind_key: str, scope: Scope, window: Window | None = None, *,
          password: str | None = None, family_id: int | None = None) -> bytes:
    """The statement as PDF bytes. StatementError when it cannot be made for this scope."""
    kind = KINDS.get(kind_key)
    if kind is None:
        raise StatementError("Unknown statement")
    if kind.one_client and (scope.client_ids is None or len(scope.client_ids) != 1):
        raise StatementError(f"The {kind.label.lower()} is for one investor: choose a client")
    if kind.needs_subject and scope.client_ids is None:
        raise StatementError(f"Choose a client or a family for the {kind.label.lower()}")
    window = window or Window()
    clients = scope_clients(db, scope)
    arn_id = scope.arn_id or (clients[0].arn_id if clients else None)
    pdf = StatementPdf(brand_for(db, firm, arn_id), kind.label, subtitle(kind, window),
                       subject_line(db, scope, family_id))
    try:
        RENDERERS[kind.key](db, pdf, scope, window)
    except HTTPException as e:  # the reports' own checks (a malformed year and the like)
        raise StatementError(str(e.detail)) from None
    return pdf.finish(password, pdf_settings.encryption)


def kinds_json() -> list[dict[str, Any]]:
    return [{"key": k.key, "label": k.label, "description": k.description, "period": k.period,
             "one_client": k.one_client, "needs_subject": k.needs_subject} for k in KINDS.values()]
