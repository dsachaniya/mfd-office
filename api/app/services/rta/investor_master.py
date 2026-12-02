"""Investor master feeds: CAMS WBR9 and KFintech MFSD211 / MFSD311 / MFSD221.

`import_master(db, firm_id, rta, table, resolve_scheme=...)` fills each client's profile —
address, date of birth, email, mobile, tax status, occupation, KYC status, guardian — plus
the folio's joint holders and nominees and the client's bank accounts (bank name and the
last four digits only; the full number is left for the PII package).

Rules:
- A field named in the client's `locked_fields` (the office edited it) is never overwritten.
  Collections lock as a whole: "bank_accounts", "nominees", "joint_holders".
- An empty cell never blanks a stored value.
- A minor whose folio is filed under a guardian's PAN becomes a client of their own, found
  again by (guardian PAN, name, date of birth) and linked through `guardian_client_id`.
- The first holder is the client. Joint holders are recorded against that client's folio and
  are never merged into it (nor it into them).
- An investor erased at their request (DPDP; see app.services.data_erasure) is not brought back.
  A row whose PAN (or, with no PAN, folio) is on the firm's suppression list is filed under the
  anonymised record the erasure kept, with no profile field, bank account, nominee or joint holder
  written; when no record was kept, the row is skipped with a warning (counted in
  `counts["erased_skipped"]`). A minor's row under an erased guardian's PAN neither creates nor
  links the guardian, and writes none of the row's personal details.

The function flushes but does not commit: the caller owns the transaction. Each row runs in a
savepoint, so one bad row is logged and the rest still import.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from ...model_parts.data_requests import ErasedSubject
from ...model_parts.investor_master import FolioJointHolder, FolioNominee
from ...models import BankAccount, Client, Folio, Sip, Transaction
from ..compliance import record_folio_details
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
    name_key,
    parse_amount,
    parse_date,
    rows_of,
    rta_code,
    run_rows,
    words,
)

LAYOUTS = {"CAMS": ("WBR9",), "KFINTECH": ("MFSD211", "MFSD311", "MFSD221", "KFIN_MASTER")}

# Profile fields an import may set, and so the names `locked_fields` may hold.
PROFILE_FIELDS = ("address", "city", "state", "pincode", "country", "dob", "email", "mobile", "tax_status",
                  "occupation", "kyc_status", "guardian_client_id")
COLLECTIONS = ("bank_accounts", "nominees", "joint_holders")
LOCKABLE = PROFILE_FIELDS + COLLECTIONS
# The clients API names the guardian link "guardian"; either name locks it.
LOCK_ALIASES = {"guardian": "guardian_client_id"}

# ---------------------------------------------------------------------------------------
# HEADER ALIASES — NOT YET CHECKED AGAINST REAL WBR9 / MFSD211 / MFSD311 / MFSD221 FILES.
# Short names are the DBF field names as remembered; long names are the spreadsheet versions.
# Matching ignores case, spaces and punctuation; the first alias the file has wins, and a column
# goes to one field only (fields are served in this order, so the folio is taken first).
# Names P03's detect.SIGNATURES (cams_wbr9, kfin_master) uses are included so a file it labels is
# read here. KFintech calls the folio the "Account Number" (as P03 does); the bank account is
# always "Bank Account …" or a short bank field name.
# ---------------------------------------------------------------------------------------
ALIASES: dict[str, list[str]] = {
    "folio": ["FOLIOCHK", "FOLIO_NO", "FOLIONO", "FOLIO", "TD_ACNO", "ACNO", "Folio Number", "Folio No",
              "Account Number", "Account No"],
    "name": ["INV_NAME", "INVNAME", "Investor Name", "First Holder Name", "Name"],
    "pan": ["PAN_NO", "PAN", "PANGNO", "PAN1", "IT_PAN_NO1", "PAN Number", "First Holder PAN", "INV_PAN"],
    "product_code": ["PRODUCT", "PRODCODE", "PROD_CODE", "FMCODE", "SCHEME_CODE", "SCHCODE", "SCHPLN", "Product Code", "Scheme Code"],
    "scheme_name": ["SCH_NAME", "SCHEME", "SCHEME_NAME", "FUNDDESC", "Scheme Name", "Fund Description"],
    "isin": ["ISIN", "ISIN_NO"],
    "amfi_code": ["AMFI_CODE", "AMFICODE", "AMFI Code"],
    "address1": ["ADDRESS1", "ADD1", "ADDR1", "Address 1", "Address Line 1", "Address1"],
    "address2": ["ADDRESS2", "ADD2", "ADDR2", "Address 2", "Address Line 2"],
    "address3": ["ADDRESS3", "ADD3", "ADDR3", "Address 3", "Address Line 3"],
    "city": ["CITY", "City Name"],
    "state": ["STATE", "STATE_NAME", "State Name"],
    "pincode": ["PINCODE", "PIN_CODE", "PIN", "Pin Code"],
    "country": ["COUNTRY", "COUNTRY_NAME"],
    "dob": ["INV_DOB", "INVDOB", "DOB", "DATE_OF_BIRTH", "Date of Birth", "First Holder DOB"],
    "email": ["EMAIL", "EMAIL_ID", "INV_EMAIL", "Email ID", "Email Address"],
    "mobile": ["MOBILE_NO", "MOBILE", "MOBILENO", "Mobile Number", "Mobile No"],
    "tax_status": ["TAX_STATUS", "TAXSTATUS", "Tax Status", "Investor Status", "STATUS"],
    "occupation": ["OCCUPATION", "OCC_DESC", "OCCUPATION_DESC", "Occupation Description"],
    "holding_mode": ["HOLDING_NA", "HOLDING_NATURE", "HOLDING_MODE", "MODE_OF_HOLDING", "MODEOFHOLD", "Mode of Holding"],
    "kyc": ["KYC_STATUS", "KYCSTATUS", "KYC_FLAG", "KYCFLAG", "KYC Status", "KYC"],
    "broker": ["BROKCODE", "BROKER_COD", "BROKER_CODE", "AGENT_CODE", "Broker Code", "Agent Code", "ARN"],
    "guardian_name": ["GUARD_NAME", "GUARDIAN_NAME", "GUARDIANNAME", "GUARDIANN", "Guardian Name"],
    "guardian_pan": ["GUARD_PAN", "GUARDIAN_PAN", "GUARDIANPAN", "GUARDPANNO", "Guardian PAN", "Guardian PAN Number"],
    "jh2_name": ["JNT_NAME1", "JOINT_NAME1", "JTNAME1", "JOINT1_NAME", "JOINT1", "Joint Name 1", "Joint Holder 1",
                 "Second Holder Name"],
    "jh2_pan": ["JOINT1_PAN", "JH1_PAN", "JNT1_PAN", "PAN2", "Joint1 PAN", "Joint 1 PAN", "Second Holder PAN"],
    "jh2_dob": ["JH1_DOB", "JOINT1_DOB", "Joint1 DOB", "Second Holder DOB"],
    "jh3_name": ["JNT_NAME2", "JOINT_NAME2", "JTNAME2", "JOINT2_NAME", "JOINT2", "Joint Name 2", "Joint Holder 2",
                 "Third Holder Name"],
    "jh3_pan": ["JOINT2_PAN", "JH2_PAN", "JNT2_PAN", "PAN3", "Joint2 PAN", "Joint 2 PAN", "Third Holder PAN"],
    "jh3_dob": ["JH2_DOB", "JOINT2_DOB", "Joint2 DOB", "Third Holder DOB"],
    "bank_name": ["BANK_NAME", "BANKNAME", "BNAME", "Bank Name"],
    "account_no": ["AC_NO", "ACC_NO", "BANK_ACNO", "BANKACNO", "BNKACNO", "Bank Account Number", "Bank Account No"],
    "account_type": ["AC_TYPE", "ACC_TYPE", "ACCOUNT_TYPE", "BANK_ACTYPE", "Account Type"],
    "ifsc": ["IFSC_CODE", "IFSC", "IFSCCODE", "IFSC Code"],
    "nom1_name": ["NOM_NAME", "NOM1_NAME", "NOMINEE_NAME", "NOMINEE1", "NOMINEE", "Nominee Name", "Nominee 1 Name"],
    "nom1_relation": ["RELATION", "NOM_RELAT", "NOM1_RELAT", "NOM1_RELATION", "Nominee Relation", "Nominee 1 Relation"],
    "nom1_pct": ["NOM_PERCEN", "NOM1_PERCE", "NOM_PERCENT", "NOM1_PERCENT", "Nominee Percentage", "Nominee 1 Percentage"],
    "nom1_dob": ["NOM_DOB", "NOM1_DOB", "Nominee DOB", "Nominee 1 DOB"],
    "nom1_guardian": ["NOM_GUARD", "NOM1_GUARD", "NOM_GUARDIAN", "Nominee Guardian", "Nominee 1 Guardian"],
    "nom2_name": ["NOM2_NAME", "NOMINEE2", "NOMINEE2_NAME", "Nominee 2 Name"],
    "nom2_relation": ["NOM2_RELAT", "NOM2_RELATION", "Nominee 2 Relation"],
    "nom2_pct": ["NOM2_PERCE", "NOM2_PERCENT", "Nominee 2 Percentage"],
    "nom2_dob": ["NOM2_DOB", "Nominee 2 DOB"],
    "nom2_guardian": ["NOM2_GUARD", "NOM2_GUARDIAN", "Nominee 2 Guardian"],
    "nom3_name": ["NOM3_NAME", "NOMINEE3", "NOMINEE3_NAME", "Nominee 3 Name"],
    "nom3_relation": ["NOM3_RELAT", "NOM3_RELATION", "Nominee 3 Relation"],
    "nom3_pct": ["NOM3_PERCE", "NOM3_PERCENT", "Nominee 3 Percentage"],
    "nom3_dob": ["NOM3_DOB", "Nominee 3 DOB"],
    "nom3_guardian": ["NOM3_GUARD", "NOM3_GUARDIAN", "Nominee 3 Guardian"],
    # nomination opt-out (see nomination()); never seen in a real file
    "nom_optout": ["NOM_OPTOUT", "NOMOPTOUT", "Nominee Opt Out", "Nomination Opt Out"],
    "nom_flag": ["NOMINATION_FLAG", "NOM_FLAG", "Nomination Opted", "Nomination Flag"],
    "as_on": ["ASONDATE", "AS_ON_DATE", "As On Date", "REP_DATE", "Report Date"],
}

# Tax status codes as remembered (CAMS / KFin numeric codes). Text is matched by keyword first.
TAX_CODES = {"1": "Individual", "01": "Individual", "2": "Minor", "02": "Minor", "3": "HUF", "03": "HUF",
             "4": "Company", "04": "Company", "21": "NRI", "24": "NRI"}
TAX_WORDS = (("minor", "Minor"), ("huf", "HUF"), ("hindu undivided", "HUF"), ("nri", "NRI"), ("non resident", "NRI"),
             ("sole prop", "Sole proprietor"), ("partnership", "Partnership"), ("trust", "Trust"),
             ("company", "Company"), ("corporate", "Company"), ("body corporate", "Company"), ("individual", "Individual"),
             ("resident", "Individual"))
# Whole words and phrases, checked in this order: every negative before any positive, so
# "Unverified", "Non Compliant" and "KYC not registered" are never read as verified.
KYC_WORDS = (("rejected", ("reject", "revoked", "revoke", "deactivated", "deactivate", "invalid", "cancelled",
                           "canceled", "blocked", "suspended")),
             ("on_hold", ("hold", "on hold", "onhold")),
             ("pending", ("unverified", "non compliant", "noncompliant", "non kyc", "not", "no", "pending", "under process",
                          "in process", "submitted", "incomplete", "awaited", "unregistered", "unvalidated")),
             ("verified", ("verified", "validated", "registered", "compliant", "approved", "kyc ok", "kyc done")))
HOLDING = {"SI": "Single", "SINGLE": "Single", "JO": "Joint", "JOINT": "Joint", "AS": "Anyone or survivor",
           "ANYONE OR SURVIVOR": "Anyone or survivor", "EITHER OR SURVIVOR": "Anyone or survivor", "ES": "Anyone or survivor"}
ACCOUNT_TYPES = {"SB": "Savings", "SAVINGS": "Savings", "S": "Savings", "CA": "Current", "CURRENT": "Current",
                 "NRE": "NRE", "NRO": "NRO", "CC": "Cash credit"}


def lock_fields(client: Client, *names: str) -> None:
    """Mark profile fields as edited by the office so imports leave them alone. Names it cannot
    lock are ignored. The clients API should call `record_office_edit` rather than this."""
    wanted = [LOCK_ALIASES.get(n, n) for n in names]
    current = list(client.locked_fields or [])
    added = [n for n in dict.fromkeys(wanted) if n in LOCKABLE and n not in current]
    if added:
        client.locked_fields = current + added  # a new list, so the JSON column sees the change


def unlock_fields(client: Client, *names: str) -> None:
    """Let imports update these fields again; with no names, all of them."""
    if not names:
        client.locked_fields = []
        return
    drop = {LOCK_ALIASES.get(n, n) for n in names}
    client.locked_fields = [n for n in (client.locked_fields or []) if LOCK_ALIASES.get(n, n) not in drop]


def _same(old: Any, new: Any) -> bool:
    if isinstance(old, str | None) and isinstance(new, str | None):
        return (old or "").strip() == (new or "").strip()
    return old == new


ERASED_SKIP = "investor erased at their request; row not imported"


class ErasedInvestor(Exception):
    """The row is about an investor erased at their request with no record kept: skip it."""


# The clients API ignores a null for these (they cannot be blank), so a null is no edit.
NOT_BLANKABLE = ("tax_status", "kyc_status")


def record_office_edit(client: Client, data: Mapping[str, Any]) -> list[str]:
    """Call with an office edit's fields BEFORE applying them: it locks only the fields whose value
    the edit actually changes, and returns their names. The office's edit form sends every field
    on every save, so locking every key sent would freeze the whole profile on the first save.
    An empty string and a null count as the same blank value."""
    changed = []
    for key, value in data.items():
        name = LOCK_ALIASES.get(key, key)
        if name not in PROFILE_FIELDS or not hasattr(client, name) or (value is None and name in NOT_BLANKABLE):
            continue
        if not _same(getattr(client, name), value):
            changed.append(name)
    lock_fields(client, *changed)
    return changed


def is_locked(client: Client, name: str) -> bool:
    locked = {LOCK_ALIASES.get(n, n) for n in (client.locked_fields or [])}
    return name in locked


def tax_status(text: str) -> str | None:
    if not text:
        return None
    if text.strip() in TAX_CODES:
        return TAX_CODES[text.strip()]
    lower = text.lower()
    for word, value in TAX_WORDS:
        if word in lower:
            return value
    return text.strip().title()[:30]


def kyc_status(text: str) -> str | None:
    """verified | pending | on_hold | rejected, or None when the text says nothing we know."""
    if not text:
        return None
    whole = text.strip().lower()
    if whole in ("y", "yes", "k", "ok", "v"):
        return "verified"
    if whole in ("n", "no", "p"):
        return "pending"
    padded = words(text)
    for value, phrases in KYC_WORDS:
        if any(f" {p} " in padded for p in phrases):
            return value
    return None



YES = ("Y", "YES", "1", "TRUE", "T")
OPT_OUT_WORDS = (" opt out ", " opted out ", " optout ", " optedout ", " not opted ", " declined ")


def nomination(nominee_named: bool, optout: str, flag: str) -> str | None:
    """'registered', 'opted_out' or None (the row does not say). ASSUMED, no real file seen: a named nominee
    means registered; an opt-out column (NOM_OPTOUT) reading Y / YES / 1 / TRUE means opted out; a nomination
    flag (NOMINATION_FLAG, NOM_FLAG, 'Nomination Opted') reading Y means registered, and only words that say
    opt-out ("Opted out", "O") mean opted out: a bare N may just mean none recorded yet."""
    if nominee_named:
        return "registered"
    if optout.strip().upper() in YES or any(w in words(optout) for w in OPT_OUT_WORDS):
        return "opted_out"
    upper = flag.strip().upper()
    if upper == "O" or any(w in words(flag) for w in OPT_OUT_WORDS):
        return "opted_out"
    if upper in YES or upper in ("REGISTERED", "OPTED IN", "OPTED"):
        return "registered"
    return None


def age_on(dob: date | None, day: date) -> int | None:
    if dob is None:
        return None
    return day.year - dob.year - ((day.month, day.day) < (dob.month, dob.day))


def clip(text: str, size: int) -> str | None:
    return text.strip()[:size] or None


# ---------------------------------------------------------------- one row

class MasterImport:
    def __init__(self, db: Session, firm_id: int, rta: str, columns: Columns, resolve: ResolveScheme | None,
                 result: ImportResult, as_on: date | None = None):
        self.db, self.firm_id, self.rta, self.c, self.result = db, firm_id, rta, columns, result
        self.as_on = as_on  # the file's date, for the folio details compliance keeps
        self.schemes = Schemes(db, resolve)
        self.firm = FirmLookups(db, firm_id)
        self.today = date.today()
        self.guardian_id: int | None = None  # set while a minor's row is read
        self.no_pii = False  # set while a row of an erased investor is read: write no personal field

    # -- investors erased at their request

    def erased(self, *, pan: str = "", folio_no: str = "") -> ErasedSubject | None:
        """The suppression entry for the row's PAN, or (only for a row with no PAN) its folio."""
        from ..data_erasure import suppressed

        if pan:
            return suppressed(self.db, self.firm_id, pan=pan)
        if folio_no:
            return suppressed(self.db, self.firm_id, folio_no=folio_no)
        return None

    def erased_record(self, entry: ErasedSubject) -> Client:
        """The anonymised record an erasure kept, to file the row under without personal data;
        raises ErasedInvestor when the investor was deleted outright."""
        client = self.db.get(Client, entry.client_id) if entry.client_id else None
        if client is None or client.firm_id != self.firm_id:
            raise ErasedInvestor
        self.no_pii = True
        return client

    def is_erased_record(self, client: Client) -> bool:
        return self.db.scalar(select(ErasedSubject.id).where(ErasedSubject.firm_id == self.firm_id,
                                                             ErasedSubject.client_id == client.id).limit(1)) is not None

    # -- who the row is about

    def is_minor(self, row: Row, pan: str, guardian_pan: str, dob: date | None) -> bool:
        if tax_status(self.c.text(row, "tax_status")) == "Minor":
            return True
        has_guardian = bool(guardian_pan or self.c.text(row, "guardian_name"))
        if not has_guardian:
            return False
        age = age_on(dob, self.today)
        return (age is not None and age < 18) or not pan or pan == guardian_pan

    def guardian(self, row: Row, guardian_pan: str) -> tuple[Client, bool]:
        """The guardian by their own PAN (from the guardian PAN column, or the PAN column of a row
        that names no other guardian), created from the row's guardian name when missing."""
        found = self.firm.client_by_pan(guardian_pan)
        if found:
            return found, False
        name = self.c.text(row, "guardian_name")
        if len(name) < 2:
            raise RowError(f"guardian PAN {guardian_pan} is not a client yet and the row has no guardian name")
        guardian = Client(firm_id=self.firm_id, name=name[:160], pan=guardian_pan,
                          arn_id=self.firm.arn_for(self.c.text(row, "broker")))
        self.db.add(guardian)
        self.db.flush()
        self.result.bump("clients_created")
        self.result.warn(row.number, f"new client {guardian.name} ({guardian_pan}), guardian of a minor")
        return guardian, True

    def guardian_by_name(self, name: str) -> Client | None:
        """A guardian named on the row without a PAN: the one adult client of the firm with that name."""
        key = name_key(name)
        if len(key) < 2:
            return None
        spaced = func.upper(func.regexp_replace(func.trim(Client.name), r"\s+", " ", "g"))
        found = list(self.db.scalars(select(Client).where(Client.firm_id == self.firm_id, spaced == key,
                                                          Client.guardian_client_id.is_(None)).limit(2)))
        return found[0] if len(found) == 1 else None

    def minor_under(self, guardian: Client, name: str, dob: date | None) -> Client | None:
        """The guardian's minor with this name: the one with the same date of birth, or, when the row
        or the stored record has no date of birth, the only one with the name."""
        kids = [k for k in self.db.scalars(select(Client).where(Client.firm_id == self.firm_id,
                                                                 Client.guardian_client_id == guardian.id)
                                           .order_by(Client.id)) if name_key(k.name) == name_key(name)]
        exact = [k for k in kids if k.dob == dob]
        if exact:
            return exact[0]
        loose = [k for k in kids if dob is None or k.dob is None]
        return loose[0] if len(loose) == 1 else None

    def minor(self, row: Row, name: str, pan: str, guardian_pan: str, dob: date | None) -> tuple[Client, bool]:
        """A minor's own client record. The row's PAN is the guardian's only when the guardian PAN
        column is blank and the row names no guardian (older folios carry the guardian's PAN under
        the minor's name); a PAN that differs from the guardian's is the minor's own (minors have
        had their own PANs on folios since 2023), and is never given to the guardian."""
        guardian_name = self.c.text(row, "guardian_name")
        if guardian_name and name_key(guardian_name) == name_key(name):
            raise RowError(f"the row names {name} as both the investor and the guardian")
        own_pan = pan if pan and pan != guardian_pan else ""
        if not guardian_pan and pan and not guardian_name:
            guardian_pan, own_pan = pan, ""
        if own_pan and (entry := self.erased(pan=own_pan)):
            return self.erased_record(entry), False  # the minor themself was erased
        if guardian_pan and (entry := self.erased(pan=guardian_pan)):
            # the guardian was erased: neither created nor linked, and the row's contact details (the
            # guardian's, as often as not) are not written; a minor the firm holds by their own PAN keeps
            # the row, otherwise it goes the way of the guardian's PAN
            self.no_pii = True
            found = self.firm.client_by_pan(own_pan) if own_pan else None
            return (found, False) if found is not None else (self.erased_record(entry), False)
        guardian: Client | None = None
        if guardian_pan:
            guardian, _ = self.guardian(row, guardian_pan)
        elif guardian_name:
            guardian = self.guardian_by_name(guardian_name)
        if guardian is None and not own_pan:
            raise RowError(f"minor {name or '(no name)'} with no guardian PAN, and the firm has no single client named "
                           f"{guardian_name or 'as the guardian'} to link to")
        found = self.firm.client_by_pan(own_pan) if own_pan else None
        if found is not None and guardian is not None and found.id == guardian.id:
            raise RowError(f"PAN {own_pan} is both the minor's and the guardian's")
        if found is None and guardian is not None:
            found = self.minor_under(guardian, name, dob)
        self.guardian_id = guardian.id if guardian else None
        if guardian is None:
            self.result.warn(row.number, f"minor {name}: guardian {guardian_name or '(no name)'} has no PAN on the row "
                                         "and is not a client of the firm; the minor is not linked to a guardian")
        if found:
            if own_pan and not found.pan and not self.firm.client_by_pan(own_pan):
                found.pan = own_pan
            return found, False
        if len(name) < 2:
            raise RowError("minor with no name on the row")
        minor = Client(firm_id=self.firm_id, name=name[:160], pan=own_pan or None, dob=dob, tax_status="Minor",
                       guardian_client_id=guardian.id if guardian else None,
                       family_id=guardian.family_id if guardian else None,
                       arn_id=guardian.arn_id if guardian else self.firm.arn_for(self.c.text(row, "broker")))
        self.db.add(minor)
        self.db.flush()
        self.result.bump("clients_created")
        self.result.bump("minors_created")
        return minor, True

    def grown_up(self, folio_no: str, name: str, dob: date | None) -> Client | None:
        """A minor on record who now holds this folio as an adult: the folio's one owner is a minor
        (has a guardian) with the same name and, when both are known, the same date of birth."""
        owners = {f.client_id for f in self.firm.folios(folio_no)}
        if len(owners) != 1:
            return None
        owner = self.db.get(Client, owners.pop())
        if owner is None or owner.guardian_client_id is None or name_key(owner.name) != name_key(name):
            return None
        if dob and owner.dob and owner.dob != dob:
            return None
        return owner

    def holder(self, row: Row, name: str, pan: str, folio_no: str, dob: date | None) -> tuple[Client, bool]:
        if pan and (entry := self.erased(pan=pan)):
            return self.erased_record(entry), False
        found = self.firm.client_by_pan(pan)
        if found is None and not pan:
            owners = {f.client_id for f in self.firm.folios(folio_no)}
            if len(owners) == 1:
                found = self.db.get(Client, owners.pop())
                self.no_pii = found is not None and self.is_erased_record(found)
            elif entry := self.erased(folio_no=folio_no):
                return self.erased_record(entry), False
            else:
                raise RowError("no valid PAN on the row and the folio is not known yet")
        if found:
            return found, False
        if grown := self.grown_up(folio_no, name, dob):
            # the registrar has recorded the change from minor to major: same person, own PAN now
            grown.pan = pan
            if not is_locked(grown, "guardian_client_id"):
                grown.guardian_client_id = None
            if not is_locked(grown, "tax_status") and grown.tax_status == "Minor":
                grown.tax_status = "Individual"
            self.result.bump("minors_now_adults")
            self.result.warn(row.number, f"{grown.name} is now an adult with PAN {pan}; their record was updated")
            return grown, False
        if len(name) < 2:
            raise RowError(f"new PAN {pan} but no investor name to create the client with")
        client = Client(firm_id=self.firm_id, name=name[:160], pan=pan, arn_id=self.firm.arn_for(self.c.text(row, "broker")))
        self.db.add(client)
        self.db.flush()
        self.result.bump("clients_created")
        return client, True

    # -- what the row says

    def contact(self, row: Row) -> tuple[str | None, str | None]:
        """The row's email and mobile, cleaned (None when not believable)."""
        email = self.c.text(row, "email").lower()
        mobile = "".join(ch for ch in self.c.text(row, "mobile") if ch.isdigit() or ch == "+")
        return (clip(email, 200) if "@" in email else None), (clip(mobile, 20) if len(mobile) >= 8 else None)

    def folio_details(self, row: Row, client: Client, folio: Folio | None, folio_no: str, pan: str, guardian_pan: str,
                      minor: bool) -> None:
        """What compliance keeps per folio: PAN, guardian PAN, contact and nomination as the registrar has them."""
        email, mobile = self.contact(row)
        if minor:  # as minor() reads it: the PAN column holds the guardian's PAN unless it differs from GUARD_PAN
            if not guardian_pan and pan and not self.c.text(row, "guardian_name"):
                guardian_pan = pan
            pan = pan if pan != guardian_pan else ""
        named = any(self.c.text(row, f"nom{i}_name") for i in (1, 2, 3))
        record_folio_details(
            self.db, self.firm_id, client.id, folio_no, folio_id=folio.id if folio else None, pan=pan or None,
            guardian_pan=(guardian_pan or None) if minor else None, email=email, mobile=mobile,
            nomination=nomination(named, self.c.text(row, "nom_optout"), self.c.text(row, "nom_flag")),
            as_on=self.c.date(row, "as_on") or self.as_on)

    def profile(self, row: Row, minor: bool, guardian_id: int | None) -> dict[str, Any]:
        c = self.c
        address = ", ".join(p for p in (c.text(row, "address1"), c.text(row, "address2"), c.text(row, "address3")) if p)
        email, mobile = self.contact(row)
        values = {
            "address": address or None, "city": clip(c.text(row, "city"), 80), "state": clip(c.text(row, "state"), 80),
            "pincode": clip(c.text(row, "pincode"), 10), "country": clip(c.text(row, "country"), 60),
            "dob": c.date(row, "dob"), "email": email, "mobile": mobile,
            "tax_status": "Minor" if minor else tax_status(c.text(row, "tax_status")),
            "occupation": clip(c.text(row, "occupation"), 80), "kyc_status": kyc_status(c.text(row, "kyc")),
            "guardian_client_id": guardian_id,
        }
        return {k: v for k, v in values.items() if v not in (None, "")}

    def apply_profile(self, client: Client, values: dict[str, Any]) -> bool:
        changed = False
        for name, value in values.items():
            if is_locked(client, name) or getattr(client, name) == value:
                continue
            setattr(client, name, value)
            changed = True
        return changed

    def folio(self, row: Row, client: Client, folio_no: str) -> tuple[Folio | None, bool]:
        mine = [f for f in self.firm.folios(folio_no) if f.client_id == client.id]
        key = SchemeKey(self.rta, self.c.text(row, "product_code"), self.c.text(row, "isin"),
                        self.c.text(row, "amfi_code"), self.c.text(row, "scheme_name"))
        scheme = self.schemes.find(key) if key else None
        if scheme is not None:
            mine = [f for f in mine if f.amc_id == scheme.amc_id] or mine
        changed = False
        folio = mine[0] if mine else None
        if folio is None and (scheme is not None or self.guardian_id):
            others = self.firm.folios(folio_no, scheme.amc_id if scheme else None)
            guardians = [f for f in others if self.guardian_id and f.client_id == self.guardian_id]
            if guardians and (scheme is not None or len(others) == 1):
                # a transaction import filed the minor's folio under the guardian's PAN
                return self.move_to_minor(row, guardians[0], client), True
            if others and scheme is not None:
                self.result.warn(row.number, f"folio {folio_no} belongs to another client of the firm; it was not moved")
                return None, False
        if folio is None and scheme is not None:
            folio = Folio(client_id=client.id, amc_id=scheme.amc_id, folio_no=folio_no,
                          arn_id=self.firm.arn_for(self.c.text(row, "broker")))
            self.db.add(folio)
            self.db.flush()
            self.result.bump("folios_created")
            changed = True
        if folio is not None:
            mode = HOLDING.get(self.c.text(row, "holding_mode").upper())
            if mode and folio.holding_mode != mode:
                folio.holding_mode = mode
                changed = True
        return folio, changed

    def move_to_minor(self, row: Row, folio: Folio, minor: Client) -> Folio:
        """Give the guardian's copy of a minor's folio to the minor, with its transactions, SIPs, and
        the nominees and joint holders recorded for it."""
        guardian_id, folio_no = folio.client_id, folio.folio_no
        folio.client_id = minor.id
        self.db.execute(update(Transaction).where(Transaction.firm_id == self.firm_id, Transaction.folio_id == folio.id)
                        .values(client_id=minor.id))
        self.db.execute(update(Sip).where(Sip.firm_id == self.firm_id, Sip.folio_id == folio.id).values(client_id=minor.id))
        for model in (FolioNominee, FolioJointHolder):
            theirs = (model.firm_id == self.firm_id, model.client_id == guardian_id, model.folio_no == folio_no,
                      or_(model.folio_id == folio.id, model.folio_id.is_(None)))
            taken = select(model.position).where(model.firm_id == self.firm_id, model.client_id == minor.id,
                                                 model.folio_no == folio_no)
            self.db.execute(delete(model).where(*theirs, model.position.in_(taken)))
            self.db.execute(update(model).where(*theirs).values(client_id=minor.id, folio_id=folio.id))
        self.db.flush()
        self.result.bump("folios_moved_to_minor")
        self.result.warn(row.number, f"folio {folio_no} was filed under the guardian; moved to the minor {minor.name} "
                                     "with its transactions and SIPs")
        return folio

    def bank(self, row: Row, client: Client) -> bool:
        if is_locked(client, "bank_accounts"):
            return False
        tail, bank_name = last4(self.c.raw(row, "account_no")), self.c.text(row, "bank_name")
        if not tail or not bank_name:
            return False
        accounts = list(self.db.scalars(select(BankAccount).where(BankAccount.client_id == client.id)))
        same = [a for a in accounts if a.account_no.upper().endswith(tail) and a.bank_name.lower() == bank_name.lower()]
        ifsc = self.c.text(row, "ifsc").upper()[:11]
        kind = ACCOUNT_TYPES.get(self.c.text(row, "account_type").upper())
        if same:
            account, changed = same[0], False
            if ifsc and not account.ifsc:
                account.ifsc, changed = ifsc, True
            return changed
        self.db.add(BankAccount(client_id=client.id, bank_name=bank_name[:120], account_no=f"XXXX{tail}", ifsc=ifsc,
                                account_type=kind or "Savings", is_default=not accounts))
        self.result.bump("bank_accounts_created")
        return True

    def nominees(self, row: Row, client: Client, folio: Folio | None, folio_no: str) -> bool:
        if is_locked(client, "nominees") or not any(f"nom{i}_name" in self.c for i in (1, 2, 3)):
            return False
        existing = {n.position: n for n in self.db.scalars(select(FolioNominee).where(
            FolioNominee.firm_id == self.firm_id, FolioNominee.client_id == client.id, FolioNominee.folio_no == folio_no))}
        changed, present = False, set()
        for i in (1, 2, 3):
            name = self.c.text(row, f"nom{i}_name")
            if not name:
                continue
            present.add(i)
            pct = parse_amount(self.c.raw(row, f"nom{i}_pct"))
            values = {"name": name[:160], "relation": clip(self.c.text(row, f"nom{i}_relation"), 40),
                      "share_pct": pct if pct is not None and Decimal(0) <= pct <= 100 else None,
                      "dob": parse_date(self.c.raw(row, f"nom{i}_dob")),
                      "guardian_name": clip(self.c.text(row, f"nom{i}_guardian"), 160),
                      "folio_id": folio.id if folio else None}
            nominee = existing.get(i)
            if nominee is None:
                self.db.add(FolioNominee(firm_id=self.firm_id, client_id=client.id, folio_no=folio_no, position=i,
                                         source="rta", **values))
                changed = True
                continue
            if nominee.source != "rta":
                continue  # typed in by the office
            for key, value in values.items():
                if value is not None and getattr(nominee, key) != value:
                    setattr(nominee, key, value)
                    changed = True
        stale = [n.id for p, n in existing.items() if p not in present and n.source == "rta"]
        if stale:
            self.db.execute(delete(FolioNominee).where(FolioNominee.id.in_(stale)))
            changed = True
        return changed

    def joint_holders(self, row: Row, client: Client, folio: Folio | None, folio_no: str) -> bool:
        if is_locked(client, "joint_holders") or not any(f"jh{i}_name" in self.c for i in (2, 3)):
            return False
        existing = {j.position: j for j in self.db.scalars(select(FolioJointHolder).where(
            FolioJointHolder.firm_id == self.firm_id, FolioJointHolder.client_id == client.id,
            FolioJointHolder.folio_no == folio_no))}
        changed, present = False, set()
        for i in (2, 3):
            name = self.c.text(row, f"jh{i}_name")
            if not name:
                continue
            present.add(i)
            pan = clean_pan(self.c.raw(row, f"jh{i}_pan"))
            linked = self.firm.client_by_pan(pan) if pan and pan != client.pan else None
            values = {"name": name[:160], "pan": pan or None, "dob": parse_date(self.c.raw(row, f"jh{i}_dob")),
                      "holder_client_id": linked.id if linked else None, "folio_id": folio.id if folio else None}
            holder = existing.get(i)
            if holder is None:
                self.db.add(FolioJointHolder(firm_id=self.firm_id, client_id=client.id, folio_no=folio_no, position=i,
                                             **values))
                changed = True
                continue
            for key, value in values.items():
                if value is not None and getattr(holder, key) != value:
                    setattr(holder, key, value)
                    changed = True
        stale = [j.id for p, j in existing.items() if p not in present]
        if stale:
            self.db.execute(delete(FolioJointHolder).where(FolioJointHolder.id.in_(stale)))
            changed = True
        return changed

    def row(self, row: Row) -> str:
        """created | updated | unchanged, or raises RowError."""
        c = self.c
        folio_no = c.text(row, "folio")
        if not folio_no or len(folio_no) > 30:
            raise RowError("no folio number" if not folio_no else f"folio number '{folio_no[:40]}' is too long")
        name, raw_pan = c.text(row, "name"), c.text(row, "pan").upper()
        pan = clean_pan(raw_pan)
        if raw_pan and not pan:
            raise RowError(f"PAN '{raw_pan[:15]}' is not a valid PAN")
        guardian_pan = clean_pan(c.raw(row, "guardian_pan"))
        dob = c.date(row, "dob")
        minor = self.is_minor(row, pan, guardian_pan, dob)
        self.guardian_id, self.no_pii = None, False
        try:
            if minor:
                client, created = self.minor(row, name, pan, guardian_pan, dob)
            else:
                client, created = self.holder(row, name, pan, folio_no, dob)
        except ErasedInvestor:
            self.result.warn(row.number, ERASED_SKIP)
            self.result.bump("erased_skipped")
            return "unchanged"
        # an erased investor's record takes the folio only: no profile, bank, nominee or joint holder
        changed = False if self.no_pii else self.apply_profile(client, self.profile(row, minor, self.guardian_id))
        folio, folio_changed = self.folio(row, client, folio_no)
        changed |= folio_changed
        if not self.no_pii:
            changed |= self.bank(row, client)
            changed |= self.nominees(row, client, folio, folio_no)
            changed |= self.joint_holders(row, client, folio, folio_no)
            self.folio_details(row, client, folio, folio_no, pan, guardian_pan, minor)
        self.db.flush()
        return "created" if created else "updated" if changed else "unchanged"


def import_master(db: Session, firm_id: int, rta: str, table: Any, resolve_scheme: ResolveScheme | None = None,
                  layout: str | None = None, as_on: date | None = None) -> ImportResult:
    """Import one investor master table for one firm. `table` has `.header` and `.rows`;
    `resolve_scheme(SchemeKey) -> scheme id | Scheme | None` matches a row's scheme (only used to
    find the AMC when a folio has to be created). Pass `layout` (the report code) when known.
    `as_on` is the file's date (a row's own as-on date wins), kept with each folio's details for compliance.
    Holds the firm's import lock until the caller's transaction ends. Flushes, never commits."""
    rta = rta_code(rta)
    result = ImportResult(layout=layout_of(table, layout))
    if result.layout and result.layout not in LAYOUTS[rta]:
        result.warn(0, f"{result.layout} is not an investor master layout for {rta}; read it as one anyway")
    rows = rows_of(table)
    columns = Columns(ALIASES, header_keys(table, rows))
    missing = [label for name, label in (("folio", "folio number"), ("pan", "PAN"), ("name", "investor name"))
               if name not in columns]
    if missing:
        result.error(0, f"Missing column: {', '.join(missing)}. This does not match the {rta} investor master layout "
                        "we know; if the file is right, its headers must be added to the alias table.")
        return result
    lock_firm(db, firm_id)
    work = MasterImport(db, firm_id, rta, columns, resolve_scheme, result, as_on=as_on or date.today())
    run_rows(db, rows, work.row, result)
    return result
