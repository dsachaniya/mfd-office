"""Compliance and data-quality reports: the lists that keep a distributor's book clean and ready for
an inspection. Each report is a list of rows with a client to open (or, for ARNs, the firm's own
codes), read for the firm and the scope of the request only.

    run(db, "pan_missing", Ctx(firm_id, client_ids, arn_id))   -> list of row dicts
    REPORTS["pan_missing"].columns                              -> (key, label) pairs, CSV and screen
    to_csv(report, rows)                                        -> the export, same rows, same order

The rules each report applies (the `about` text says the same on screen):
- pan_missing: no PAN, or one not in the form AAAAA9999A. A minor under 18 whose guardian's PAN is on
  record (the linked guardian's, or the guardian PAN the registrar holds on one of the minor's folios)
  is left out: the folio carries the guardian's PAN.
- kyc_not_validated: KYC not marked verified. Minors under 18 are left out (KYC is the guardian's).
- nominee_missing: a folio bought through the firm with no nominee and no opt-out on record, held by
  an investor who can nominate (an individual, NRI or sole proprietor by tax status; with no tax
  status, a PAN whose fourth letter is P, or no PAN). Minors and every other tax status are left out.
  Only folios the registrar's investor master has covered are listed (a fund house with a nominee
  on record, or one served by the same registrar, or a folio with registrar details): for the others
  it is not known whether a nominee exists. `include_unchecked` lists those too; a note counts them.
- contact_mismatch: the email or mobile the registrar holds on a folio differs from the client's, or
  the client has none. A folio the registrar sent no contact for is not compared.
- minors_near_majority: turns 18 within `days` (90), or has turned 18 and is still recorded as a minor
  (tax status Minor or a guardian linked), or is recorded as a minor with no date of birth.
- txn_without_euin: purchases, SIPs, switch-ins and STP-ins from registrar feeds (source "rta") in
  the firm's folios with no EUIN, newest first, from `since` when given. Reversed rows, opening
  balances (OPEN) and stand-in balance lots (BAL) are left out, and so are CAS imports and manual
  entries, which never carry an EUIN. Once the transaction import keeps the registrar's EUIN
  declaration flag (Transaction.euin_declined), execution-only rows the investor declared are left out.
- arn_expired: an ARN or EUIN past its validity date, running out within `days` (30), or with no
  date on record (an EUIN only when the ARN has one).
- duplicates: clients that look like one person: the same PAN written differently, or the same name
  with the same date of birth, email or mobile (unless each of them has a PAN and the PANs differ).
- folios_without_pan: the registrar holds no PAN on the folio, or, where no registrar details have
  come in, the client has none. A minor's folio is covered by the guardian's PAN (on the folio as
  `guardian_pan`, or the linked guardian client's).
- unit_mismatch: the units the registrar's latest balance gave for a holding, against the units our
  transactions add up to on that date, when they differ by more than 0.001. Balances come from
  `registrar_balances`, written uncapped by the upload pipeline (`record_registrar_balances`).
  Uploads from before that are read from their reconciliation list (cut at 1,000 rows), and a note
  says when any of them was cut. Our units are summed in the database in one query.

Folio contact details and nomination come from `folio_details` (app/model_parts/compliance.py),
filled by the investor master import through `record_folio_details` and by the office recording
an opt-out (`set_nomination`). Nominees themselves are the registrar's `folio_nominees`.
"""

from __future__ import annotations

import calendar
import csv
import io
import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import Date, Integer, Numeric, and_, case, exists, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ..model_parts.compliance import NOMINATION, FolioDetail, RegistrarBalance, RegistrarBalanceFile
from ..model_parts.investor_master import FolioNominee
from ..model_parts.rta_intake import RtaUploadFile
from ..models import TXN_IN, TXN_OUT, Amc, Arn, Client, Family, Folio, Scheme, Transaction
from .rta.transactions import UNIT_TOLERANCE, live

PAN_FORM = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
# Who can make a nomination (SEBI): individuals (resident or NRI) and sole proprietors, by tax status
# and by the PAN's fourth letter (P: a person).
# An allowlist: investor_master keeps a tax status it does not know verbatim ('06', 'Bank', 'Fii',
# 'Government Body', 'Aop/Boi'), and none of those can nominate.
CAN_NOMINATE = re.compile(r"\b(individual|nri|sole)\b")
NOT_INDIVIDUAL = re.compile(r"\bnon[\s-]*individual\b")
NO_EUIN_RAW_TYPES = ("OPEN", "BAL")  # opening balances and stand-in balance lots carry no EUIN
EUIN_TYPES = {"purchase": "Purchase", "sip": "SIP", "switch_in": "Switch in", "stp_in": "STP in"}
KYC_WORDS = {"pending": "Pending", "on_hold": "On hold", "rejected": "Rejected", "": "Not recorded"}
SCREEN_CAP = 2000  # rows sent to the screen; the CSV has them all


@dataclass
class Ctx:
    firm_id: int
    client_ids: list[int] | None = None  # None: the whole firm
    arn_id: int | None = None
    today: date = field(default_factory=date.today)
    days: int | None = None  # look-ahead for minors_near_majority and arn_expired (each has its own default)
    since: date | None = None  # txn_without_euin: from this date
    include_unchecked: bool = False  # nominee_missing: also folios whose registrar master was never loaded
    limit: int | None = None  # a report may stop after this many rows (the screen); counts never do
    cache: dict = field(default_factory=dict, repr=False, compare=False)  # loads shared by the reports of one request


@dataclass(frozen=True)
class Report:
    key: str
    title: str
    about: str
    columns: tuple[tuple[str, str], ...]
    run: Callable[[Session, Ctx], list[dict]]
    target: str = "client"  # what a row links to: client | arn
    default_days: int | None = None
    count: Callable[[Session, Ctx], int] | None = None  # a COUNT in the database, for reports too big to build to count
    notes: Callable[[Session, Ctx], list[str]] | None = None  # what the report could not check, said on the page


# ---------------------------------------------------------------- helpers

def add_years(day: date, years: int) -> date:
    y = day.year + years
    return date(y, day.month, min(day.day, calendar.monthrange(y, day.month)[1]))


def is_erased(c: Client) -> bool:
    """A record kept after the investor was erased (data_erasure.erase_client): nothing to fix on it."""
    return c.name == f"Erased investor {c.id}"


def minor_record(c: Client) -> bool:
    return (c.tax_status or "").strip().lower() == "minor" or c.guardian_client_id is not None


def under_18(c: Client, today: date) -> bool:
    if c.dob is not None:
        return add_years(c.dob, 18) > today
    return minor_record(c)


def valid_pan(pan: str | None) -> bool:
    return bool(pan) and bool(PAN_FORM.match(pan.strip().upper()))


def norm_pan(pan: str | None) -> str:
    return re.sub(r"\s", "", (pan or "").upper())


def norm_email(email: str | None) -> str:
    return (email or "").strip().lower()


def norm_mobile(mobile: str | None) -> str:
    """The last ten digits: '+91 98200 12345' and '09820012345' are the same number."""
    digits = re.sub(r"\D", "", mobile or "")
    return digits[-10:] if len(digits) >= 10 else digits


def norm_name(name: str | None) -> str:
    words = re.sub(r"[^a-z ]+", " ", (name or "").lower()).split()
    return " ".join(w for w in words if w not in ("mr", "mrs", "ms", "miss", "dr", "shri", "smt", "kumari"))


def can_nominate(c: Client) -> bool:
    """A person: the PAN's fourth letter is P (a valid PAN with any other letter is a company, HUF,
    firm, trust and the like, whatever the tax status says: clients default to 'Individual'), and the
    tax status, when there is one, is individual, NRI or sole proprietor."""
    pan = norm_pan(c.pan)
    if valid_pan(pan) and pan[3] != "P":
        return False
    status = (c.tax_status or "").strip().lower()
    return not status or (not NOT_INDIVIDUAL.search(status) and bool(CAN_NOMINATE.search(status)))


def memo(ctx: Ctx, key: Any, load: Callable[[], Any]) -> Any:
    if key not in ctx.cache:
        ctx.cache[key] = load()
    return ctx.cache[key]


def not_erased():
    return Client.name != func.concat("Erased investor ", Client.id)


def iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def num(x: Decimal | float | None, places: int = 2) -> float | None:
    return None if x is None else round(float(x), places)


def scoped_clients(db: Session, ctx: Ctx, *, whole_firm: bool = False) -> list[Client]:
    """The firm's clients the request covers (erased records left out); with an ARN, those on it or
    with a folio under it. `whole_firm` ignores the client and ARN filters. Loaded once per request."""
    def load() -> list[Client]:
        q = select(Client).where(Client.firm_id == ctx.firm_id)
        if not whole_firm and ctx.client_ids is not None:
            q = q.where(Client.id.in_(ctx.client_ids or [-1]))
        if not whole_firm and ctx.arn_id is not None:
            q = q.where(or_(Client.arn_id == ctx.arn_id, exists().where(
                Folio.client_id == Client.id, Folio.arn_id == ctx.arn_id, Folio.held_via == "agent")))
        return [c for c in db.scalars(q.order_by(Client.name, Client.id)) if not is_erased(c)]
    return memo(ctx, ("clients", whole_firm), load)


def scoped_folios(db: Session, ctx: Ctx) -> list[tuple[Folio, Client]]:
    """The firm's own folios (bought through it) the request covers, with their client."""
    def load() -> list[tuple[Folio, Client]]:
        q = (select(Folio, Client).join(Client, Client.id == Folio.client_id)
             .where(Client.firm_id == ctx.firm_id, Folio.held_via == "agent"))
        if ctx.client_ids is not None:
            q = q.where(Client.id.in_(ctx.client_ids or [-1]))
        if ctx.arn_id is not None:
            q = q.where(Folio.arn_id == ctx.arn_id)
        return [(f, c) for f, c in db.execute(q.order_by(Client.name, Client.id, Folio.folio_no)).all() if not is_erased(c)]
    return memo(ctx, "folios", load)


def amc_names(db: Session, ids: Iterable[int]) -> dict[int, str]:
    ids = set(ids)
    return dict(db.execute(select(Amc.id, Amc.name).where(Amc.id.in_(ids))).all()) if ids else {}


def folio_details(db: Session, ctx: Ctx) -> dict[int, FolioDetail]:
    """folio id → its registrar details, matched by folio id or by (client, folio number), for the
    request's folios. Loaded once per request."""
    def load() -> dict[int, FolioDetail]:
        folios = scoped_folios(db, ctx)
        if not folios:
            return {}
        q = select(FolioDetail).where(FolioDetail.firm_id == ctx.firm_id)
        if ctx.client_ids is not None or ctx.arn_id is not None:
            q = q.where(FolioDetail.client_id.in_({c.id for _, c in folios}))
        rows = list(db.scalars(q))
        by_id = {r.folio_id: r for r in rows if r.folio_id}
        by_no = {(r.client_id, r.folio_no): r for r in rows}
        return {f.id: d for f, c in folios if (d := by_id.get(f.id) or by_no.get((c.id, f.folio_no)))}
    return memo(ctx, "details", load)


def guardians(db: Session, ctx: Ctx, clients: Iterable[Client]) -> dict[int, Client]:
    ids = {c.guardian_client_id for c in clients if c.guardian_client_id}
    known = memo(ctx, "guardians", dict)
    missing = ids - known.keys()
    if missing:
        known.update({g.id: g for g in db.scalars(select(Client).where(Client.id.in_(missing)))})
    return {i: known[i] for i in ids if i in known}


def family_names(db: Session, clients: Iterable[Client]) -> dict[int, str]:
    ids = {c.family_id for c in clients if c.family_id}
    return dict(db.execute(select(Family.id, Family.name).where(Family.id.in_(ids))).all()) if ids else {}


def client_row(c: Client) -> dict:
    return {"client_id": c.id, "client": c.name}


# ---------------------------------------------------------------- the reports

def pan_missing(db: Session, ctx: Ctx) -> list[dict]:
    clients = scoped_clients(db, ctx)
    guards = guardians(db, ctx, clients)
    # minors whose folio carries the guardian's PAN (the registrar's GUARD_PAN)
    missing = [c.id for c in clients if not valid_pan(c.pan) and under_18(c, ctx.today)]
    folio_guardian = {cid for cid, pan in db.execute(select(FolioDetail.client_id, FolioDetail.guardian_pan).where(
        FolioDetail.firm_id == ctx.firm_id, FolioDetail.client_id.in_(missing), FolioDetail.guardian_pan.is_not(None)))
        if valid_pan(pan)} if missing else set()
    out = []
    for c in clients:
        if valid_pan(c.pan):
            continue
        minor = under_18(c, ctx.today)
        guardian = guards.get(c.guardian_client_id) if c.guardian_client_id else None
        if minor and ((guardian is not None and valid_pan(guardian.pan)) or c.id in folio_guardian):
            continue
        out.append({**client_row(c), "issue": "PAN not in the right form" if (c.pan or "").strip() else "No PAN",
                    "pan": c.pan, "minor": "Yes" if minor else "No", "email": c.email, "mobile": c.mobile})
    return out


def kyc_not_validated(db: Session, ctx: Ctx) -> list[dict]:
    out = []
    for c in scoped_clients(db, ctx):
        status = (c.kyc_status or "").strip().lower()
        if status == "verified" or under_18(c, ctx.today):
            continue
        out.append({**client_row(c), "pan": c.pan, "kyc_status": KYC_WORDS.get(status, status.replace("_", " ").capitalize()),
                    "email": c.email, "mobile": c.mobile})
    return out


def registrar_checked_amcs(db: Session, ctx: Ctx) -> set[int]:
    """Fund houses whose investor master has brought nominees in (the alerts' rule)."""
    from .alerts.providers.renewals import covered_amcs

    return memo(ctx, "checked_amcs", lambda: covered_amcs(SimpleNamespace(db=db, firm_id=ctx.firm_id)))


def _nominees(db: Session, ctx: Ctx) -> dict:
    """Folios with no nominee and no opt-out on record, split by whether the registrar's investor
    master has covered them; and how many folios were left out as held by someone who cannot nominate."""
    def load() -> dict:
        adults = [(f, c) for f, c in scoped_folios(db, ctx) if not under_18(c, ctx.today) and not minor_record(c)]
        folios = [(f, c) for f, c in adults if can_nominate(c)]
        out = {"rows": [], "unchecked": 0, "cannot_nominate": len(adults) - len(folios)}
        if not folios:
            return out
        named_ids, named_nos = set(), set()
        q = select(FolioNominee.folio_id, FolioNominee.client_id, FolioNominee.folio_no).where(FolioNominee.firm_id == ctx.firm_id)
        if ctx.client_ids is not None or ctx.arn_id is not None:
            q = q.where(FolioNominee.client_id.in_({c.id for _, c in folios}))
        for folio_id, client_id, folio_no in db.execute(q):
            if folio_id:
                named_ids.add(folio_id)
            named_nos.add((client_id, folio_no))
        details = folio_details(db, ctx)
        amcs = amc_names(db, {f.amc_id for f, _ in folios})
        checked = registrar_checked_amcs(db, ctx)
        for f, c in folios:
            if f.id in named_ids or (c.id, f.folio_no) in named_nos:
                continue
            d = details.get(f.id)
            if d is not None and d.nomination in NOMINATION:
                continue
            covered = f.amc_id in checked or (d is not None and d.source == "rta")
            out["unchecked"] += not covered
            out["rows"].append((covered, {**client_row(c), "folio_id": f.id, "folio_no": f.folio_no, "amc": amcs.get(f.amc_id),
                                          "holding_mode": f.holding_mode,
                                          "registrar_checked": "Yes" if covered else "No investor master loaded"}))
        return out
    return memo(ctx, "nominees", load)


def nominee_missing(db: Session, ctx: Ctx) -> list[dict]:
    return [row for covered, row in _nominees(db, ctx)["rows"] if covered or ctx.include_unchecked]


def nominee_notes(db: Session, ctx: Ctx) -> list[str]:
    n = _nominees(db, ctx)
    notes = []
    if n["unchecked"] and not ctx.include_unchecked:
        notes.append(f"{plural(n['unchecked'], 'folio')} not checked: the registrar's investor master for their fund house "
                     "has not been loaded, so a nominee may be on record. Load it under RTA files, or include them in the list.")
    if n["cannot_nominate"]:
        notes.append(f"{plural(n['cannot_nominate'], 'folio')} left out: held by investors who are not individuals, "
                     "NRIs or sole proprietors by tax status or PAN (HUFs, companies, trusts, banks and the like cannot "
                     "nominate).")
    return notes


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def contact_mismatch(db: Session, ctx: Ctx) -> list[dict]:
    folios = scoped_folios(db, ctx)
    details = folio_details(db, ctx)
    out = []
    for f, c in folios:
        d = details.get(f.id)
        if d is None:
            continue
        for what, on_folio, on_client, same in (
            ("Email", d.email, c.email, lambda a, b: norm_email(a) == norm_email(b)),
            ("Mobile", d.mobile, c.mobile, lambda a, b: norm_mobile(a) == norm_mobile(b)),
        ):
            if not (on_folio or "").strip() or ((on_client or "").strip() and same(on_folio, on_client)):
                continue
            out.append({**client_row(c), "folio_id": f.id, "folio_no": f.folio_no, "field": what,
                        "on_folio": on_folio, "on_client": on_client or None, "as_on": iso(d.as_on)})
    return out


def minors_near_majority(db: Session, ctx: Ctx) -> list[dict]:
    days = ctx.days if ctx.days is not None else 90
    clients = scoped_clients(db, ctx)
    guards = guardians(db, ctx, clients)
    out = []
    for c in clients:
        recorded = minor_record(c)
        guardian = guards.get(c.guardian_client_id) if c.guardian_client_id else None
        base = {**client_row(c), "dob": iso(c.dob), "tax_status": c.tax_status, "guardian": guardian.name if guardian else None}
        if c.dob is None:
            if recorded:
                out.append({**base, "turns_18": None, "days_left": None,
                            "status": "Recorded as a minor with no date of birth"})
            continue
        turns = add_years(c.dob, 18)
        left = (turns - ctx.today).days
        if 0 < left <= days:
            status = f"Turns 18 in {left} day{'s' if left != 1 else ''}"
        elif left <= 0 and recorded:
            status = "Turned 18; still recorded as a minor"
        else:
            continue
        out.append({**base, "turns_18": iso(turns), "days_left": left, "status": status})
    return sorted(out, key=lambda r: (r["turns_18"] is None, r["turns_18"] or "", r["client"]))


def _euin_filters(ctx: Ctx) -> list:
    where = [Transaction.firm_id == ctx.firm_id, Client.firm_id == ctx.firm_id, Folio.held_via == "agent",
             Transaction.source == "rta", Transaction.type.in_(EUIN_TYPES), live(),
             or_(Transaction.raw_type.is_(None), func.upper(func.trim(Transaction.raw_type)).not_in(NO_EUIN_RAW_TYPES)),
             func.coalesce(func.trim(Transaction.euin), "") == ""]
    declined = getattr(Transaction, "euin_declined", None)  # once the import keeps the registrar's EUIN declaration flag
    if declined is not None:
        where.append(declined.is_not(True))
    if ctx.client_ids is not None:
        where.append(Transaction.client_id.in_(ctx.client_ids or [-1]))
    if ctx.arn_id is not None:
        where.append(Folio.arn_id == ctx.arn_id)
    if ctx.since is not None:
        where.append(Transaction.date >= ctx.since)
    return where


def txn_without_euin(db: Session, ctx: Ctx) -> list[dict]:
    q = (select(Transaction, Folio.folio_no, Client.name, Scheme.name, Arn.code)
         .join(Folio, Folio.id == Transaction.folio_id).join(Client, Client.id == Transaction.client_id)
         .join(Scheme, Scheme.id == Transaction.scheme_id).outerjoin(Arn, Arn.id == Folio.arn_id)
         .where(*_euin_filters(ctx)).order_by(Transaction.date.desc(), Transaction.id.desc()))
    if ctx.limit is not None:
        q = q.limit(ctx.limit)
    out = []
    for t, folio_no, client, scheme, arn in db.execute(q):
        out.append({"client_id": t.client_id, "client": client, "transaction_id": t.id, "date": iso(t.date),
                    "type": EUIN_TYPES[t.type], "scheme": scheme, "folio_id": t.folio_id, "folio_no": folio_no,
                    "amount": num(t.amount), "arn": arn, "source": t.source})
    return out


def txn_without_euin_count(db: Session, ctx: Ctx) -> int:
    return db.scalar(select(func.count(Transaction.id)).select_from(Transaction)
                     .join(Folio, Folio.id == Transaction.folio_id).join(Client, Client.id == Transaction.client_id)
                     .where(*_euin_filters(ctx))) or 0


def arn_expired(db: Session, ctx: Ctx) -> list[dict]:
    days = ctx.days if ctx.days is not None else 30
    q = select(Arn).where(Arn.firm_id == ctx.firm_id)
    if ctx.arn_id is not None:
        q = q.where(Arn.id == ctx.arn_id)
    arns = list(db.scalars(q.order_by(Arn.is_primary.desc(), Arn.code)))
    counts = dict(db.execute(select(Client.arn_id, func.count()).where(Client.firm_id == ctx.firm_id, Client.arn_id.in_(
        [a.id for a in arns] or [-1])).group_by(Client.arn_id)).all())
    out = []
    for a in arns:
        checks = [("ARN", a.code, a.valid_till)]
        if (a.euin or "").strip():
            checks.append(("EUIN", a.euin, a.euin_valid_till))
        for what, code, till in checks:
            if till is None:
                status, left = "No expiry date on record", None
            else:
                left = (till - ctx.today).days
                if left < 0:
                    status = f"Expired {-left} day{'s' if left != -1 else ''} ago"
                elif left <= days:
                    status = "Expires today" if left == 0 else f"Expires in {left} day{'s' if left != 1 else ''}"
                else:
                    continue
            out.append({"arn_id": a.id, "arn": a.code, "holder": a.holder_name, "what": what, "code": code,
                        "valid_till": iso(till), "days_left": left, "status": status, "clients": counts.get(a.id, 0)})
    return out


def duplicates(db: Session, ctx: Ctx) -> list[dict]:
    """Groups are found across the whole firm; a group is listed when one of its clients is in scope."""
    every = scoped_clients(db, ctx, whole_firm=True)
    in_scope = {c.id for c in scoped_clients(db, ctx)}
    parent = {c.id: c.id for c in every}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    links: list[tuple[list[Client], str]] = []
    keyed: dict[tuple[str, Any], list[Client]] = defaultdict(list)
    for c in every:
        if norm_pan(c.pan):
            keyed[("Same PAN", norm_pan(c.pan))].append(c)
        name = norm_name(c.name)
        if not name:
            continue
        if c.dob:
            keyed[("Same name and date of birth", (name, c.dob))].append(c)
        if norm_email(c.email):
            keyed[("Same name and email", (name, norm_email(c.email)))].append(c)
        if len(norm_mobile(c.mobile)) == 10:
            keyed[("Same name and mobile", (name, norm_mobile(c.mobile)))].append(c)
    for (label, _), members in keyed.items():
        if len(members) < 2:
            continue
        if label != "Same PAN":
            pans = [norm_pan(m.pan) for m in members if valid_pan(m.pan)]
            if len(pans) == len(members) and len(set(pans)) == len(pans):
                continue  # each has a PAN of their own: different people with the same name
        links.append((members, label))
        for m in members[1:]:
            parent[find(m.id)] = find(members[0].id)
    groups: dict[int, list[Client]] = defaultdict(list)
    for c in every:
        groups[find(c.id)].append(c)
    labels: dict[int, set[str]] = defaultdict(set)
    for members, label in links:
        labels[find(members[0].id)].add(label)
    fams = family_names(db, every)
    out = []
    number = 0
    for root, members in sorted(groups.items(), key=lambda g: (norm_name(g[1][0].name), g[0])):
        if len(members) < 2 or not any(m.id in in_scope for m in members):
            continue
        number += 1
        why = "; ".join(sorted(labels[root]))
        for m in sorted(members, key=lambda m: m.id):
            out.append({"group": number, "match": why, **client_row(m), "pan": m.pan, "dob": iso(m.dob), "email": m.email,
                        "mobile": m.mobile, "family": fams.get(m.family_id) if m.family_id else None})
    return out


def folios_without_pan(db: Session, ctx: Ctx) -> list[dict]:
    folios = scoped_folios(db, ctx)
    details = folio_details(db, ctx)
    guards = guardians(db, ctx, [c for _, c in folios])
    amcs = amc_names(db, {f.amc_id for f, _ in folios})
    out = []
    for f, c in folios:
        d = details.get(f.id)
        guardian = guards.get(c.guardian_client_id) if c.guardian_client_id else None
        minor = under_18(c, ctx.today) or minor_record(c)
        guardian_has_pan = guardian is not None and valid_pan(guardian.pan)
        if d is not None:
            if valid_pan(d.pan):
                continue
            # the registrar files a minor's folio with no first-holder PAN and the guardian's in its own field
            if minor and (valid_pan(d.guardian_pan) or guardian_has_pan):
                continue
            issue = "The registrar holds no PAN on this folio" if not (d.pan or "").strip() else "The folio's PAN is not in the right form"
        else:
            if valid_pan(c.pan) or (under_18(c, ctx.today) and guardian_has_pan):
                continue
            issue = "No PAN on the client or the folio"
        out.append({**client_row(c), "folio_id": f.id, "folio_no": f.folio_no, "amc": amcs.get(f.amc_id),
                    "folio_pan": d.pan if d is not None else None, "client_pan": c.pan, "issue": issue})
    return out


# ---- unit mismatch: balances from registrar_balances, and (for uploads from before it) the capped lists

_LEGACY_BALANCES = text("""
    SELECT DISTINCT ON (folio_id, scheme_id) folio_id, scheme_id, as_on, units, upload_id FROM (
        SELECT (e->>'folio_id')::int AS folio_id, (e->>'scheme_id')::int AS scheme_id,
               NULLIF(e->>'as_on', '')::date AS as_on, (e->>'file_units')::numeric AS units, f.upload_id
        FROM rta_upload_files f
        CROSS JOIN LATERAL json_array_elements(f.result->'reconciliation') AS e
        WHERE f.firm_id = :firm_id
          AND json_typeof(f.result->'reconciliation') = 'array'
          AND NOT EXISTS (SELECT 1 FROM registrar_balance_files r WHERE r.upload_id = f.upload_id)
          AND e->>'file_units' IS NOT NULL AND e->>'folio_id' IS NOT NULL AND e->>'scheme_id' IS NOT NULL
    ) rows
    WHERE NOT EXISTS (SELECT 1 FROM registrar_balances b
                      WHERE b.firm_id = :firm_id AND b.folio_id = rows.folio_id AND b.scheme_id = rows.scheme_id)
    ORDER BY folio_id, scheme_id, as_on DESC NULLS LAST, upload_id DESC
""").columns(folio_id=Integer, scheme_id=Integer, as_on=Date, units=Numeric(18, 4), upload_id=Integer)


def _signed_units():
    return case((Transaction.type.in_(TXN_IN), Transaction.units), (Transaction.type.in_(TXN_OUT), -Transaction.units),
                else_=0)


def _unit_select(ctx: Ctx, legacy: bool):
    """Holdings whose registrar balance differs from our units on the balance's date, as one query:
    our units are a correlated sum over the holding's live transactions."""
    if legacy:
        src = _LEGACY_BALANCES.bindparams(firm_id=ctx.firm_id).subquery("balances")
        firm_ok = []
    else:
        src = RegistrarBalance.__table__.alias("balances")
        firm_ok = [src.c.firm_id == ctx.firm_id]
    ours = (select(func.coalesce(func.sum(_signed_units()), 0))
            .where(Transaction.firm_id == ctx.firm_id, Transaction.folio_id == src.c.folio_id,
                   Transaction.scheme_id == src.c.scheme_id, live(),
                   or_(src.c.as_on.is_(None), Transaction.date <= src.c.as_on))
            .correlate(src).scalar_subquery())
    where = [*firm_ok, Client.firm_id == ctx.firm_id, Folio.held_via == "agent", not_erased()]
    if ctx.client_ids is not None:
        where.append(Client.id.in_(ctx.client_ids or [-1]))
    if ctx.arn_id is not None:
        where.append(Folio.arn_id == ctx.arn_id)
    inner = (select(src.c.folio_id, src.c.scheme_id, src.c.as_on, src.c.units.label("file_units"), src.c.upload_id,
                    ours.label("our_units"), Folio.folio_no, Client.id.label("client_id"), Client.name.label("client"),
                    Scheme.name.label("scheme"))
             .select_from(src).join(Folio, Folio.id == src.c.folio_id).join(Client, Client.id == Folio.client_id)
             .join(Scheme, Scheme.id == src.c.scheme_id).where(*where).subquery("holdings"))
    return select(inner).where(func.abs(inner.c.our_units - inner.c.file_units) > UNIT_TOLERANCE)


def unit_mismatch(db: Session, ctx: Ctx) -> list[dict]:
    """The latest registrar unit balance of each holding against our units on the same date."""
    out = []
    for legacy in (False, True):
        for r in db.execute(_unit_select(ctx, legacy)).mappings():
            ours, file_units = Decimal(r["our_units"]), Decimal(r["file_units"])
            out.append({"client_id": r["client_id"], "client": r["client"], "folio_id": r["folio_id"], "folio_no": r["folio_no"],
                        "scheme_id": r["scheme_id"], "scheme": r["scheme"], "as_on": iso(r["as_on"]),
                        "file_units": num(file_units, 4), "our_units": num(ours, 4), "difference": num(ours - file_units, 4),
                        "upload_id": r["upload_id"]})
    return sorted(out, key=lambda r: (r["client"] or "", r["folio_no"], r["scheme"] or ""))


def unit_mismatch_count(db: Session, ctx: Ctx) -> int:
    return sum(db.scalar(select(func.count()).select_from(_unit_select(ctx, legacy).subquery())) or 0 for legacy in (False, True))


def unit_notes(db: Session, ctx: Ctx) -> list[str]:
    """Uploads from before registrar_balances whose reconciliation list the pipeline cut short."""
    from .rta.pipeline import RECON_CAP  # here: the pipeline will import this module

    recon = RtaUploadFile.result["reconciliation"]
    recorded = select(RegistrarBalanceFile.upload_id).where(RegistrarBalanceFile.upload_id == RtaUploadFile.upload_id)
    cut = db.scalar(select(func.count()).select_from(RtaUploadFile).where(
        RtaUploadFile.firm_id == ctx.firm_id, ~recorded.exists(), func.json_typeof(recon) == "array",
        func.json_array_length(recon) >= RECON_CAP)) or 0
    if not cut:
        return []
    return [(f"The unit check of {plural(cut, 'registrar file')} stopped at {RECON_CAP:,} holdings, so the holdings after "
             "that are not checked, and a difference from an older file may show for a holding a newer file matched. "
             "Process those files again under RTA files to check every holding.")]


REPORTS: dict[str, Report] = {r.key: r for r in (
    Report("pan_missing", "PAN missing",
           "Clients with no PAN, or one not in the form AAAAA9999A. A minor whose guardian's PAN is on record is left out.",
           (("client", "Client"), ("issue", "Issue"), ("pan", "PAN on record"), ("minor", "Minor"), ("email", "Email"),
            ("mobile", "Mobile")), pan_missing),
    Report("kyc_not_validated", "KYC not validated",
           "Clients whose KYC is not marked verified. Minors under 18 are left out: their KYC is the guardian's.",
           (("client", "Client"), ("pan", "PAN"), ("kyc_status", "KYC status"), ("email", "Email"), ("mobile", "Mobile")),
           kyc_not_validated),
    Report("nominee_missing", "Nominee missing",
           "Folios bought through you with no nominee and no opt-out on record, at fund houses whose registrar investor "
           "master has been loaded. Only individuals, NRIs and sole proprietors can nominate; minors and every other "
           "tax status are left out.",
           (("client", "Client"), ("folio_no", "Folio"), ("amc", "Fund house"), ("holding_mode", "Holding"),
            ("registrar_checked", "Registrar master")), nominee_missing, notes=nominee_notes),
    Report("contact_mismatch", "Folio contact mismatch",
           "The email or mobile the registrar holds on a folio is not the client's. Folios the registrar sent no "
           "contact details for are not compared.",
           (("client", "Client"), ("folio_no", "Folio"), ("field", "Detail"), ("on_folio", "On the folio"),
            ("on_client", "On the client"), ("as_on", "Registrar file of")), contact_mismatch),
    Report("minors_near_majority", "Minors near 18",
           "Minors turning 18 soon, those who have turned 18 and are still recorded as minors, and minors with no "
           "date of birth. Their folios need a change of status from minor to major.",
           (("client", "Client"), ("dob", "Date of birth"), ("turns_18", "Turns 18 on"), ("status", "Status"),
            ("guardian", "Guardian"), ("tax_status", "Tax status")), minors_near_majority, default_days=90),
    Report("txn_without_euin", "Transactions without EUIN",
           "Purchases, SIP instalments, switch-ins and STP-ins in the registrar's feeds for folios bought through you "
           "that carry no EUIN. Reversed rows, opening balances, CAS imports and entries made by hand are left out.",
           (("date", "Date"), ("client", "Client"), ("folio_no", "Folio"), ("scheme", "Scheme"), ("type", "Type"),
            ("amount", "Amount"), ("arn", "ARN"), ("source", "Source")), txn_without_euin, count=txn_without_euin_count),
    Report("arn_expired", "ARN or EUIN expired",
           "Your ARNs and EUINs that have run out, run out soon, or have no validity date on record.",
           (("arn", "ARN"), ("holder", "Holder"), ("what", "Code"), ("code", "Number"), ("valid_till", "Valid till"),
            ("status", "Status"), ("clients", "Clients under it")), arn_expired, target="arn", default_days=30),
    Report("duplicates", "Duplicate PANs or clients",
           "Clients who look like the same person: the same PAN written differently, or the same name with the "
           "same date of birth, email or mobile. Clients whose PANs differ are not matched on the name.",
           (("group", "Group"), ("match", "Match"), ("client", "Client"), ("pan", "PAN"), ("dob", "Date of birth"),
            ("email", "Email"), ("mobile", "Mobile"), ("family", "Family")), duplicates),
    Report("folios_without_pan", "Folios without PAN",
           "Folios bought through you that the registrar holds no PAN on, or, where no registrar details have come "
           "in, whose holder has no PAN. A minor's folio is covered by the guardian's PAN.",
           (("client", "Client"), ("folio_no", "Folio"), ("amc", "Fund house"), ("issue", "Issue"),
            ("folio_pan", "PAN on the folio"), ("client_pan", "Client's PAN")), folios_without_pan),
    Report("unit_mismatch", "Units differ from the registrar",
           "Holdings whose units by our transactions differ from the registrar's latest unit balance (AUM) report "
           "on the same date by more than 0.001.",
           (("client", "Client"), ("folio_no", "Folio"), ("scheme", "Scheme"), ("as_on", "Registrar as on"),
            ("file_units", "Registrar units"), ("our_units", "Our units"), ("difference", "Difference")), unit_mismatch,
           count=unit_mismatch_count, notes=unit_notes),
)}


def run(db: Session, key: str, ctx: Ctx) -> list[dict]:
    return REPORTS[key].run(db, ctx)


def describe(report: Report) -> dict:
    return {"key": report.key, "title": report.title, "about": report.about, "target": report.target,
            "default_days": report.default_days, "columns": [{"key": k, "label": label} for k, label in report.columns]}


def count(db: Session, key: str, ctx: Ctx) -> int:
    report = REPORTS[key]
    return report.count(db, ctx) if report.count else len(report.run(db, ctx))


def notes(db: Session, key: str, ctx: Ctx) -> list[str]:
    report = REPORTS[key]
    return report.notes(db, ctx) if report.notes else []


def summary(db: Session, ctx: Ctx) -> list[dict]:
    """Each report with how many rows it has now. The reports share one load of the clients, folios
    and folio details (ctx.cache); the transaction and unit reports count in the database."""
    return [{**describe(r), "count": count(db, r.key, ctx)} for r in REPORTS.values()]


def _cell(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    # a leading = + - @ would run as a formula in a spreadsheet; numbers stay numbers
    if text[:1] in ("=", "+", "-", "@") and not isinstance(value, int | float):
        return "'" + text
    return text


def to_csv(report: Report, rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow([label for _, label in report.columns] + (["Client ID"] if report.target == "client" else []))
    for r in rows:
        w.writerow([_cell(r.get(k)) for k, _ in report.columns] + ([r.get("client_id")] if report.target == "client" else []))
    return buf.getvalue()


# ---------------------------------------------------------------- writing folio details

def record_folio_details(db: Session, firm_id: int, client_id: int, folio_no: str, *, folio_id: int | None = None,
                         pan: str | None = None, guardian_pan: str | None = None, email: str | None = None,
                         mobile: str | None = None, nomination: str | None = None, as_on: date | None = None,
                         source: str = "rta", user_id: int | None = None) -> FolioDetail:
    """What a registrar (or the office) says about one folio. An empty value never blanks a stored one,
    and a nomination the registrar reports replaces one the office recorded. For a minor's folio pass
    the guardian's PAN (GUARD_PAN) as `guardian_pan`. Flushes; the caller commits."""
    if nomination is not None and nomination not in NOMINATION:
        raise ValueError(f"nomination must be one of {NOMINATION}")
    row = db.scalar(select(FolioDetail).where(FolioDetail.firm_id == firm_id, FolioDetail.client_id == client_id,
                                              FolioDetail.folio_no == folio_no))
    if row is None:
        row = FolioDetail(firm_id=firm_id, client_id=client_id, folio_no=folio_no, source=source)
        db.add(row)
    if folio_id is not None:
        row.folio_id = folio_id
    if source == "rta":
        row.source = "rta"  # the registrar's master has covered this folio
    if (pan or "").strip():
        row.pan = norm_pan(pan)[:10]
    if (guardian_pan or "").strip():
        row.guardian_pan = norm_pan(guardian_pan)[:10]
    if (email or "").strip():
        row.email = email.strip()[:200]
    if (mobile or "").strip():
        row.mobile = mobile.strip()[:20]
    if nomination is not None:
        row.nomination, row.nomination_source = nomination, source
    if as_on is not None:
        row.as_on = as_on
    if user_id is not None:
        row.updated_by = user_id
    db.flush()
    return row


def record_registrar_balances(db: Session, firm_id: int, upload_id: int, reconciliation: Iterable[dict]) -> int:
    """Keep the registrar's unit balance of every holding an upload reported (the pipeline's
    `result.reconciliation` from apply_transactions, before it is cut to RECON_CAP). A holding keeps
    the latest balance by (as on, upload). Also marks the upload as recorded, so the report stops
    reading its capped list. Called once per table of an upload. Flushes; the caller commits."""
    latest: dict[tuple[int, int], dict] = {}
    for r in reconciliation:
        if r.get("file_units") is None or not r.get("folio_id") or not r.get("scheme_id"):
            continue
        as_on = date.fromisoformat(r["as_on"]) if isinstance(r.get("as_on"), str) and r["as_on"] else r.get("as_on") or None
        key = (int(r["folio_id"]), int(r["scheme_id"]))
        row = {"firm_id": firm_id, "folio_id": key[0], "scheme_id": key[1], "as_on": as_on,
               "units": Decimal(str(r["file_units"])), "upload_id": upload_id}
        if key not in latest or (as_on or date.min) >= (latest[key]["as_on"] or date.min):
            latest[key] = row
    rows = list(latest.values())
    table = RegistrarBalance.__table__
    for i in range(0, len(rows), 1000):
        stmt = pg_insert(table).values(rows[i:i + 1000])
        new, old = stmt.excluded, table.c
        newer = or_(func.coalesce(new.as_on, date.min) > func.coalesce(old.as_on, date.min),
                    and_(func.coalesce(new.as_on, date.min) == func.coalesce(old.as_on, date.min), new.upload_id >= old.upload_id))
        db.execute(stmt.on_conflict_do_update(
            index_elements=[old.folio_id, old.scheme_id],
            set_={"as_on": new.as_on, "units": new.units, "upload_id": new.upload_id, "firm_id": new.firm_id,
                  "updated_at": func.now()},
            where=and_(old.firm_id == new.firm_id, newer)))
    mark = pg_insert(RegistrarBalanceFile.__table__).values(upload_id=upload_id, firm_id=firm_id, holdings=len(rows))
    db.execute(mark.on_conflict_do_update(
        index_elements=[RegistrarBalanceFile.__table__.c.upload_id],
        set_={"holdings": RegistrarBalanceFile.__table__.c.holdings + mark.excluded.holdings}))
    db.flush()
    return len(rows)


def detail_of(db: Session, folio: Folio) -> FolioDetail | None:
    """The folio's registrar details, by folio id or by (client, folio number)."""
    return db.scalar(select(FolioDetail).where(FolioDetail.client_id == folio.client_id, or_(
        FolioDetail.folio_id == folio.id, FolioDetail.folio_no == folio.folio_no)).order_by(FolioDetail.id).limit(1))


def folio_nomination(db: Session, folio: Folio) -> str | None:
    row = detail_of(db, folio)
    return row.nomination if row else None


def set_nomination(db: Session, folio: Folio, status: str | None, *, user_id: int | None, note: str | None = None) -> FolioDetail:
    """The office records that a folio's investor opted out of nomination (or registered one, or clears it)."""
    if status is not None and status not in NOMINATION:
        raise ValueError(f"status must be one of {NOMINATION} or empty")
    row = detail_of(db, folio)
    if row is None:
        client = db.get(Client, folio.client_id)
        row = FolioDetail(firm_id=client.firm_id, client_id=folio.client_id, folio_no=folio.folio_no, source="manual")
        db.add(row)
    row.folio_id = folio.id
    row.nomination = status
    row.nomination_source = "manual" if status else None
    row.nomination_note = (note or "").strip()[:200] or None
    row.updated_by = user_id
    db.flush()
    return row


__all__ = ["REPORTS", "SCREEN_CAP", "Ctx", "Report", "count", "describe", "detail_of", "folio_nomination", "notes",
           "record_folio_details", "record_registrar_balances", "run", "set_nomination", "summary", "to_csv"]
