"""SIP registration feeds: CAMS WBR49 and KFintech MFSD243 / MFSD313 / MFSD230 / MFSD227 /
MFSD229 / MFSD231, plus the bounce and rejection feeds (MFSD244, MFSD218, CAMS rejection layouts).

`import_sips(db, firm_id, rta, table, resolve_scheme=...)` upserts the firm's SIP book on the
registrar's registration number (`Sip.rta_ref`, stored as "<RTA>:<number>", see `sip_ref`):
status (active | paused | ceased | expired | rejected), ceased_on and reason, registered_on,
start and end dates, frequency, day, amount, kind (SIP / STP / SWP), target scheme and, once
the column exists, the bank's last four digits.

Rows that report a bounce, a rejection or a pause become `sip_events` rows, linked to the SIP
when its registration number is known; the same row imported twice is one event.

A SIP the office keyed in by hand (no registration number) for the same client, scheme, kind
and amount is adopted rather than duplicated. Empty cells never blank stored values. The
function flushes but does not commit; each row runs in a savepoint.

An investor erased at their request (DPDP; see app.services.data_erasure) is not brought back: a
row whose PAN (or, with no PAN, folio) is on the firm's suppression list and that no folio we hold
claims is filed under the anonymised record the erasure kept, never a new client, and the SIP of
such a record gets no bank digits; when no record was kept, the row is skipped with a warning
(counted in `counts["erased_skipped"]`).
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...model_parts.data_requests import ErasedSubject
from ...model_parts.investor_master import SipEvent
from ...models import Client, Folio, Sip
from .feed_common import (
    Columns,
    FirmLookups,
    ImportResult,
    ResolveScheme,
    Row,
    RowError,
    SchemeKey,
    Schemes,
    clean_pan,
    header_keys,
    last4,
    layout_of,
    lock_firm,
    match_words,
    rows_of,
    rta_code,
    run_rows,
    short_ref,
)

REGISTER_LAYOUTS = {"CAMS": ("WBR49",),
                    "KFINTECH": ("MFSD243", "MFSD313", "MFSD230", "MFSD227", "MFSD229", "MFSD231", "KFIN_SIP")}
# Feeds whose every row is an event, and the kind a row is when its own text does not say.
# AS REMEMBERED, NOT CHECKED AGAINST REAL FILES.
EVENT_LAYOUTS = {"MFSD244": "bounce", "MFSD218": "rejected", "WBR49R": "rejected", "WBR50": "rejected"}
# Register feeds that list one status only.
LAYOUT_STATUS = {"MFSD229": "ceased"}
STATUSES = ("active", "paused", "ceased", "expired", "rejected")
ERASED_SKIP = "investor erased at their request; row not imported"
# A SIP in one of these is over: only a row with its own status cell saying so (and dated after
# the stop) brings it back. A back-dated register file without a status column never does.
ENDED = ("ceased", "expired", "rejected")

# ---------------------------------------------------------------------------------------
# HEADER ALIASES — NOT YET CHECKED AGAINST REAL WBR49 / MFSD2xx FILES.
# ---------------------------------------------------------------------------------------
ALIASES: dict[str, list[str]] = {
    # Names P03's detect.SIGNATURES (cams_wbr49, kfin_sip) uses are included, so a file it labels is read here.
    "reg_no": ["AUTO_TRNO", "AUTO_TRXN_NO", "AUTOTRXNNO", "SIP_REG_NO", "SIPREGNO", "SIP_REGN_NO", "IHNO", "SIPNO", "REG_NO", "REGNO",
               "SIP Reg No", "SIP Registration Number", "SIP Registration No", "Registration Number", "Registration No",
               "Reg No", "SIP No", "Auto Trxn No", "Systematic Reg No", "UMRN Reg No"],
    # KFintech calls the folio the "Account Number" (P03's kfin_sip agrees); the bank account is
    # always "Bank Account …" here.
    "folio": ["FOLIO_NO", "FOLIONO", "FOLIO", "TD_ACNO", "ACNO", "Folio Number", "Folio No", "Account Number",
              "Account No"],
    "name": ["INV_NAME", "INVNAME", "Investor Name", "Name"],
    "pan": ["PAN", "PAN_NO", "PAN1", "PAN Number", "INV_PAN"],
    "product_code": ["PRODCODE", "PROD_CODE", "PRODUCT", "FMCODE", "SCHEME_CODE", "SCHCODE", "SCHPLN", "Product Code",
                     "Scheme Code", "From Scheme Code", "Source Scheme Code"],
    "scheme_name": ["SCHEME", "SCH_NAME", "SCHEME_NAME", "FUNDDESC", "Scheme Name", "Fund Description",
                    "From Scheme", "Source Scheme"],
    "isin": ["ISIN", "ISIN_NO"],
    "amfi_code": ["AMFI_CODE", "AMFICODE", "AMFI Code"],
    "target_code": ["TARGET_SCH", "TO_PRODCODE", "TOPRODCODE", "TARGET_PRODCODE", "TO_SCHEME_CODE", "To Product Code",
                    "To Scheme Code", "Target Scheme Code", "Target Product Code"],
    "target_name": ["TARGET_SCHEME", "TO_SCHEME", "TOSCHEME", "TO_SCH_NAME", "To Scheme", "To Scheme Name",
                    "Target Scheme", "Target Scheme Name"],
    "kind": ["AUT_TRNTYP", "AUTO_TRNTYPE", "AUTO_TRXN_TYPE", "SIPTYPE", "TRXNTYPE", "TRXN_TYPE", "SIP_TYPE", "SYS_TYPE", "Transaction Type", "SIP Type",
             "Systematic Type", "Trxn Type", "Type"],
    "amount": ["AUTO_AMOUNT", "AUTOAMOUNT", "SIP_AMOUNT", "SIPAMOUNT", "SIP_AMT", "AMOUNT", "INSTL_AMT", "SIP Amount", "Instalment Amount",
               "Installment Amount", "Amount"],
    "frequency": ["PERIODICITY", "FREQUENCY", "FREQ", "Periodicity", "Frequency", "SIP Frequency"],
    "day": ["PERIOD_DAY", "SIP_DAY", "SIPDAY", "SIP Day", "SIP Date", "Debit Day", "Day"],
    "start": ["FROM_DATE", "START_DATE", "STARTDATE", "SIP_START_DATE", "Start Date", "From Date", "SIP Start Date"],
    "end": ["TO_DATE", "END_DATE", "ENDDATE", "SIP_END_DATE", "End Date", "To Date", "SIP End Date"],
    "registered": ["REG_DATE", "REGDATE", "REGISTRATION_DATE", "SIP_REG_DATE", "Registration Date", "Reg Date",
                   "SIP Registration Date", "Registered Date", "Regn Date"],
    "status": ["SIP_STATUS", "STATUS", "REG_STATUS", "SIP Status", "Registration Status", "Status"],
    "ceased_on": ["CEASE_DATE", "CEASED_DATE", "TERMINATE_DATE", "CANCEL_DATE", "CLOSE_DATE", "Cease Date",
                  "Ceased Date", "Terminate Date", "Termination Date", "Cancellation Date", "Closure Date",
                  "Closed Date", "Close Date", "Cancelled Date"],
    "reason": ["CEASE_REASON", "REASON", "REMARKS", "Cease Reason", "Termination Reason", "Cancellation Reason",
               "Closure Reason", "Reason", "Remarks"],
    "bank_acno": ["AC_NO", "ACC_NO", "BANK_ACNO", "BANKACNO", "BNKACNO", "Bank Account Number", "Bank Account No"],
    "bank_name": ["BANK", "BANK_NAME", "BANKNAME", "Bank Name", "Bank"],
    "broker": ["BROKCODE", "BROKER_CODE", "AGENT_CODE", "Broker Code", "Agent Code", "ARN"],
    # event feeds
    "event_date": ["BOUNCE_DATE", "BOUNCE_DT", "REJ_DATE", "REJECT_DATE", "REJECTION_DATE", "PAUSE_DATE",
                   "Bounce Date", "Rejection Date", "Reject Date", "Return Date", "Pause Date", "Pause From",
                   "Instalment Date", "Installment Date", "Due Date", "Transaction Date", "TRXN_DATE", "TRADDATE"],
    "event_type": ["EVENT", "EVENT_TYPE", "REJ_TYPE", "REJECTION_TYPE", "Event", "Event Type", "Rejection Type",
                   "Return Type", "Bounce/Reject"],
    "event_reason": ["REJ_REASON", "REJECT_REASON", "BOUNCE_REASON", "RETURN_REASON", "Rejection Reason",
                     "Reject Reason", "Bounce Reason", "Return Reason"],
    "instalment": ["INSTL_NO", "INSTALMENT_NO", "TRXNNO", "TRXN_NO", "Instalment No", "Installment No",
                   "Transaction Number", "Transaction No"],
}
# Columns only an event feed has; their presence makes a table an event feed.
EVENT_MARKERS = ("event_type", "event_reason")

KIND_WORDS = (("STP", ("stp", "systematic transfer", "transfer")), ("SWP", ("swp", "systematic withdrawal", "withdrawal")),
              ("SIP", ("sip", "isip", "xsip", "systematic investment", "systematic purchase", "purchase")))
STATUS_WORDS = (("rejected", ("reject",)), ("paused", ("pause", "suspend", "hold")),
                ("expired", ("expire", "matured", "completed", "complete")),
                ("ceased", ("cease", "cancel", "terminat", "closed", "close", "stopped", "stop", "inactive")),
                ("active", ("active", "live", "registered", "running", "ok", "approved")))
STATUS_CODES = {"A": "active", "L": "active", "C": "ceased", "T": "ceased", "P": "paused", "R": "rejected",
                "E": "expired"}
EVENT_WORDS = (("paused", ("pause", "suspend")), ("rejected", ("reject",)),
               ("bounce", ("bounce", "dishonour", "dishonor", "return", "insufficient", "unpaid", "failed", "fail")))
FREQUENCIES = (("Daily", ("daily", "d")), ("Weekly", ("weekly", "w", "wk")), ("Fortnightly", ("fortnightly", "f", "fn")),
               ("Half-yearly", ("half yearly", "half-yearly", "halfyearly", "h", "hy")),
               ("Quarterly", ("quarterly", "q", "qtr")), ("Yearly", ("yearly", "annual", "annually", "y", "a")),
               ("Monthly", ("monthly", "m", "om", "mthly", "mon")))


def sip_ref(rta: str, reg_no: str) -> str:
    """How a registrar's SIP registration number is stored in `Sip.rta_ref`."""
    return short_ref(f"{rta_code(rta)}:{reg_no.strip()}", 60)


match = match_words


def sip_kind(text: str) -> str | None:
    return match(text, KIND_WORDS) if text else None


def sip_status(text: str) -> str | None:
    if not text:
        return None
    if text.strip().upper() in STATUS_CODES:
        return STATUS_CODES[text.strip().upper()]
    return match(text, STATUS_WORDS)


def event_kind(*texts: str) -> str | None:
    for text in texts:
        if text and (found := match(text, EVENT_WORDS)):
            return found
    return None


def frequency(text: str) -> str | None:
    if not text:
        return None
    lower = " ".join(re.sub(r"[^a-z]+", " ", text.lower()).split())
    for value, keys in FREQUENCIES:
        if lower in keys or any(len(k) > 2 and k in lower for k in keys):
            return value
    return text.strip().title()[:12]


class ErasedInvestor(Exception):
    """The row is about an investor erased at their request with no record kept: skip it."""


class SipImport:
    def __init__(self, db: Session, firm_id: int, rta: str, layout: str | None, columns: Columns,
                 resolve: ResolveScheme | None, result: ImportResult):
        self.db, self.firm_id, self.rta, self.layout, self.c, self.result = db, firm_id, rta, layout, columns, result
        self.schemes = Schemes(db, resolve)
        self.firm = FirmLookups(db, firm_id)
        self.today = date.today()
        self.has_bank_column = hasattr(Sip, "bank_last4")
        self.erased_ids: dict[int, bool] = {}

    # -- investors erased at their request

    def erased(self, pan: str, folio_no: str, amc_id: int | None = None) -> ErasedSubject | None:
        """The suppression entry for the row's PAN, or (only for a row with no PAN) its folio."""
        from ..data_erasure import suppressed

        if pan:
            return suppressed(self.db, self.firm_id, pan=pan)
        if folio_no:
            return suppressed(self.db, self.firm_id, folio_no=folio_no, amc_id=amc_id)
        return None

    def erased_record(self, entry: ErasedSubject) -> Client:
        """The anonymised record an erasure kept; ErasedInvestor when the investor was deleted outright."""
        client = self.db.get(Client, entry.client_id) if entry.client_id else None
        if client is None or client.firm_id != self.firm_id:
            raise ErasedInvestor
        self.erased_ids[client.id] = True
        return client

    def is_erased_record(self, client_id: int | None) -> bool:
        if client_id is None:
            return False
        if client_id not in self.erased_ids:
            self.erased_ids[client_id] = self.db.scalar(select(ErasedSubject.id).where(
                ErasedSubject.firm_id == self.firm_id, ErasedSubject.client_id == client_id).limit(1)) is not None
        return self.erased_ids[client_id]

    def scheme_key(self, row: Row, target: bool = False) -> SchemeKey:
        if target:
            return SchemeKey(self.rta, self.c.text(row, "target_code"), name=self.c.text(row, "target_name"))
        return SchemeKey(self.rta, self.c.text(row, "product_code"), self.c.text(row, "isin"),
                         self.c.text(row, "amfi_code"), self.c.text(row, "scheme_name"))

    def by_ref(self, ref: str) -> Sip | None:
        return self.db.scalar(select(Sip).where(Sip.firm_id == self.firm_id, Sip.rta_ref == ref))

    def owner(self, row: Row, folio_no: str, amc_id: int) -> tuple[Client, Folio | None]:
        """The folio's client when the firm has the folio (this also finds a minor whose row carries
        the guardian's PAN), else the client with the row's PAN, else a new client."""
        folios = self.firm.folios(folio_no, amc_id) if folio_no else []
        if folios:
            return self.db.get(Client, folios[0].client_id), folios[0]
        raw_pan = self.c.text(row, "pan").upper()
        pan = clean_pan(raw_pan)
        if raw_pan and not pan:
            raise RowError(f"PAN '{raw_pan[:15]}' is not a valid PAN")
        client = self.firm.client_by_pan(pan)
        if client is None and (entry := self.erased(pan, folio_no, amc_id)):
            return self.erased_record(entry), None  # erased at their request: never a new client
        if client is None:
            name = self.c.text(row, "name")
            if not pan or len(name) < 2:
                raise RowError("folio not known and the row has no PAN and name to find or create the client")
            client = Client(firm_id=self.firm_id, name=name[:160], pan=pan,
                            arn_id=self.firm.arn_for(self.c.text(row, "broker")))
            self.db.add(client)
            self.db.flush()
            self.result.bump("clients_created")
            self.result.warn(row.number, f"new client {client.name} ({pan})")
        return client, None

    def folio(self, row: Row, client: Client, folio: Folio | None, folio_no: str, amc_id: int) -> Folio | None:
        if folio is not None or not folio_no:
            return folio
        folio = Folio(client_id=client.id, amc_id=amc_id, folio_no=folio_no,
                      arn_id=self.firm.arn_for(self.c.text(row, "broker")))
        self.db.add(folio)
        self.db.flush()
        self.result.bump("folios_created")
        return folio

    def values(self, row: Row) -> tuple[dict[str, Any], str]:
        """What the row says about the SIP; only what it actually says (no None for a missing cell).
        `values["status"]` is there only when the row states it: its own status cell, a one-status
        feed (MFSD229 = ceased) or a cease date. The second item is the status to give a SIP the
        row creates when it states none: expired once the end date has passed, else active."""
        c = self.c
        target = self.schemes.find(self.scheme_key(row, target=True)) if ("target_code" in c or "target_name" in c) else None
        kind = sip_kind(c.text(row, "kind")) or ("STP" if target else None)
        start, end, ceased_on = c.date(row, "start"), c.date(row, "end"), c.date(row, "ceased_on")
        status = sip_status(c.text(row, "status")) or LAYOUT_STATUS.get(self.layout or "")
        if status is None and ceased_on:
            status = "ceased"
        fallback = status or ("expired" if end and end < self.today else "active")
        amount = c.amount(row, "amount")
        day = c.text(row, "day")
        day_value = int(day) if day.isdigit() and 1 <= int(day) <= 31 else None
        stopped = status in ENDED or status is None
        values: dict[str, Any] = {
            "kind": kind, "status": status, "amount": abs(amount) if amount else None, "frequency": frequency(c.text(row, "frequency")),
            "day": day_value, "start_date": start, "end_date": end, "registered_on": c.date(row, "registered"),
            "ceased_on": ceased_on if stopped else None,
            "ceased_reason": (c.text(row, "reason") or None) if stopped or status == "paused" else None,
            "target_scheme_id": target.id if target else None,
        }
        if values["ceased_reason"]:
            values["ceased_reason"] = values["ceased_reason"][:200]
        if self.has_bank_column and (tail := last4(c.raw(row, "bank_acno"))):
            values["bank_last4"] = tail
        return {k: v for k, v in values.items() if v is not None}, fallback

    def adopt(self, client_id: int, scheme_id: int, values: dict[str, Any]) -> Sip | None:
        """A hand-keyed SIP (no registration number) that this row is plainly the same as."""
        if "amount" not in values:
            return None
        q = select(Sip).where(Sip.firm_id == self.firm_id, Sip.client_id == client_id, Sip.scheme_id == scheme_id,
                              Sip.rta_ref.is_(None), Sip.kind == values.get("kind", "SIP"), Sip.amount == values["amount"])
        return self.db.scalars(q.order_by(Sip.id)).first()

    def register_row(self, row: Row) -> str:
        try:
            return self.register(row)
        except ErasedInvestor:
            self.result.warn(row.number, ERASED_SKIP)
            self.result.bump("erased_skipped")
            return "unchanged"

    def register(self, row: Row) -> str:
        c = self.c
        reg_no = c.text(row, "reg_no")
        if not reg_no:
            raise RowError("no SIP registration number")
        ref = sip_ref(self.rta, reg_no)
        folio_no = c.text(row, "folio")
        if len(folio_no) > 30:
            raise RowError(f"folio number '{folio_no[:40]}' is too long")
        values, fallback = self.values(row)
        sip = self.by_ref(ref)
        if sip is None:
            key = self.scheme_key(row)
            scheme = self.schemes.find(key)
            if scheme is None:
                raise RowError(f"scheme not found ({key.describe()})")
            start = values.get("start_date") or values.get("registered_on")
            missing = [label for label, present in (("amount", "amount" in values), ("start or registration date", start))
                       if not present]
            if missing:
                raise RowError(f"registration {reg_no} is not in the SIP book and the row has no {' or '.join(missing)}")
            client, folio = self.owner(row, folio_no, scheme.amc_id)
            if self.is_erased_record(client.id):
                values.pop("bank_last4", None)
            folio = self.folio(row, client, folio, folio_no, scheme.amc_id)
            sip = self.adopt(client.id, scheme.id, values)
            if sip is None:
                fields = {"kind": "SIP", "status": fallback, "day": start.day, **values, "start_date": start}
                sip = Sip(firm_id=self.firm_id, client_id=client.id, folio_id=folio.id if folio else None,
                          scheme_id=scheme.id, rta_ref=ref, source="rta", **fields)
                self.db.add(sip)
                self.db.flush()
                return "created"
            sip.rta_ref, sip.source = ref, "rta"
            if folio is not None and sip.folio_id is None:
                sip.folio_id = folio.id
            self.apply(row, sip, values, fallback, explicit="status" in c)
            self.db.flush()
            self.result.bump("manual_sips_matched")
            return "updated"
        if self.is_erased_record(sip.client_id):
            values.pop("bank_last4", None)
        changed = self.apply(row, sip, values, fallback, explicit="status" in c)
        self.db.flush()
        return "updated" if changed else "unchanged"

    def apply(self, row: Row, sip: Sip, values: dict[str, Any], fallback: str, explicit: bool) -> bool:
        """Update a SIP the book already has. A status the row only implies is used to mark a running
        SIP expired; it never moves one. An ended SIP (ceased, expired, rejected) goes back to running
        only when the row's own status cell says so and the row is dated after the stop; otherwise
        the stop and its date and reason stay, whatever order the files arrive in."""
        values = dict(values)
        new = values.get("status")
        if new is None and fallback == "expired" and sip.status in ("active", "paused"):
            values["status"] = new = "expired"
        if new in ("active", "paused") and sip.status in ENDED:
            dated = [d for d in (values.get("registered_on"), values.get("start_date")) if d]
            later = sip.ceased_on is None or any(d > sip.ceased_on for d in dated)
            if not (explicit and later):
                stated = values.pop("status")
                new = None
                self.result.warn(row.number, f"the row lists SIP {sip.rta_ref} as {stated} "
                                             f"but it is {sip.status}"
                                             f"{f' since {sip.ceased_on.isoformat()}' if sip.ceased_on else ''}; "
                                             "it was kept that way")
        changed = False
        for name, value in values.items():
            if getattr(sip, name) != value:
                setattr(sip, name, value)
                changed = True
        if new in ("active", "paused") and sip.ceased_on and "ceased_on" not in values:
            # reinstated: the registrar now lists it as running
            sip.ceased_on = None
            if new == "active":
                sip.ceased_reason = None
            changed = True
        return changed

    def event_row(self, row: Row) -> str:
        c = self.c
        reg_no = c.text(row, "reg_no")
        folio_no = c.text(row, "folio")[:30] or None
        reason = c.text(row, "event_reason") or c.text(row, "reason")
        kind = event_kind(c.text(row, "event_type"), c.text(row, "status"), reason) or EVENT_LAYOUTS.get(self.layout or "")
        if kind is None:
            raise RowError("cannot tell whether this row is a bounce, a rejection or a pause")
        when = c.date(row, "event_date")
        amount = c.amount(row, "amount")
        sip = self.by_ref(sip_ref(self.rta, reg_no)) if reg_no else None
        client_id = sip.client_id if sip else None
        if sip is None:
            if folio_no and (folios := self.firm.folios(folio_no)):
                client_id = folios[0].client_id
            elif pan := clean_pan(c.raw(row, "pan")):
                found = self.firm.client_by_pan(pan)
                client_id = found.id if found else None
            if client_id is None and (entry := self.erased(clean_pan(c.raw(row, "pan")), folio_no or "")):
                if entry.client_id is None:
                    self.result.warn(row.number, ERASED_SKIP)
                    self.result.bump("erased_skipped")
                    return "unchanged"
                client_id = entry.client_id
            if not reg_no and client_id is None:
                raise RowError("no SIP registration number, folio or PAN to tie this row to")
            self.result.warn(row.number, f"SIP {reg_no or '(no registration number)'} is not in the SIP book yet; "
                                         "the event is kept without a link")
        identity = c.text(row, "instalment") or (str(amount) if amount is not None else "")
        event_ref = short_ref(f"{self.rta}:{reg_no or folio_no}:{kind}:{when or ''}:{identity}", 120)
        existing = self.db.scalar(select(SipEvent).where(SipEvent.firm_id == self.firm_id, SipEvent.event_ref == event_ref))
        if existing:
            if sip is not None and existing.sip_id is None:
                existing.sip_id, existing.client_id = sip.id, sip.client_id
                return "updated"
            return "unchanged"
        self.db.add(SipEvent(firm_id=self.firm_id, sip_id=sip.id if sip else None, client_id=client_id, kind=kind,
                             event_date=when, reason=reason[:200] or None, amount=abs(amount) if amount else None,
                             rta=self.rta, sip_ref=reg_no[:60] or None, folio_no=folio_no, layout=self.layout,
                             event_ref=event_ref))
        self.db.flush()
        self.result.bump("events_created")
        return "created"


def import_sips(db: Session, firm_id: int, rta: str, table: Any, resolve_scheme: ResolveScheme | None = None,
                layout: str | None = None) -> ImportResult:
    """Import one SIP register or bounce / rejection table for one firm. `table` has `.header` and
    `.rows`; `resolve_scheme(SchemeKey) -> scheme id | Scheme | None` matches the source and target
    schemes. Pass `layout` (the report code, e.g. "MFSD229") when known; otherwise it is read from
    the table's `source_name` / `sheet`. Holds the firm's import lock until the caller's transaction
    ends. Flushes, never commits."""
    rta = rta_code(rta)
    result = ImportResult(layout=layout_of(table, layout))
    rows = rows_of(table)
    columns = Columns(ALIASES, header_keys(table, rows))
    events = result.layout in EVENT_LAYOUTS or any(m in columns for m in EVENT_MARKERS)
    if result.layout and not events and result.layout not in REGISTER_LAYOUTS[rta]:
        result.warn(0, f"{result.layout} is not a SIP register layout for {rta}; read it as one anyway")
    if not result.layout and not events and not any(n in columns for n in ("status", "registered", "ceased_on")):
        # Read as a register, a bounce list would rewrite amounts and bring stopped SIPs back.
        result.error(0, "Cannot tell whether this is a SIP register or a bounce or rejection list: the file name "
                        "carries no report code (WBR49, MFSD243, MFSD244 …) and it has no status, registration date "
                        "or cease date column. Import it again with its report code.")
        return result
    need = (("reg_no", "SIP registration number"),) if not events else ()
    need += (("folio", "folio number"),) if not events else ()
    missing = [label for name, label in need if name not in columns]
    if events and not any(n in columns for n in ("reg_no", "folio", "pan")):
        missing.append("SIP registration number, folio or PAN")
    if missing:
        result.error(0, f"Missing column: {', '.join(missing)}. This does not match the {rta} SIP layout we know; "
                        "if the file is right, its headers must be added to the alias table.")
        return result
    lock_firm(db, firm_id)
    work = SipImport(db, firm_id, rta, result.layout, columns, resolve_scheme, result)
    run_rows(db, rows, work.event_row if events else work.register_row, result)
    return result
