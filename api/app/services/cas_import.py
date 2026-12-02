"""Import an investor's Consolidated Account Statement (CAS).

A CAS from CAMS / KFintech lists every mutual fund folio under a PAN, whoever it was bought
through. That is how an investor shows us what they hold outside this firm. Reading the PDF is in
`app.services.cas_parse` (run in a limited child process); this module writes what was read.

Safe to repeat, and the order statements arrive in does not matter:
- A transaction is known by its content: folio key, ISIN, date, type, amount and units, plus an
  occurrence counter for identical rows on the same day (two SIPs of the same amount). The second
  statement of an overlapping pair adds only what the first did not have. The counter is compared
  with the rows already on file, so rows saved before this key existed are recognised too.
- Missing history is stood in for by a synthetic lot: OPEN (a detailed statement's opening balance,
  units held before its first day) or BAL (a summary statement's balance, units held at the end
  of its day). The lot's ref carries the balance the statement printed (its target). After every
  statement, each lot of the holding is checked against everything else on file before its date,
  oldest first: when the rest already adds up to the target the lot is deleted; otherwise it is
  cut to the difference (a gap between statements), so the units at its date match the statement.
  So a newer statement first and an older one after, adjacent or with a gap, a summary before a
  detailed statement, all end with the units of one full statement.
- Bounced or rejected purchases (REVERSAL) undo the purchase they match, as the registrar import
  does (type and status reversal / reversed); units moved to a segregated portfolio (SEGREGATION)
  come in at no cost. After each fund the units are compared with the statement's closing balance.
- Folios are matched with `app.services.rta.folio.folio_key`, so '1234567/89' from a registrar file
  and '1234567 / 89' on a CAS are one folio. The firm's registrar feed is the record for the funds
  it carries: a fund is skipped (and counted) when the registrar folio has registrar rows for that
  scheme, or the statement shows the firm's own ARN. Other funds in the same folio (a Direct plan,
  a fund bought through another distributor) are imported under a folio of their own marked
  "elsewhere", so the firm's own business is unchanged.
- A folio a statement creates is "held elsewhere" (`held_via = "external"`, the advisor code kept in
  broker_code) unless the statement names the firm's own ARN and the caller trusts that
  (trust_firm_arn, the default). A PDF proves nothing about who sold the fund and an investor can
  upload one, so a caller acting for an investor login passes trust_firm_arn=False: the folio stays
  held elsewhere (with a warning, its platform FIRM_ARN_PLATFORM) until the registrar feed brings the
  fund (rta.transactions then makes it the firm's, history kept), a trusted caller's statement names
  the firm's ARN for it (it then becomes the firm's, history kept, unless it holds other funds or the
  office marked it as held elsewhere) or an office user moves it to the firm through the held_via
  switch (services/corrections, which also sets its ARN).
- A purchase the investor entered by hand (POST /wealth/external-holdings: source "manual", in a
  folio without a number "EXT-…" or in the statement's own folio) gives way to the statement for the
  fund: one dated inside the statement's period (or before it, when the statement holds nothing at
  its start) stops counting (type and status "replaced", as registrar rows replace CAS rows); one
  outside it is moved into the statement's folio, where it stands in for history the statement does
  not show, but only up to the units the statement opens with (one that would go past them stops
  counting too: the opening lot stands for them). When the firm's registrar feed keeps the fund, the
  hand entries up to the statement's end stop counting. Each one is named in the warnings. The
  registrar feed in turn retires hand entries it carries (rta.transactions.retire_cas_rows).

Not yet checked against a wide range of real statements: treat the first real imports as a test
and compare the units with the statement.
"""

from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.orm import Session

from ..models import TXN_IN, TXN_OUT, Arn, Client, Folio, Scheme, Transaction
from ..model_parts.corrections import Correction
from .access import unscoped
from .cas_parse import (  # noqa: F401  (re-exported: callers and tests import them from here)
    CasReadError, is_mfcentral, mfc_type, parse_mfcentral, parse_pdf, pdf_text, to_date,
)
from .rta.folio import folio_key, norm_folio  # noqa: F401  (norm_folio keeps the check digits)
from .rta.transactions import arn_key

# casparser TransactionType name -> our transaction type. Taxes (stamp duty, STT, TDS) and MISC
# rows are left out: they carry no units. A REVERSAL undoes the purchase it matches; units moved
# to a segregated portfolio come in as a "bonus" (units at no cost of their own).
TYPE_MAP = {
    "PURCHASE": "purchase", "PURCHASE_SIP": "sip", "REDEMPTION": "redemption",
    "SWITCH_IN": "switch_in", "SWITCH_IN_MERGER": "switch_in",
    "SWITCH_OUT": "switch_out", "SWITCH_OUT_MERGER": "switch_out",
    "DIVIDEND_PAYOUT": "dividend_payout", "DIVIDEND_REINVEST": "dividend_reinvest",
    "GIFT_IN": "switch_in", "GIFT_OUT": "switch_out",
    "STP_IN": "stp_in", "STP_OUT": "stp_out", "SWP": "swp",
    "REVERSAL": "reversal", "SEGREGATION": "bonus",
}
# kept as raw_type so portfolio.merger_side sees both halves of a scheme merger (the book keeps the old cost)
MERGER_TYPES = ("SWITCH_IN_MERGER", "SWITCH_OUT_MERGER")
ZERO = Decimal(0)
Q2, Q3, Q4 = Decimal("0.01"), Decimal("0.001"), Decimal("0.0001")
TOLERANCE = Decimal("0.01")  # units; statements print 3 decimals and round each row
OPEN, BAL = "OPEN", "BAL"  # raw_type of the lots that stand in for missing history
REVERSAL, REVERSED = "reversal", "reversed"  # as the registrar import saves them (outside TXN_IN / TXN_OUT)
REVERSAL_WINDOW = timedelta(days=60)  # a bounced SIP is reversed within days; never match further back
ELSEWHERE = "elsewhere"
HAND_FOLIO = "EXT-"  # folio number POST /wealth/external-holdings gives a fund entered without one
# the platform of a folio an untrusted statement files under the firm's own ARN: not another distributor's
FIRM_ARN_PLATFORM = "Statement names the firm's ARN"
REPLACED = "replaced"  # as the registrar import retires rows it now carries
LOCK_KEY = 5108  # pg_advisory_xact_lock(LOCK_KEY, firm_id): one statement import at a time per firm


@dataclass
class CasResult:
    folios_added: int = 0
    transactions_added: int = 0
    duplicates: int = 0
    already_with_agent: int = 0  # funds skipped because the firm's registrar data already keeps them
    agent_rows_skipped: int = 0  # the statement rows in those funds
    opening_lots: int = 0
    replaced_lots: int = 0  # OPEN / summary lots the history on file now explains, so deleted
    adjusted_lots: int = 0  # lots cut to the units still missing from the history (a gap between statements)
    balances_updated: int = 0  # summary lots moved to this statement's newer balance
    reversals: int = 0  # bounced or rejected purchases undone
    hand_entries_replaced: int = 0  # purchases entered by hand that the statement now carries
    hand_entries_moved: int = 0  # purchases entered by hand moved into the statement's folio
    skipped: list[str] = field(default_factory=list)  # human-readable reasons
    warnings: list[str] = field(default_factory=list)
    investor: str | None = None
    period: str | None = None
    statement: str | None = None  # CAMS / KFINTECH / NSDL / CDSL / MFCENTRAL / MOCK
    kind: str | None = None  # DETAILED / SUMMARY

    def as_dict(self) -> dict:
        return self.__dict__ | {"skipped": self.skipped[:100], "warnings": self.warnings[:100]}


def lock_imports(db: Session, firm_id: int) -> None:
    """One statement import at a time per firm, until the transaction ends. An import writes into
    any family member's folio (by PAN) and matches folios across the firm, so a lock per investor
    is not enough; an import takes well under a second once the PDF has been read."""
    db.execute(text("SELECT pg_advisory_xact_lock(:a, :b)"), {"a": LOCK_KEY, "b": firm_id})


def elsewhere_folio_no(raw: str) -> str:
    """The folio number for funds held outside the firm in a folio whose registrar feed the firm
    keeps (a Direct plan beside the regular one). The same folio_key, but a folio of its own."""
    norm = norm_folio(raw)[:19]
    return f"{norm}{'' if '/' in norm else '/'} {ELSEWHERE}"


def platform_for(advisor: str | None, name: str | None = None) -> str:
    code = (advisor or "").strip().upper()
    if not code or code in ("DIRECT", "000000-0", "ARN-0000", "0"):
        return "Direct with fund house"
    if name:
        return f"{name.title()} ({code})"[:80]
    if code.startswith("INA"):
        return f"Investment adviser ({code})"
    return f"Other distributor ({code})"


def find_scheme(db: Session, isin: str | None, amfi: str | None) -> Scheme | None:
    if isin:
        scheme = db.scalar(select(Scheme).where(Scheme.isin == isin.strip()).limit(1))
        if scheme:
            return scheme
    if amfi and str(amfi).strip().isdigit():
        return db.scalar(select(Scheme).where(Scheme.amfi_code == int(str(amfi).strip())))
    return None


def _d(value) -> Decimal:
    return Decimal(str(value)) if value not in (None, "") else ZERO


def _enum_name(value) -> str:
    return getattr(value, "name", None) or str(value or "").split(".")[-1]


def content(day: date, kind: str, amount: Decimal, units: Decimal) -> tuple:
    """What a transaction is known by within one folio and scheme."""
    return (day, kind, abs(amount).quantize(Q2, ROUND_HALF_UP), abs(units).quantize(Q3, ROUND_HALF_UP))


def filed_kind(t: Transaction) -> str:
    """The statement type a row on file was saved from (a reversed purchase keeps its own in raw_type)."""
    if t.type == REVERSED and t.raw_type:
        return t.raw_type
    if t.raw_type == "REVERSAL":  # a reversal with no purchase to undo, saved as units going out
        return REVERSAL
    return t.type


def txn_ref(fkey: str, isin: str, key: tuple, occurrence: int) -> str:
    day, kind, amount, units = key
    raw = f"{fkey}|{isin}|{day:%Y%m%d}|{kind}|{amount}|{units}|{occurrence}"
    return "CAS:" + hashlib.sha1(raw.encode()).hexdigest()[:40]


def lot_ref(folio_id: int, isin: str, kind: str, day: date, target: Decimal) -> str:
    """CAS:<kind>:<hash>:<target>. The target (the balance the statement printed) is kept in the ref
    because the lot's own units may be cut to what the history on file does not explain."""
    raw = f"{folio_id}|{isin}|{kind}|{day:%Y%m%d}"
    return f"CAS:{kind}:{hashlib.sha1(raw.encode()).hexdigest()[:24]}:{target.quantize(Q4, ROUND_HALF_UP)}"


def synthetic(t: Transaction) -> str | None:
    """OPEN or BAL for a lot that stands in for missing history (also the refs older imports wrote)."""
    if t.raw_type in (OPEN, BAL):
        return t.raw_type
    ref = t.rta_ref or ""
    if ref.startswith("CAS:") and ":OPEN:" in ref:
        return OPEN
    if ref.startswith("CAS:") and ":BAL:" in ref:
        return BAL
    return None


def lot_target(t: Transaction) -> Decimal:
    """The balance a lot stands for: from its ref, or (lots older imports wrote) its own units."""
    parts = (t.rta_ref or "").split(":")
    if len(parts) == 4:
        try:
            return Decimal(parts[3])
        except InvalidOperation:
            pass
    return signed(t.type, t.units)


def signed(kind: str, units: Decimal) -> Decimal:
    if kind in TXN_IN:
        return abs(units)
    if kind in TXN_OUT:
        return -abs(units)
    return ZERO


def counts(t: Transaction) -> bool:
    return t.rta_status in (None, "ok")


def hand_entered(t: Transaction) -> bool:
    """A purchase the investor typed in (POST /wealth/external-holdings), not an office correction kept locked
    or anything imported."""
    return (t.source == "manual" and t.type == "purchase" and not t.locked and t.rta_ref is None
            and t.upload_id is None and counts(t))


def folio_rows(db: Session, firm_id: int, folio_id: int, scheme_id: int, live: bool = True) -> list[Transaction]:
    q = select(Transaction).where(
        Transaction.firm_id == firm_id, Transaction.folio_id == folio_id, Transaction.scheme_id == scheme_id)
    if live:
        q = q.where(or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok"))
    return list(db.scalars(q.order_by(Transaction.date, Transaction.id)))


def live_rows(db: Session, firm_id: int, folio_id: int, scheme_id: int) -> list[Transaction]:
    return folio_rows(db, firm_id, folio_id, scheme_id)


@dataclass
class Row:
    day: date
    kind: str
    units: Decimal  # as printed (redemptions and reversals may be negative)
    nav: Decimal
    amount: Decimal
    raw_type: str | None = None  # kept for the rows tax needs to tell apart (a scheme merger's two halves)


def statement_rows(txns: list[dict], fallback_nav: Decimal) -> list[Row]:
    rows = []
    for t in txns:
        name = _enum_name(t.get("type"))
        kind = TYPE_MAP.get(name)
        day = to_date(t.get("date"))
        if kind is None or day is None:
            continue
        units, nav, amount = _d(t.get("units")), _d(t.get("nav")), _d(t.get("amount"))
        if kind == "dividend_payout":
            if amount:
                rows.append(Row(day, kind, ZERO, fallback_nav or Decimal(1), amount))
            continue
        if kind == "bonus":  # units moved to a segregated portfolio: their cost stays with the main fund
            if units:
                rows.append(Row(day, kind, units, ZERO, ZERO))
            continue
        if kind == REVERSAL:  # the NAV may be left blank on a reversal; the purchase it undoes has one
            if units:
                rows.append(Row(day, kind, units, nav, amount or abs(units * nav)))
            continue
        if not units or not nav:
            continue
        rows.append(Row(day, kind, units, nav, amount or units * nav, name if name in MERGER_TYPES else None))
    return rows


class _Import:
    def __init__(self, db: Session, client: Client, family: list[Client], result: CasResult, trust_firm_arn: bool = True):
        self.db, self.client, self.result = db, client, result
        self.trust_firm_arn = trust_firm_arn
        self.firm_id = client.firm_id
        self.by_pan = {m.pan.upper(): m for m in family if m.pan}
        self.family_ids = {m.id for m in family}
        self.firm_arns = {a.code.upper().replace("ARN-", ""): a for a in db.scalars(select(Arn).where(Arn.firm_id == self.firm_id))}
        # every folio of the firm by (fund house, folio key), whoever holds it
        # (unscoped: in a relationship manager's request the matching must still see the whole firm)
        self.folios: dict[tuple[int, str], list[Folio]] = defaultdict(list)
        with unscoped(db):
            for fo in db.scalars(select(Folio).join(Client, Client.id == Folio.client_id).where(Client.firm_id == self.firm_id)):
                self.folios[(fo.amc_id, folio_key(fo.folio_no))].append(fo)
        self._rta_owned: dict[int, bool] = {}
        self.period_from = self.period_to = None

    def rta_owned(self, folio: Folio) -> bool:
        """An agent folio the registrar feed keeps: any registrar (or online) row, or no rows at all (a folio
        from the investor master). An agent folio holding only CAS rows was made by an earlier CAS import;
        a row the office entered by hand there does not hand the folio to the feed."""
        if folio.held_via != "agent":
            return False
        if folio.id not in self._rta_owned:
            by_source = dict(self.db.execute(
                select(Transaction.source, func.count()).where(Transaction.folio_id == folio.id).group_by(Transaction.source)).all())
            others = sum(n for source, n in by_source.items() if source in ("rta", "online"))
            self._rta_owned[folio.id] = bool(others) or not by_source.get("cas")
        return self._rta_owned[folio.id]

    def feed_has(self, folio: Folio, scheme_id: int) -> bool:
        """The registrar feed has rows of this scheme in this folio."""
        return bool(self.db.scalar(select(func.count()).select_from(Transaction).where(
            Transaction.folio_id == folio.id, Transaction.scheme_id == scheme_id, Transaction.source.in_(("rta", "online")))))

    def ref_taken(self, refs: list[str]) -> set[str]:
        if not refs:
            return set()
        return set(self.db.scalars(select(Transaction.rta_ref).where(Transaction.firm_id == self.firm_id, Transaction.rta_ref.in_(refs))))

    def add(self, folio: Folio, scheme: Scheme, day: date, kind: str, units: Decimal, nav: Decimal,
            amount: Decimal, ref: str, raw_type: str | None = None) -> Transaction:
        txn = Transaction(
            firm_id=self.firm_id, client_id=folio.client_id, folio_id=folio.id, scheme_id=scheme.id, date=day, type=kind,
            amount=abs(amount).quantize(Q2, ROUND_HALF_UP), units=abs(units).quantize(Q4, ROUND_HALF_UP),
            nav=nav.quantize(Q4, ROUND_HALF_UP), source="cas", rta_ref=ref[:60], raw_type=raw_type,
        )
        self.db.add(txn)
        self.result.transactions_added += 1
        return txn

    # -- one folio of the statement

    def folio(self, cas_folio: dict) -> None:
        pan = (cas_folio.get("PAN") or "").upper()
        owner = self.by_pan.get(pan) if pan else self.client
        if owner is None:
            if self.client.pan:
                self.result.skipped.append(f"Folio {cas_folio.get('folio')}: belongs to PAN {pan[:3]}…, not this investor or their family")
                return
            owner = self.client  # no PAN on file to compare with
        raw_folio = str(cas_folio.get("folio", ""))
        fkey = folio_key(raw_folio)
        if not fkey:
            self.result.skipped.append(f"A folio without a number in {cas_folio.get('amc') or 'the statement'} was left out")
            return
        for cas_scheme in cas_folio.get("schemes") or []:
            self.scheme(owner, raw_folio, fkey, cas_scheme)

    def scheme(self, owner: Client, raw_folio: str, fkey: str, cas_scheme: dict) -> None:
        name = cas_scheme.get("scheme") or cas_scheme.get("isin") or "A fund"
        scheme = find_scheme(self.db, cas_scheme.get("isin"), cas_scheme.get("amfi"))
        if scheme is None:
            self.result.skipped.append(f"{name}: scheme not found by ISIN or AMFI code")
            return
        txns = cas_scheme.get("transactions") or []
        advisor = (cas_scheme.get("advisor") or "").strip().upper()
        own_arn = self.firm_arns.get(advisor.replace("ARN-", "")) if advisor else None
        same = self.folios.get((scheme.amc_id, fkey), [])
        registrar = [f for f in same if self.rta_owned(f)]
        valuation = cas_scheme.get("valuation") or {}
        rows = statement_rows(txns, _d(valuation.get("nav")))
        if registrar and (own_arn or any(self.feed_has(f, scheme.id) for f in registrar)):
            # the firm's registrar data is the record for this fund in this folio, whoever it is filed under
            self.result.already_with_agent += 1
            self.result.agent_rows_skipped += len(txns)
            _, end = self.window(rows)
            self.replace_hand_entries(owner, scheme, name, None, covered_to=to_date(valuation.get("date")) or end)
            return
        if same and not any(f.client_id in self.family_ids for f in same):
            self.result.skipped.append(f"{name}: folio {norm_folio(raw_folio)} is already recorded under another investor")
            return
        mine = [f for f in same if f not in registrar and f.client_id in self.family_ids]
        folio = next((f for f in mine if f.client_id == owner.id), None) or (mine[0] if mine else None)
        if folio is not None and own_arn is not None and self.trust_firm_arn:
            self.claim_for_firm(folio, scheme, own_arn, name)
        if folio is None:
            # a fund the firm's feed does not carry (a Direct plan, another distributor's) in a folio it
            # keeps goes in a folio of its own, held elsewhere, so the firm's own business is unchanged
            elsewhere = bool(registrar)
            # the firm's own only on a trusted caller's word: a statement an investor uploads proves nothing
            agent = bool(own_arn) and not elsewhere and self.trust_firm_arn
            folio = Folio(
                client_id=owner.id, amc_id=scheme.amc_id,
                folio_no=elsewhere_folio_no(raw_folio) if elsewhere else norm_folio(raw_folio)[:30], broker_code=advisor[:30] or None,
                held_via="agent" if agent else "external", arn_id=own_arn.id if agent else None,
                platform=None if agent else FIRM_ARN_PLATFORM if own_arn else (
                    cas_scheme.get("platform") or platform_for(advisor, cas_scheme.get("advisor_name"))),
            )
            if own_arn and not elsewhere and not agent:
                self.result.warnings.append(
                    f"{name}: the statement names the firm's ARN {own_arn.code}. Folio {folio.folio_no} is kept as held "
                    "elsewhere until the registrar feed brings it, or the office marks it as bought through the firm.")
            self.db.add(folio)
            self.db.flush()
            self.folios[(scheme.amc_id, fkey)].append(folio)
            self._rta_owned[folio.id] = False
            self.result.folios_added += 1

        isin = (scheme.isin or cas_scheme.get("isin") or str(scheme.amfi_code)).strip()
        opening, closing = _d(cas_scheme.get("open")), _d(cas_scheme.get("close"))
        printed_close = cas_scheme.get("close")
        if printed_close is None:
            printed_close = cas_scheme.get("close_calculated")
        if not txns and closing > 0 and (self.result.kind == "SUMMARY" or opening <= 0):
            # a balance on one day: hand entries move in and are weighed against it like any other history
            self.replace_hand_entries(owner, scheme, name, folio, covered_to=None)
            self.summary(folio, scheme, isin, name, closing, valuation)
        elif rows or opening > 0:
            start, end = self.window(rows)
            self.replace_hand_entries(owner, scheme, name, folio, covered_from=start, covered_to=end,
                                      nothing_before=opening <= 0, opening=opening)
            self.detailed(folio, scheme, fkey, isin, name, opening, rows, _d(valuation.get("nav")),
                          None if printed_close is None else _d(printed_close))
        self.db.flush()

    def claim_for_firm(self, folio: Folio, scheme: Scheme, own_arn: Arn, name: str) -> None:
        """A trusted caller's statement names the firm's ARN for a folio filed outside the firm only for lack of
        that word (an investor's own upload of a statement naming the firm, or one with the firm's ARN as its
        broker): it becomes the firm's folio, its history kept, unless it holds other funds or the office marked
        it as held elsewhere (a standing held_via correction)."""
        if folio.held_via != "external":
            return
        if arn_key(folio.broker_code or "") != arn_key(own_arn.code) and folio.platform != FIRM_ARN_PLATFORM:
            return
        if self.db.scalar(select(exists().where(
                Transaction.firm_id == self.firm_id, Transaction.folio_id == folio.id, Transaction.scheme_id != scheme.id,
                or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok")))):
            return
        if self.db.scalar(select(exists().where(
                Correction.firm_id == self.firm_id, Correction.kind == "held_via", Correction.undone_at.is_(None),
                Correction.detail["folio_id"].as_integer() == folio.id))):
            return
        folio.held_via, folio.arn_id, folio.platform = "agent", own_arn.id, None
        self.db.flush()
        self._rta_owned[folio.id] = False  # its rows are a statement's until the registrar feed brings the fund
        self.result.warnings.append(f"{name}: the statement names the firm's ARN {own_arn.code}, so folio {folio.folio_no} "
                                    "is now held through the firm, its history kept.")

    def window(self, rows: list[Row]) -> tuple[date, date]:
        """The days a detailed statement covers for a fund: its period, stretched to its own rows."""
        start = to_date(self.period_from)
        first = min((r.day for r in rows), default=None)
        start = min(d for d in (start, first) if d) if (start or first) else date.today()
        end = max([d for d in (to_date(self.period_to), max((r.day for r in rows), default=None)) if d] or [start])
        return start, end

    # -- purchases the investor entered by hand

    def replace_hand_entries(self, owner: Client, scheme: Scheme, name: str, target: Folio | None, *,
                             covered_to: date | None, covered_from: date | None = None, nothing_before: bool = False,
                             opening: Decimal = ZERO) -> None:
        """Hand-entered purchases of this fund in the investor's folios held elsewhere that have no number
        (EXT-…) or are `target`: the ones dated inside [covered_from, covered_to] (from any day when
        nothing_before) stop counting; the others move into `target` (see the module docstring). Before a
        detailed statement that opens with `opening` units, hand entries stand for part of that balance only
        up to it: one that would take them past it (the form asks for the units held, so an entry often holds
        today's total) stops counting too, because the opening lot stands for those units and the excess would
        show up as a sale that never happened."""
        folios = {f.id: f for f in self.db.scalars(select(Folio).where(
            Folio.client_id == owner.id, Folio.amc_id == scheme.amc_id, Folio.held_via == "external"))
            if (f.folio_no or "").upper().startswith(HAND_FOLIO) or (target is not None and f.id == target.id)}
        if not folios:
            return
        rows = [t for t in self.db.scalars(select(Transaction).where(
            Transaction.firm_id == self.firm_id, Transaction.folio_id.in_(folios), Transaction.scheme_id == scheme.id,
            Transaction.source == "manual").order_by(Transaction.date, Transaction.id)) if hand_entered(t)]
        before = ZERO  # units of the hand entries kept before the statement's first day
        for t in rows:
            what = f"{name}: the purchase of {t.units.normalize():f} units on {t.date:%d %b %Y} entered by hand"
            where = folios[t.folio_id].folio_no
            covered = covered_to is not None and t.date <= covered_to and (
                nothing_before or covered_from is None or t.date >= covered_from)
            if (not covered and target is not None and opening > 0 and covered_from is not None and t.date < covered_from
                    and before + t.units > opening + TOLERANCE):
                t.raw_type = (t.raw_type or t.type)[:40]
                t.type, t.rta_status = REPLACED, REPLACED
                self.result.hand_entries_replaced += 1
                self.result.warnings.append(f"{what} (folio {where}) is more than the {opening.normalize():f} units the "
                                            f"statement opens with on {covered_from:%d %b %Y}, so it is replaced by the "
                                            "statement's opening balance and not counted twice.")
                continue
            if not covered and covered_from is not None and t.date < covered_from:
                before += t.units
            if covered:
                t.raw_type = (t.raw_type or t.type)[:40]
                t.type, t.rta_status = REPLACED, REPLACED
                self.result.hand_entries_replaced += 1
                self.result.warnings.append(f"{what} (folio {where}) is replaced by this statement's entries, so it is "
                                            "not counted twice.")
            elif target is not None and t.folio_id != target.id:
                t.folio_id = target.id
                self.result.hand_entries_moved += 1
                self.result.warnings.append(f"{what} (folio {where}) is moved into folio {target.folio_no} from the "
                                            "statement, so it is not counted twice.")
        self.db.flush()

    # -- lots that stand in for missing history

    def put_lot(self, folio: Folio, scheme: Scheme, isin: str, kind: str, day: date, target: Decimal, nav: Decimal,
                amount: Decimal | None = None) -> Transaction:
        """Create the lot, or set the target of this statement's lot saved by an earlier upload."""
        ref = lot_ref(folio.id, isin, kind, day, target)
        for t in folio_rows(self.db, self.firm_id, folio.id, scheme.id):
            if synthetic(t) == kind and t.source == "cas" and t.date == day:
                if t.locked:
                    # corrected by hand: left exactly as it is, and no second lot for the same date (it would
                    # count the units twice, and carry the same ref)
                    self.result.duplicates += 1
                    return t
                if abs(lot_target(t) - target) <= TOLERANCE:
                    self.result.duplicates += 1
                t.rta_ref, t.raw_type = ref, kind
                return t
        lot = self.add(folio, scheme, day, "purchase", target, nav, amount if amount is not None else target * nav, ref, kind)
        self.fresh.add(lot)
        return lot

    def reconcile(self, folio: Folio, scheme: Scheme, name: str) -> None:
        """Make every lot of the holding hold only what the rest of the history on file does not
        explain at its date, oldest first (see the module docstring)."""
        self.db.flush()
        rows = folio_rows(self.db, self.firm_id, folio.id, scheme.id)
        # a locked lot (a manual correction) is never resized or deleted; it still counts as history
        lots = sorted((t for t in rows if synthetic(t) and t.source == "cas" and not t.locked), key=lambda t: (t.date, synthetic(t) == BAL, t.id))
        gone: set[int] = set()
        for lot in lots:
            kind, target = synthetic(lot), lot_target(lot)
            before = [t for t in rows if t is not lot and t.id not in gone
                      and (t.date < lot.date or (kind == BAL and t.date == lot.date and synthetic(t) != BAL))]
            history = sum((signed(t.type, t.units) for t in before), ZERO)
            missing = target - history
            fresh = lot in self.fresh
            if abs(missing) <= TOLERANCE:
                gone.add(lot.id)
                self.db.delete(lot)
                if fresh:  # this statement's own lot, already explained by what is on file
                    self.result.transactions_added -= 1
                    self.result.duplicates += kind == BAL
                else:
                    self.result.replaced_lots += 1
                continue
            if abs(signed(lot.type, lot.units) - missing) > TOLERANCE:
                lot.type = "purchase" if missing > 0 else "redemption"
                lot.units = abs(missing).quantize(Q4, ROUND_HALF_UP)
                lot.amount = (lot.units * lot.nav).quantize(Q2, ROUND_HALF_UP)
                if not fresh:
                    self.result.adjusted_lots += 1
            if fresh and kind == OPEN:
                self.result.opening_lots += 1
            if any(not synthetic(t) for t in before):
                what = "opening balance" if kind == OPEN else "balance"
                self.result.warnings.append(
                    f"{name}: the {what} of {target} units on {lot.date:%d %b %Y} is {abs(missing).quantize(Q3)} units "
                    f"{'more' if missing > 0 else 'less'} than the history here gives. The difference is kept as an "
                    "estimate until a statement covering the missing months is uploaded.")
            elif fresh and kind == OPEN:
                self.result.warnings.append(f"{name}: the statement starts with {target} units already held; their cost is estimated")
            elif fresh:
                self.result.warnings.append(f"{name}: summary statement, so purchase dates are unknown and XIRR is not meaningful")
        self.db.flush()

    # -- a statement with only a closing balance

    def summary(self, folio, scheme, isin, name, closing: Decimal, valuation: dict) -> None:
        day = to_date(valuation.get("date")) or to_date(self.period_to) or date.today()
        cost = _d(valuation.get("cost")) or _d(valuation.get("value"))
        nav = (cost / closing).quantize(Q4, ROUND_HALF_UP) if cost else _d(valuation.get("nav"))
        lots = [t for t in folio_rows(self.db, self.firm_id, folio.id, scheme.id) if synthetic(t) == BAL and t.source == "cas"
                and not t.locked]
        if lots:
            lot, *extra = sorted(lots, key=lambda t: (t.date, t.id), reverse=True)
            for t in extra:  # older imports could leave one per statement date
                self.db.delete(t)
                self.result.replaced_lots += 1
            if day <= lot.date:
                self.result.duplicates += 1
            else:
                # one summary lot per holding, moved to the newest balance
                lot.date, lot.nav = day, nav.quantize(Q4)
                lot.type, lot.units = "purchase", closing.quantize(Q4)
                lot.amount = (cost or closing * nav).quantize(Q2, ROUND_HALF_UP)
                lot.rta_ref, lot.raw_type = lot_ref(folio.id, isin, BAL, day, closing), BAL
                self.result.balances_updated += 1
        else:
            self.put_lot(folio, scheme, isin, BAL, day, closing, nav, cost or closing * nav)
        self.reconcile(folio, scheme, name)

    # -- a statement with transactions

    def detailed(self, folio, scheme, fkey, isin, name, opening: Decimal, rows: list[Row], val_nav: Decimal,
                 closing: Decimal | None) -> None:
        start, end = self.window(rows)

        # every row on file, undone ones too, so a reversed purchase is not added again
        on_file_rows = [t for t in folio_rows(self.db, self.firm_id, folio.id, scheme.id, live=False) if not synthetic(t)]
        on_file = Counter(content(t.date, filed_kind(t), t.amount, t.units) for t in on_file_rows)
        seen: Counter = Counter()
        planned: list[tuple[Row, str]] = []
        for r in rows:
            key = content(r.day, r.kind, r.amount, r.units)
            n = seen[key]
            seen[key] += 1
            if n < on_file[key]:
                self.result.duplicates += 1  # the n-th copy of this row is already on file
                continue
            planned.append((r, txn_ref(fkey, isin, key, n)))
        taken = self.ref_taken([ref for _, ref in planned])
        pool = [t for t in on_file_rows if counts(t)]  # purchases a reversal may undo
        for r, ref in planned:
            if ref in taken:
                self.result.duplicates += 1
                continue
            taken.add(ref)
            if r.kind == REVERSAL:
                self.reverse(folio, scheme, name, r, ref, pool, val_nav)
            else:
                pool.append(self.add(folio, scheme, r.day, r.kind, r.units, r.nav, r.amount, ref, r.raw_type))

        if opening > 0:
            nav = next((r.nav for r in rows if r.nav), val_nav) or ZERO
            self.put_lot(folio, scheme, isin, OPEN, start, opening, nav)
        self.reconcile(folio, scheme, name)

        if closing is not None:
            held = sum((signed(t.type, t.units) for t in folio_rows(self.db, self.firm_id, folio.id, scheme.id) if t.date <= end), ZERO)
            if abs(held - closing) > TOLERANCE:
                self.result.warnings.append(
                    f"{name}: the statement closes with {closing} units on {end:%d %b %Y}, but the entries here give "
                    f"{held.quantize(Q3)}. Some of its rows may not have been read; check this fund against the statement.")

    def reverse(self, folio, scheme, name, r: Row, ref: str, pool: list[Transaction], val_nav: Decimal) -> None:
        """A bounced or rejected purchase: undo the purchase of the same units on or before its date."""
        units = abs(r.units).quantize(Q3, ROUND_HALF_UP)
        matches = [t for t in pool if t.type in TXN_IN and t.source == "cas" and counts(t) and not t.locked and t.date <= r.day and r.day - t.date <= REVERSAL_WINDOW
                   and abs(t.units).quantize(Q3, ROUND_HALF_UP) == units]
        if not matches:
            # its purchase is not on file (it is inside the opening balance): the units still go out
            nav = r.nav or val_nav or Decimal(1)
            self.add(folio, scheme, r.day, "redemption", r.units, nav, r.amount or abs(r.units) * nav, ref, "REVERSAL")
            self.result.reversals += 1
            return
        original = max(matches, key=lambda t: (t.date, t.id or 0))
        rev = self.add(folio, scheme, r.day, REVERSAL, r.units, r.nav or original.nav, r.amount or original.amount, ref)
        rev.rta_status = REVERSAL
        self.db.flush()
        original.raw_type, original.type = original.type, REVERSED
        original.rta_status, original.reversed_by_id = REVERSED, rev.id
        self.result.reversals += 1

    # -- the whole statement

    def run(self, data: dict) -> None:
        info = data.get("investor_info") or {}
        self.result.investor = info.get("name") or None
        period = data.get("statement_period") or {}
        self.period_from, self.period_to = period.get("from") or period.get("from_"), period.get("to")
        if self.period_from or self.period_to:
            self.result.period = f"{self.period_from or '…'} to {self.period_to or '…'}"
        self.result.statement = _enum_name(data.get("file_type")) or None
        self.result.kind = _enum_name(data.get("cas_type")) or None
        self.result.warnings.extend(str(w) for w in (data.get("parse_warnings") or [])[:10])
        self.fresh: set[Transaction] = set()  # lots this statement created
        for cas_folio in data.get("folios") or []:
            self.folio(cas_folio)


def import_cas(db: Session, data: dict, client: Client, family: list[Client], *, trust_firm_arn: bool = True) -> CasResult:
    """Write the statement's folios and transactions under `client` (or the family member whose
    PAN a folio carries). Safe to repeat. Does not commit; call lock_imports first when other
    imports may run at the same time. trust_firm_arn=False (a statement an investor login uploaded):
    a fund it shows under the firm's own ARN is not filed as bought through the firm, only held elsewhere."""
    result = CasResult()
    _Import(db, client, family, result, trust_firm_arn).run(data)
    db.flush()
    return result
