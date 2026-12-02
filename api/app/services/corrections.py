"""Portfolio corrections (P42): what an office fixes by hand when the feeds get it wrong.

- Transactions: add one by hand, edit one, or take one out. A row the office has corrected is
  `locked`: imports leave it alone. An edited registrar row keeps its registrar number (`rta_ref`), so
  reading the same file again finds it and skips the line as a duplicate, and it is detached from its
  upload (`upload_id` cleared), so deleting that upload does not delete the correction. A hand-entered
  row is deleted when taken out; an imported one is retired instead (type and status `replaced`, as
  the importers retire rows), so the next import does not bring it back.
- Transfers (`transfer`): a transmission or gift (or a scheme merger the registrar did not mark) that
  was reported as a sale in one holding and a purchase in another is re-mapped so the units keep their
  original cost and dates. The lots the sale took, first in first out, leave the giver's purchase rows
  (each is shrunk, or retired when wholly taken); the receiver gets one row per lot dated on the lot's own
  purchase date at its own cost; the sale and the purchase are retired. Capital gains
  (services/portfolio.build_book) then show no gain for the giver and the original cost and holding period
  for the receiver. Because the lots are back-dated, a transfer is refused when the receiver's holding has a
  sale (or a statement's opening balance) between the oldest lot and the transfer: that sale's gain would
  change. An ordinary switch between schemes is a sale for tax and is not offered as a transfer.
- Clients (`merge`): a duplicate client is folded into the one kept. Every row that points at the
  duplicate, in any table (read from the foreign keys, so later packages are covered), is moved;
  where the kept client already has the same row (the same folio number at the same fund house, a
  tag, an open consent) the kept client's row wins: folios are combined (their transactions, SIPs
  and goal links move into the kept folio) and other duplicates are dropped. A transaction both folios
  carry (the registrar's copy and a CAS statement's, say) is kept once: the other copy is retired, the
  registrar's copy preferred. The kept client joins
  the duplicate's family when it had none, its blank profile fields are filled from the duplicate,
  and the duplicate is deleted, with its family when that is left empty.
- Folios: move one to another client (`move_folio`), or switch it between held through the firm
  and held elsewhere (`set_held_via`).

Every change is one `Correction` row (model_parts/corrections.py) plus an audit event with before and
after, written in the caller's transaction. The row records each step (`Steps`): an update with the
values before and after, an insert, a delete with the whole row, a foreign key repointed with the ids
it moved. `undo` plays them backwards; undoing a merge is the demerge (the duplicate comes back with
its own id and everything that was moved returns to it). Rows an import wrote into a folio that goes
back to its old client go back with it; rows written since into a folio the merge combined cannot be split,
so the demerge is refused until they are gone. A change cannot be undone while a later
change to any of the same clients stands; undo that first. Values changed after a correction by
something else (an import, an edit on the client page) are kept, and the answer says which.

Nothing here commits; the router does. Each change takes the firm's import lock first
(cas_import.lock_imports), so a registrar or CAS import running at the same moment waits.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Table, and_, delete, exists, func, insert, inspect, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import audit
from ..db import Base
from ..model_parts.corrections import Correction
from ..models import TXN_IN, TXN_OTHER, TXN_OUT, Amc, Client, Family, Folio, Scheme, Transaction, User
from . import portfolio

ZERO = Decimal(0)
Q2, Q4 = Decimal("0.01"), Decimal("0.0001")
TOLERANCE = Decimal("0.001")
TYPES = (*TXN_IN, *TXN_OUT, *TXN_OTHER)
RETIRED = "replaced"
# profile fields a merge copies from the duplicate when the kept client has none
FILL_FIELDS = ("pan", "email", "mobile", "dob", "anniversary", "address", "city", "state", "pincode", "country",
               "occupation", "risk_profile", "arn_id")
KIND_LABEL = {
    "txn_add": "Transaction added", "txn_edit": "Transaction changed", "txn_remove": "Transaction taken out",
    "transfer": "Transfer", "merge": "Clients merged", "folio_move": "Folio moved", "held_via": "Folio switched",
}


class CorrectionSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="CORRECTIONS_")

    # CORRECTIONS_PAIR_WINDOW_DAYS: how far apart a sale and a purchase may be to be offered as a transfer
    pair_window_days: int = 45
    # CORRECTIONS_PAIR_UNIT_TOLERANCE: units of a suggested pair in the same fund may differ by this much
    pair_unit_tolerance: Decimal = Decimal("0.01")


correction_settings = CorrectionSettings()


class CorrectionError(Exception):
    """Something the office should be told, with the HTTP status the router answers with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


# ---------------------------------------------------------------- values in the journal

def enc(v: Any) -> Any:
    """A column value as JSON that `dec` turns back into the same Python value."""
    if isinstance(v, datetime):
        return {"$dt": v.isoformat()}
    if isinstance(v, date):
        return {"$d": v.isoformat()}
    if isinstance(v, Decimal):
        return {"$n": str(v)}
    if isinstance(v, (dict, list)):
        return {"$j": v}
    return v


def dec(v: Any) -> Any:
    if isinstance(v, dict):
        if "$dt" in v:
            return datetime.fromisoformat(v["$dt"])
        if "$d" in v:
            return date.fromisoformat(v["$d"])
        if "$n" in v:
            return Decimal(v["$n"])
        if "$j" in v:
            return v["$j"]
    return v


def enc_row(row: dict) -> dict:
    return {k: enc(v) for k, v in row.items()}


def dec_row(row: dict) -> dict:
    return {k: dec(v) for k, v in row.items()}


# ---------------------------------------------------------------- the schema, read from the metadata

def table_of(name_or_table: Any) -> Table:
    if isinstance(name_or_table, Table):
        return name_or_table
    if isinstance(name_or_table, str):
        return Base.metadata.tables[name_or_table]
    return name_or_table.__table__


def present_tables(db: Session) -> set[str]:
    """Tables that exist in this database (a package's model may be ahead of its migration)."""
    return set(inspect(db.connection()).get_table_names())


def references(target: str, present: set[str]) -> list[tuple[Table, Any]]:
    """(table, column) for every single-column foreign key to `target`.id."""
    out = []
    for table in Base.metadata.sorted_tables:
        if table.name not in present:
            continue
        for fk in table.foreign_keys:
            if fk.column.table.name == target and fk.column.name == "id":
                out.append((table, fk.parent))
    return out


def unique_sets(table: Table, column) -> list[list]:
    """Column lists of the table's unconditional unique rules that include `column`."""
    from sqlalchemy import PrimaryKeyConstraint, UniqueConstraint

    out = []
    for con in table.constraints:
        if isinstance(con, (UniqueConstraint, PrimaryKeyConstraint)) and column.name in con.columns:
            out.append(list(con.columns))
    for index in table.indexes:
        if index.unique and column.name in index.columns and index.dialect_options["postgresql"].get("where") is None:
            out.append(list(index.columns))
    return out


def pk_where(table: Table, pk: dict) -> Any:
    return and_(*(table.c[k] == dec(v) for k, v in pk.items()))


def pk_of(table: Table, row: Any) -> dict:
    m = row._mapping if hasattr(row, "_mapping") else row
    return {c.name: enc(m[c.name]) for c in table.primary_key.columns}


# ---------------------------------------------------------------- recording steps

class Steps:
    """Writes made through Core, each written down so `undo_ops` can play it backwards.

    ORM objects in the session are expired after every write, so read them again (db.get) after a step."""

    def __init__(self, db: Session):
        self.db = db
        self.ops: list[dict] = []
        self._present: set[str] | None = None

    @property
    def present(self) -> set[str]:
        if self._present is None:
            self._present = present_tables(self.db)
        return self._present

    def _done(self) -> None:
        self.db.expire_all()

    def update(self, table: Any, pk: dict, **values) -> dict:
        """Set columns of one row. Returns the values they had."""
        table = table_of(table)
        self.db.flush()
        row = self.db.execute(select(table).where(pk_where(table, pk))).mappings().one_or_none()
        if row is None:
            raise CorrectionError("That row is no longer there.", 409)
        changed = {k: v for k, v in values.items() if row[k] != v or (row[k] is None) != (v is None)}
        if not changed:
            return {}
        before = {k: row[k] for k in changed}
        self.db.execute(update(table).where(pk_where(table, pk)).values(**changed))
        self.ops.append({"op": "update", "table": table.name, "pk": pk, "before": enc_row(before), "after": enc_row(changed)})
        self._done()
        return before

    def insert(self, table: Any, values: dict) -> dict:
        table = table_of(table)
        self.db.flush()
        cols = list(table.primary_key.columns)
        got = self.db.execute(insert(table).values(**values).returning(*cols)).one()
        pk = {c.name: enc(v) for c, v in zip(cols, got, strict=True)}
        row = self.db.execute(select(table).where(pk_where(table, pk))).mappings().one()
        self.ops.append({"op": "insert", "table": table.name, "pk": pk, "row": enc_row(dict(row))})
        self._done()
        return pk

    def delete(self, table: Any, *where) -> int:
        """Delete rows, first moving aside what points at them: rows that would go with them (ON DELETE
        CASCADE) are deleted through here too, and links that would be cleared are cleared through here,
        so the whole of it can be put back."""
        table = table_of(table)
        self.db.flush()
        rows = [dict(r) for r in self.db.execute(select(table).where(*where)).mappings()]
        if not rows:
            return 0
        pkcols = list(table.primary_key.columns)
        if len(pkcols) == 1:
            ids = [r[pkcols[0].name] for r in rows]
            for child, col in references(table.name, self.present):
                ondelete = (next(iter(col.foreign_keys)).ondelete or "").upper()
                if ondelete == "CASCADE":
                    self.delete(child, col.in_(ids), *([~child.c[pkcols[0].name].in_(ids)] if child is table else []))
                else:
                    for i in ids:
                        if ondelete == "SET NULL":
                            self.repoint(child, col, i, None)
                        elif self.db.scalar(select(func.count()).select_from(child).where(col == i)):
                            raise CorrectionError(f"Other records ({child.name}) still point at this one.", 409)
        for r in rows:
            self.ops.append({"op": "delete", "table": table.name, "row": enc_row(r)})
        self.db.execute(delete(table).where(*where))
        self._done()
        return len(rows)

    def repoint(self, table: Any, col, old: Any, new: Any, *where, on_conflict=None) -> int:
        """Point every row whose `col` is `old` (and that matches `where`) at `new`. A row that cannot move
        because `new` already has the same one (a unique rule) goes to `on_conflict(table, pk)`, which by
        default deletes it: what the target already has wins."""
        table = table_of(table)
        col = table.c[col] if isinstance(col, str) else col
        self.db.flush()
        pkcols = list(table.primary_key.columns)
        handle = on_conflict or (lambda t, pk: self.delete(t, pk_where(t, pk)))
        base = [col == old, *where]
        if new is not None:
            clashing: list[tuple] = []
            for cols in unique_sets(table, col):
                other = table.alias("other_row")
                same = [other.c[col.name] == new, *[other.c[c.name] == table.c[c.name] for c in cols if c.name != col.name]]
                clashing += [tuple(r) for r in self.db.execute(select(*pkcols).where(*base, exists().where(*same)))]
            for key in dict.fromkeys(clashing):
                handle(table, {c.name: enc(v) for c, v in zip(pkcols, key, strict=True)})
        rest = list(base)
        moved: list[tuple] = []
        try:
            with self.db.begin_nested():
                moved = [tuple(r) for r in self.db.execute(update(table).where(*rest).values({col.name: new}).returning(*pkcols))]
        except IntegrityError:  # a unique rule only the database knows (a partial index): one row at a time
            moved = []
            for key in [tuple(r) for r in self.db.execute(select(*pkcols).where(*rest))]:
                pk = {c.name: enc(v) for c, v in zip(pkcols, key, strict=True)}
                try:
                    with self.db.begin_nested():
                        self.db.execute(update(table).where(pk_where(table, pk)).values({col.name: new}))
                    moved.append(key)
                except IntegrityError:
                    handle(table, pk)
        if moved:
            self.ops.append({"op": "repoint", "table": table.name, "col": col.name, "old": enc(old), "new": enc(new),
                             "pks": [[enc(v) for v in key] for key in moved]})
        self._done()
        return len(moved)

    def dump(self) -> str:
        return json.dumps(self.ops, separators=(",", ":"))


def _fk_safe(db: Session, table: Table, values: dict) -> dict:
    """Values whose foreign keys still lead somewhere: a link to a row deleted since is cleared."""
    out = dict(values)
    for name, value in values.items():
        if value is None or name not in table.c:
            continue
        for fk in table.c[name].foreign_keys:
            target = fk.column
            if not db.scalar(select(func.count()).select_from(target.table).where(target == value)):
                if table.c[name].nullable:
                    out[name] = None
                else:
                    raise CorrectionError(f"This cannot be undone: a {target.table.name[:-1].replace('_', ' ')} it needs is gone.", 409)
    return out


def undo_ops(db: Session, ops: list[dict]) -> list[str]:
    """Play the steps backwards. Returns notes on values kept because something changed them later."""
    db.flush()
    kept: list[str] = []
    present = present_tables(db)
    for op in reversed(ops):
        if op["op"] not in ("update", "insert", "delete", "repoint"):
            continue  # a note for undo() (`mark`), not a write
        table = table_of(op["table"])
        if op["op"] == "update":
            where = pk_where(table, op["pk"])
            row = db.execute(select(table).where(where)).mappings().one_or_none()
            if row is None:
                continue
            after, before = dec_row(op["after"]), dec_row(op["before"])
            back = {k: before[k] for k, v in after.items() if row[k] == v and (row[k] is None) == (v is None)}
            kept += [f"{table.name}.{k}" for k in after if k not in back]
            if back:
                db.execute(update(table).where(where).values(**_fk_safe(db, table, back)))
        elif op["op"] == "insert":
            where = pk_where(table, op["pk"])
            if not db.scalar(select(func.count()).select_from(table).where(where)):
                continue
            pkcols = list(table.primary_key.columns)
            if len(pkcols) == 1:
                key = dec(op["pk"][pkcols[0].name])
                for child, col in references(table.name, present):
                    cascade = (next(iter(col.foreign_keys)).ondelete or "").upper() == "CASCADE"
                    if cascade and db.scalar(select(func.count()).select_from(child).where(col == key)):
                        raise CorrectionError("This cannot be undone: what it added now has other records under it "
                                              f"({child.name.replace('_', ' ')}). Remove those first.", 409)
            db.execute(delete(table).where(where))
        elif op["op"] == "delete":
            row = dec_row(op["row"])
            pk = {c.name: enc(row[c.name]) for c in table.primary_key.columns}
            if db.scalar(select(func.count()).select_from(table).where(pk_where(table, pk))):
                raise CorrectionError("This cannot be undone: a record it removed has been added back since.", 409)
            try:
                with db.begin_nested():
                    db.execute(insert(table).values(**_fk_safe(db, table, row)))
            except IntegrityError:
                raise CorrectionError("This cannot be undone: a record it removed clashes with one added since.", 409) from None
        elif op["op"] == "repoint":
            col = table.c[op["col"]]
            pkcols = list(table.primary_key.columns)
            keys = [tuple(dec(v) for v in key) for key in op["pks"]]
            new = dec(op["new"])
            for start in range(0, len(keys), 1000):
                chunk = keys[start:start + 1000]
                match = pkcols[0].in_([k[0] for k in chunk]) if len(pkcols) == 1 else tuple_(*pkcols).in_(chunk)
                still = col.is_(None) if new is None else col == new
                try:
                    with db.begin_nested():
                        db.execute(update(table).where(match, still).values({col.name: dec(op["old"])}))
                except IntegrityError:
                    raise CorrectionError("This cannot be undone: records it moved clash with ones added since.", 409) from None
    db.expire_all()
    return kept


# ---------------------------------------------------------------- shared pieces

def lock(db: Session, firm_id: int) -> None:
    from .cas_import import lock_imports

    lock_imports(db, firm_id)


def firm_client(db: Session, firm_id: int, client_id: int) -> Client:
    client = db.get(Client, client_id)
    if client is None or client.firm_id != firm_id:
        raise CorrectionError("Client not found", 404)
    return client


def firm_folio(db: Session, firm_id: int, folio_id: int) -> Folio:
    folio = db.get(Folio, folio_id)
    if folio is None or db.scalar(select(Client.firm_id).where(Client.id == folio.client_id)) != firm_id:
        raise CorrectionError("Folio not found", 404)
    return folio


def firm_txn(db: Session, firm_id: int, txn_id: int) -> Transaction:
    txn = db.get(Transaction, txn_id)
    if txn is None or txn.firm_id != firm_id:
        raise CorrectionError("Transaction not found", 404)
    return txn


def is_live(t: Transaction) -> bool:
    return portfolio.counts(t)


def q2(x: Decimal) -> Decimal:
    return Decimal(x).quantize(Q2, ROUND_HALF_UP)


def q4(x: Decimal) -> Decimal:
    return Decimal(x).quantize(Q4, ROUND_HALF_UP)


def detach(t: Transaction) -> dict:
    """What locking an imported row changes besides the flag: it leaves its upload, so deleting the
    upload does not delete the correction (its rta_ref stays, so a re-import skips it as a duplicate)."""
    return {"locked": True, **({"upload_id": None} if t.upload_id is not None else {})}


def journal(db: Session, request: Any, user: User, kind: str, summary: str, steps: Steps, *, client_id: int | None,
            other_client_id: int | None = None, client_ids: Any = (), detail: dict | None = None,
            before: Any = None, after: Any = None) -> Correction:
    ids = sorted({i for i in (client_id, other_client_id, *client_ids) if i is not None})
    row = Correction(firm_id=user.firm_id, client_id=client_id, other_client_id=other_client_id, kind=kind,
                     summary=summary[:300], client_ids=ids, ops=steps.dump(), detail=detail, created_by=user.id)
    db.add(row)
    db.flush()
    event = audit.record(db, request, f"correction.{kind}", "correction", row.id, before, after, user=user, note=summary)
    row.audit_event_id = event.id
    db.flush()
    return row


def txn_fields(t: Transaction) -> dict:
    return {"date": t.date, "type": t.type, "amount": t.amount, "units": t.units, "nav": t.nav, "scheme_id": t.scheme_id,
            "folio_id": t.folio_id, "stamp_duty": t.stamp_duty, "locked": t.locked, "rta_status": t.rta_status}


def scheme_label(db: Session, scheme_id: int) -> str:
    return db.scalar(select(Scheme.name).where(Scheme.id == scheme_id)) or "a fund"


# ---------------------------------------------------------------- reading

def txn_json(t: Transaction, schemes: dict[int, str], folios: dict[int, str]) -> dict:
    return {
        "id": t.id, "date": t.date.isoformat(), "type": t.type, "raw_type": t.raw_type, "client_id": t.client_id,
        "folio_id": t.folio_id, "folio_no": folios.get(t.folio_id), "scheme_id": t.scheme_id, "scheme": schemes.get(t.scheme_id),
        "amount": round(float(t.amount), 2), "units": round(float(t.units), 4), "nav": round(float(t.nav), 4),
        "stamp_duty": None if t.stamp_duty is None else round(float(t.stamp_duty), 2), "source": t.source,
        "status": t.rta_status or "ok", "counts": is_live(t), "locked": bool(t.locked), "from_upload": t.upload_id is not None,
    }


def ledger(db: Session, firm_id: int, client_id: int) -> dict:
    """One client's folios and every transaction on file, counted or not, for the corrections page."""
    client = firm_client(db, firm_id, client_id)
    folios = list(db.scalars(select(Folio).where(Folio.client_id == client.id).order_by(Folio.folio_no)))
    txns = list(db.scalars(select(Transaction).where(Transaction.firm_id == firm_id, Transaction.client_id == client.id)
                           .order_by(Transaction.date.desc(), Transaction.id.desc()).limit(5000)))
    scheme_ids = {t.scheme_id for t in txns}
    schemes = dict(db.execute(select(Scheme.id, Scheme.name).where(Scheme.id.in_(scheme_ids))).all()) if scheme_ids else {}
    amcs = dict(db.execute(select(Amc.id, Amc.name).where(Amc.id.in_({f.amc_id for f in folios} or {0}))).all())
    counts = defaultdict(int)
    for t in txns:
        counts[t.folio_id] += 1
    folio_nos = {f.id: f.folio_no for f in folios}
    return {
        "client": {"id": client.id, "name": client.name, "pan": client.pan, "family_id": client.family_id},
        "folios": [{"id": f.id, "folio_no": f.folio_no, "amc_id": f.amc_id, "amc": amcs.get(f.amc_id), "held_via": f.held_via,
                    "platform": f.platform, "transactions": counts.get(f.id, 0)} for f in folios],
        "transactions": [txn_json(t, schemes, folio_nos) for t in txns],
    }


# ---------------------------------------------------------------- transactions by hand

@dataclass
class TxnInput:
    date: date
    type: str
    units: Decimal
    amount: Decimal
    scheme_id: int
    nav: Decimal | None = None
    folio_id: int | None = None
    folio_no: str | None = None  # a new folio for the scheme's fund house
    held_via: str = "agent"
    stamp_duty: Decimal | None = None
    locked: bool = True


def _check_numbers(kind: str, units: Decimal, amount: Decimal, when: date) -> None:
    if kind not in TYPES:
        raise CorrectionError("Pick a transaction type from the list.")
    if when > date.today():
        raise CorrectionError("The date cannot be in the future.")
    if amount < 0 or units < 0:
        raise CorrectionError("Units and amount cannot be negative.")
    if kind != "dividend_payout" and units <= 0:
        raise CorrectionError("Units must be more than zero.")


def _nav_of(units: Decimal, amount: Decimal, nav: Decimal | None) -> Decimal:
    if nav is not None and nav > 0:
        return q4(nav)
    return q4(amount / units) if units > 0 else ZERO


def add_transaction(db: Session, request: Any, user: User, client_id: int, body: TxnInput) -> Correction:
    lock(db, user.firm_id)
    client = firm_client(db, user.firm_id, client_id)
    scheme = db.get(Scheme, body.scheme_id)
    if scheme is None:
        raise CorrectionError("Scheme not found")
    _check_numbers(body.type, body.units, body.amount, body.date)
    steps = Steps(db)
    if body.folio_id is not None:
        folio = firm_folio(db, user.firm_id, body.folio_id)
        if folio.client_id != client.id:
            raise CorrectionError("That folio belongs to another client.")
        if folio.amc_id != scheme.amc_id:
            raise CorrectionError("That scheme is from another fund house than the folio.")
        folio_id = folio.id
        folio_no = folio.folio_no
    else:
        folio_no = (body.folio_no or "").strip()[:30]
        if not folio_no:
            raise CorrectionError("Pick a folio or type a new folio number.")
        same = db.scalar(select(Folio).where(Folio.client_id == client.id, Folio.amc_id == scheme.amc_id, Folio.folio_no == folio_no))
        if same is not None:
            folio_id = same.id
        else:
            folio_id = steps.insert(Folio, {"client_id": client.id, "amc_id": scheme.amc_id, "arn_id": client.arn_id,
                                            "folio_no": folio_no, "held_via": body.held_via, "holding_mode": "Single"})["id"]
    nav = _nav_of(body.units, body.amount, body.nav)
    values = {"firm_id": user.firm_id, "client_id": client.id, "folio_id": folio_id, "scheme_id": scheme.id, "date": body.date,
              "type": body.type, "amount": q2(body.amount), "units": q4(body.units), "nav": nav, "source": "manual",
              "stamp_duty": None if body.stamp_duty is None else q2(body.stamp_duty), "locked": body.locked}
    pk = steps.insert(Transaction, values)
    summary = (f"Added a {body.type.replace('_', ' ')} of {q4(body.units)} units in {scheme.name}, folio {folio_no}, "
               f"on {body.date:%d %b %Y}")
    return journal(db, request, user, "txn_add", summary, steps, client_id=client.id,
                   detail={"transaction_id": pk["id"]}, after={**values, "id": pk["id"]})


def edit_transaction(db: Session, request: Any, user: User, txn_id: int, changes: dict) -> Correction:
    """Change fields of one row (date, type, units, amount, NAV, scheme, stamp duty, locked). The row is
    locked unless the change says otherwise."""
    lock(db, user.firm_id)
    t = firm_txn(db, user.firm_id, txn_id)
    if not is_live(t) and set(changes) - {"locked"}:
        raise CorrectionError("This row does not count (it was reversed, undoes another row or was replaced). "
                              "Only its lock can be changed.")
    before = txn_fields(t)
    values: dict[str, Any] = {}
    for key in ("date", "type", "units", "amount", "nav", "scheme_id", "stamp_duty", "locked"):
        if key in changes:
            values[key] = changes[key]
    if "scheme_id" in values and values["scheme_id"] != t.scheme_id:
        scheme = db.get(Scheme, values["scheme_id"])
        folio = db.get(Folio, t.folio_id)
        if scheme is None:
            raise CorrectionError("Scheme not found")
        if scheme.amc_id != folio.amc_id:
            raise CorrectionError("That scheme is from another fund house than the folio.")
    kind = values.get("type", t.type)
    units = Decimal(values.get("units", t.units))
    amount = Decimal(values.get("amount", t.amount))
    _check_numbers(kind, units, amount, values.get("date", t.date))
    if "units" in values:
        values["units"] = q4(units)
    if "amount" in values:
        values["amount"] = q2(amount)
    if "nav" in values or "units" in values or "amount" in values:
        values["nav"] = _nav_of(units, amount, values.get("nav"))
    if values.get("stamp_duty") is not None:
        values["stamp_duty"] = q2(values["stamp_duty"])
    if values.get("locked", True):
        values = {**detach(t), **values}
    steps = Steps(db)
    steps.update(Transaction, {"id": t.id}, **values)
    if not steps.ops:
        raise CorrectionError("Nothing changed.")
    t = db.get(Transaction, txn_id)
    what = ("Locked" if values["locked"] else "Unlocked") if set(changes) == {"locked"} else "Changed"
    summary = f"{what} the {before['type'].replace('_', ' ')} of {before['date']:%d %b %Y} in {scheme_label(db, t.scheme_id)}"
    return journal(db, request, user, "txn_edit", summary, steps, client_id=t.client_id,
                   detail={"transaction_id": t.id}, before=before, after=txn_fields(t))


def remove_transaction(db: Session, request: Any, user: User, txn_id: int) -> Correction:
    """A hand-entered row is deleted; an imported one is retired and locked, so imports do not bring it back."""
    lock(db, user.firm_id)
    t = firm_txn(db, user.firm_id, txn_id)
    if not is_live(t):
        raise CorrectionError("This row already does not count.")
    before = txn_fields(t)
    label = f"the {t.type.replace('_', ' ')} of {t.date:%d %b %Y} in {scheme_label(db, t.scheme_id)}"
    client_id = t.client_id
    steps = Steps(db)
    if t.source == "manual" and not t.rta_ref and t.upload_id is None:
        steps.delete(Transaction, Transaction.id == t.id)
        summary = f"Deleted {label}"
    else:
        steps.update(Transaction, {"id": t.id}, type=RETIRED, rta_status=RETIRED, **detach(t))
        summary = f"Took out {label}"
    return journal(db, request, user, "txn_remove", summary, steps, client_id=client_id,
                   detail={"transaction_id": txn_id}, before=before)


# ---------------------------------------------------------------- transfers

@dataclass
class Piece:
    source_id: int | None  # the purchase row the units come from; None when no purchase on file explains them
    date: date
    type: str
    units: Decimal  # giver's units
    cost: Decimal


@dataclass
class TransferPlan:
    out: Transaction
    into: Transaction
    pieces: list[Piece] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def cost(self) -> Decimal:
        return sum((p.cost for p in self.pieces), ZERO)


RECEIVED_TYPE = {"bonus": "bonus", "dividend_reinvest": "dividend_reinvest"}


def plan_transfer(db: Session, firm_id: int, out_id: int, in_id: int) -> TransferPlan:
    """Which lots the sale took, first in first out, and what the receiver gets. Writes nothing."""
    out, into = firm_txn(db, firm_id, out_id), firm_txn(db, firm_id, in_id)
    if out.type not in TXN_OUT:
        raise CorrectionError("Pick a sale, switch out, STP out or withdrawal as the row the units left by.")
    if into.type not in TXN_IN or into.type == "bonus":
        raise CorrectionError("Pick a purchase or switch in as the row the units arrived by.")
    if not (is_live(out) and is_live(into)):
        raise CorrectionError("Both rows must still count.")
    if (out.folio_id, out.scheme_id) == (into.folio_id, into.scheme_id):
        raise CorrectionError("Pick rows from two different holdings.")
    if out.units <= 0 or into.units <= 0:
        raise CorrectionError("Both rows need units.")
    plan = TransferPlan(out, into)
    rows = list(db.scalars(select(Transaction).where(
        Transaction.firm_id == firm_id, Transaction.folio_id == out.folio_id, Transaction.scheme_id == out.scheme_id,
        or_(Transaction.date < out.date, and_(Transaction.date == out.date, Transaction.id < out.id)))
        .order_by(Transaction.date, Transaction.id)))
    queue: list[list] = []  # [row, units left, cost per unit]
    for t in rows:
        if not is_live(t):
            continue
        if t.type in TXN_IN:
            queue.append([t, t.units, portfolio.purchase_cost(t) / t.units if t.units else ZERO])
        elif t.type in TXN_OUT:
            left = t.units
            while left > 0 and queue:
                take = min(queue[0][1], left)
                queue[0][1] -= take
                left -= take
                if queue[0][1] <= Q4:  # as portfolio.apply_transactions drops a spent lot
                    queue.pop(0)
    left = out.units
    for row, units, cpu in queue:
        if left <= 0:
            break
        take = min(units, left)
        plan.pieces.append(Piece(row.id, row.date, row.type, take, take * cpu))
        left -= take
    if left > TOLERANCE:
        price = out.amount / out.units if out.amount and out.units else out.nav
        plan.pieces.append(Piece(None, out.date, "purchase", left, left * price))
        plan.warnings.append(f"{q4(left)} of the units have no purchase on file, so they keep the sale's price and date as cost.")
    _check_receiver(db, plan)
    if out.scheme_id != into.scheme_id:
        plan.warnings.append("The two rows are in different schemes. A switch from one scheme to another is a sale for "
                             "tax, with its own gain. Re-map it only when the fund house merged or consolidated the "
                             "schemes and the registrar reported that as a sale and a purchase.")
    if out.scheme_id == into.scheme_id and abs(out.units - into.units) > correction_settings.pair_unit_tolerance:
        plan.warnings.append(f"The two rows carry different units ({q4(out.units)} out, {q4(into.units)} in); "
                             "the receiver gets the units of the purchase, spread over the lots.")
    if abs((into.date - out.date).days) > correction_settings.pair_window_days:
        plan.warnings.append("The two rows are far apart in time; check they are the same transfer.")
    return plan


def _check_receiver(db: Session, plan: TransferPlan) -> None:
    """The receiver's lots are dated on the giver's purchase dates, so first in first out puts them ahead of
    the receiver's own units. A sale by the receiver dated between the oldest lot and the transfer would then
    use up units the receiver did not hold yet, and its gain (perhaps of a year already filed) would change;
    an opening balance the statements gave in that span would be read as explained by them. Both are refused.
    Sales after the transfer taking the older units first is how the registrars count a transmission."""
    out, into = plan.out, plan.into
    earliest = min((p.date for p in plan.pieces), default=into.date)
    before_transfer = or_(Transaction.date < into.date, and_(Transaction.date == into.date, Transaction.id < into.id))
    rows = [t for t in db.scalars(select(Transaction).where(
        Transaction.firm_id == into.firm_id, Transaction.folio_id == into.folio_id, Transaction.scheme_id == into.scheme_id,
        Transaction.id.not_in([out.id, into.id]), Transaction.date >= earliest, before_transfer,
        or_(Transaction.type.in_(TXN_OUT), Transaction.raw_type.in_(("OPEN", "BAL")))).order_by(Transaction.date))
        if is_live(t)]
    if rows:
        t = rows[0]
        what = "an opening balance from a statement" if t.raw_type in ("OPEN", "BAL") and t.type not in TXN_OUT else \
            f"a {t.type.replace('_', ' ')}"
        raise CorrectionError(
            f"The receiver's holding has {what} on {t.date:%d %b %Y}, after the oldest units of this transfer "
            f"({earliest:%d %b %Y}) and before the transfer itself. The transferred units keep their purchase dates, so "
            "that row would be counted against them and its gain would change. This transfer cannot be re-mapped here.", 409)
    later_sale = db.scalar(select(func.count()).select_from(Transaction).where(
        Transaction.firm_id == into.firm_id, Transaction.folio_id == into.folio_id, Transaction.scheme_id == into.scheme_id,
        Transaction.type.in_(TXN_OUT), ~before_transfer, Transaction.id != into.id,
        or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok")))
    own_earlier = db.scalar(select(func.count()).select_from(Transaction).where(
        Transaction.firm_id == into.firm_id, Transaction.folio_id == into.folio_id, Transaction.scheme_id == into.scheme_id,
        Transaction.type.in_(TXN_IN), before_transfer, Transaction.date >= earliest, Transaction.id != into.id,
        or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok")))
    if later_sale and own_earlier:
        plan.warnings.append("The receiver's sales after the transfer will take these older units before the receiver's "
                             "own purchases made since, first in first out by purchase date, so their gains change.")


def plan_json(db: Session, plan: TransferPlan) -> dict:
    out, into = plan.out, plan.into
    ratio = into.units / out.units
    names = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_({out.client_id, into.client_id}))).all())
    sale_gain = out.amount - plan.cost
    return {
        "out": {"id": out.id, "client": names.get(out.client_id), "date": out.date.isoformat(), "type": out.type,
                "scheme": scheme_label(db, out.scheme_id), "units": float(out.units), "amount": float(out.amount)},
        "in": {"id": into.id, "client": names.get(into.client_id), "date": into.date.isoformat(), "type": into.type,
               "scheme": scheme_label(db, into.scheme_id), "units": float(into.units), "amount": float(into.amount)},
        "lots": [{"date": p.date.isoformat(), "units": float(q4(p.units * ratio)), "cost": float(q2(p.cost)),
                  "from_transaction_id": p.source_id} for p in plan.pieces],
        "cost": float(q2(plan.cost)),
        "gain_removed": float(q2(sale_gain)),
        "warnings": plan.warnings,
    }


def transfer(db: Session, request: Any, user: User, out_id: int, in_id: int) -> Correction:
    lock(db, user.firm_id)
    plan = plan_transfer(db, user.firm_id, out_id, in_id)
    out, into = plan.out, plan.into
    ratio = into.units / out.units
    out_snap, in_snap = txn_fields(out), txn_fields(into)
    giver, receiver = out.client_id, into.client_id
    in_units, in_folio, in_scheme, in_euin = into.units, into.folio_id, into.scheme_id, into.euin
    # a lot in a folio the CAS statements keep stays a CAS row (a hand-made source there would make the CAS
    # import take the folio for the registrar's and skip every later statement of it); raw_type marks it
    lot_source = "cas" if into.source == "cas" else "manual"
    out_detach, in_detach = detach(out), detach(into)
    steps = Steps(db)
    # 1. the giver's purchases lose the units the transfer took (the front of the FIFO queue at the date)
    taken: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for p in plan.pieces:
        if p.source_id is not None:
            taken[p.source_id] += p.units
    for source_id, units in taken.items():
        src = db.get(Transaction, source_id)
        keep = src.units - units
        if keep <= TOLERANCE:
            steps.update(Transaction, {"id": src.id}, type=RETIRED, rta_status=RETIRED, **detach(src))
        else:
            share = keep / src.units
            steps.update(Transaction, {"id": src.id}, units=q4(keep), amount=q2(src.amount * share),
                         stamp_duty=None if src.stamp_duty is None else q2(src.stamp_duty * share), **detach(src))
    # 2. the receiver gets the lots at their own dates and cost
    made: list[int] = []
    given = ZERO
    for i, p in enumerate(plan.pieces):
        units = q4(p.units * ratio) if i < len(plan.pieces) - 1 else q4(in_units - given)
        given += units
        if units <= 0:
            continue
        cost = q2(p.cost)
        made.append(steps.insert(Transaction, {
            "firm_id": user.firm_id, "client_id": receiver, "folio_id": in_folio, "scheme_id": in_scheme,
            "date": p.date, "type": RECEIVED_TYPE.get(p.type, "purchase"), "amount": cost, "units": units,
            "nav": q4(cost / units), "source": lot_source, "raw_type": "TRANSFER", "locked": True,
            "euin": in_euin,
        })["id"])
    # 3. the sale and the purchase stop counting
    steps.update(Transaction, {"id": out_id}, type=RETIRED, rta_status=RETIRED, **out_detach)
    steps.update(Transaction, {"id": in_id}, type=RETIRED, rta_status=RETIRED, **in_detach)
    names = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_({giver, receiver}))).all())
    scheme = scheme_label(db, in_snap["scheme_id"])
    who = f"from {names.get(giver)} to {names.get(receiver)}" if giver != receiver else f"for {names.get(giver)}"
    summary = (f"Transfer {who}: {q4(in_snap['units'])} units of {scheme} keep their cost of {q2(plan.cost)} "
               f"and {len(made)} original date{'s' if len(made) != 1 else ''}")
    return journal(db, request, user, "transfer", summary, steps, client_id=giver,
                   other_client_id=receiver if receiver != giver else None,
                   detail={"out_id": out_id, "in_id": in_id, "lots": len(made), "cost": float(q2(plan.cost)),
                           "warnings": plan.warnings},
                   before={"out": out_snap, "in": in_snap},
                   after={"lots": [{"date": p.date, "units": p.units * ratio, "cost": p.cost} for p in plan.pieces]})


def transfer_candidates(db: Session, firm_id: int, client_id: int, limit: int = 30) -> list[dict]:
    """Sales and purchases that look like one transfer: the same fund and units within a few weeks, in
    another folio (a transmission or gift, at any client of the firm). A switch between two schemes is not
    offered: it is a sale for tax. The registrar import already carries the cost over for a scheme merger."""
    client = firm_client(db, firm_id, client_id)
    window = timedelta(days=correction_settings.pair_window_days)
    tol = correction_settings.pair_unit_tolerance
    live_q = or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok")
    mine = list(db.scalars(select(Transaction).where(Transaction.firm_id == firm_id, Transaction.client_id == client.id, live_q,
                                                     Transaction.type.in_((*TXN_OUT, *TXN_IN)), Transaction.type != "bonus")
                           .order_by(Transaction.date.desc()).limit(400)))
    pairs: dict[tuple[int, int], tuple[Transaction, Transaction, str]] = {}
    for t in mine:
        outgoing = t.type in TXN_OUT
        other_types = TXN_IN if outgoing else TXN_OUT
        same_fund = select(Transaction).where(
            Transaction.firm_id == firm_id, live_q, Transaction.type.in_(other_types), Transaction.type != "bonus",
            Transaction.scheme_id == t.scheme_id, Transaction.folio_id != t.folio_id,
            Transaction.units.between(t.units - tol, t.units + tol),
            Transaction.date.between(t.date - window, t.date + window)).limit(3)
        for o in db.scalars(same_fund):
            out, into = (t, o) if outgoing else (o, t)
            pairs.setdefault((out.id, into.id), (out, into, "transmission" if out.client_id != into.client_id else "same fund"))
    ids = {i for p in pairs for i in p}
    rows = {t.id: t for t in db.scalars(select(Transaction).where(Transaction.id.in_(ids)))} if ids else {}
    names = dict(db.execute(select(Client.id, Client.name).where(Client.firm_id == firm_id)).all())
    schemes = dict(db.execute(select(Scheme.id, Scheme.name).where(Scheme.id.in_({r.scheme_id for r in rows.values()} or {0}))).all())
    folio_nos = dict(db.execute(select(Folio.id, Folio.folio_no).where(Folio.id.in_({r.folio_id for r in rows.values()} or {0}))).all())

    def side(t: Transaction) -> dict:
        return {**txn_json(t, schemes, folio_nos), "client": names.get(t.client_id)}

    out_list = [{"kind": kind, "out": side(o), "in": side(i)} for o, i, kind in pairs.values()]
    out_list.sort(key=lambda p: p["out"]["date"], reverse=True)
    return out_list[:limit]


# ---------------------------------------------------------------- merging clients

SOURCE_RANK = {"rta": 0, "online": 1, "cas": 2, "manual": 3}


def _direction(t: Transaction) -> str:
    return "in" if t.type in TXN_IN else "out" if t.type in TXN_OUT else t.type


def duplicate_rows(db: Session, dup_folio_id: int, keep_folio_id: int) -> list[int]:
    """Ids of the live transactions to retire when the duplicate's folio is folded into the kept one: rows both
    folios carry (the same scheme, date and direction, units within 0.001, amount within 0.5% or one rupee),
    such as the registrar's copy and a CAS statement's. Of each pair the registrar's copy stays."""
    def live(folio_id: int) -> list[Transaction]:
        return [t for t in db.scalars(select(Transaction).where(Transaction.folio_id == folio_id)
                                      .order_by(Transaction.date, Transaction.id)) if is_live(t)]

    kept = live(keep_folio_id)
    used: set[int] = set()
    retire: list[int] = []
    for d in live(dup_folio_id):
        spread = max(Decimal(1), abs(d.amount) * Decimal("0.005"))
        match = next((k for k in kept if k.id not in used and k.scheme_id == d.scheme_id and k.date == d.date
                      and _direction(k) == _direction(d) and abs(k.units - d.units) <= TOLERANCE
                      and abs(k.amount - d.amount) <= spread), None)
        if match is None:
            continue
        used.add(match.id)
        better_dup = SOURCE_RANK.get(d.source, 9) < SOURCE_RANK.get(match.source, 9)
        retire.append(match.id if better_dup else d.id)
    return retire


def _merge_folio(steps: Steps, keep_id: int, merged: list[dict]):
    """on_conflict for folios: fold the duplicate's folio into the kept client's folio of the same number.
    A transaction both carry is kept once (`duplicate_rows`); the other copy is retired and locked, so
    the demerge puts it back. The highest id of each table that points at folios is written down, so a
    demerge can tell rows written into the combined folio afterwards."""
    def handle(table: Table, pk: dict) -> None:
        db = steps.db
        src = db.execute(select(table).where(pk_where(table, pk))).mappings().one()
        dst_id = db.scalar(select(Folio.id).where(Folio.client_id == keep_id, Folio.amc_id == src["amc_id"],
                                                  Folio.folio_no == src["folio_no"]))
        children = [(child, col) for child, col in references("folios", steps.present) if child.name != "folios"]
        marks = {child.name: db.scalar(select(func.max(child.c.id))) or 0 for child, _ in children
                 if "id" in child.c and len(child.primary_key.columns) == 1}
        steps.ops.append({"op": "mark", "folio_id": dst_id, "folio_no": src["folio_no"], "marks": marks})
        dropped = duplicate_rows(db, src["id"], dst_id)
        for txn_id in dropped:
            t = db.get(Transaction, txn_id)
            steps.update(Transaction, {"id": txn_id}, type=RETIRED, rta_status=RETIRED, **detach(t))
        for child, col in children:
            steps.repoint(child, col, src["id"], dst_id)
        steps.delete(table, table.c.id == src["id"])
        merged.append({"folio_no": src["folio_no"], "into_folio_id": dst_id, "duplicate_rows": len(dropped)})
    return handle


def merge_preview(db: Session, firm_id: int, keep_id: int, merge_id: int) -> dict:
    keep, dup = _merge_pair(db, firm_id, keep_id, merge_id)
    present = present_tables(db)
    moves: dict[str, int] = {}
    for table, col in references("clients", present):
        if table.name == "corrections":
            continue
        n = db.scalar(select(func.count()).select_from(table).where(col == dup.id)) or 0
        if n:
            label = table.name.replace("_", " ") if table.name != "clients" else "clients with them as guardian"
            moves[label] = moves.get(label, 0) + n
    kept = Folio.__table__.alias("kept_folio")
    pairs = db.execute(select(Folio.folio_no, Folio.id, kept.c.id).join(kept, and_(
        kept.c.client_id == keep.id, kept.c.amc_id == Folio.amc_id, kept.c.folio_no == Folio.folio_no))
        .where(Folio.client_id == dup.id).order_by(Folio.folio_no)).all()
    combined = [no for no, _, _ in pairs]
    duplicates = sum(len(duplicate_rows(db, dup_folio, keep_folio)) for _, dup_folio, keep_folio in pairs)
    fills = [k for k in FILL_FIELDS if _blank(getattr(keep, k)) and not _blank(getattr(dup, k))]
    family = None
    if dup.family_id and not keep.family_id:
        family = "joins"
    elif dup.family_id and keep.family_id != dup.family_id:
        family = "keeps own"
    return {
        "keep": {"id": keep.id, "name": keep.name, "pan": keep.pan},
        "merge": {"id": dup.id, "name": dup.name, "pan": dup.pan},
        "moves": moves, "combined_folios": combined, "duplicate_rows": duplicates, "fills": fills, "family": family,
        "warnings": ([f"The two have different PANs ({keep.pan} and {dup.pan}). Check they are the same person."]
                     if keep.pan and dup.pan and keep.pan != dup.pan else []),
    }


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _merge_pair(db: Session, firm_id: int, keep_id: int, merge_id: int) -> tuple[Client, Client]:
    if keep_id == merge_id:
        raise CorrectionError("Pick two different clients.")
    return firm_client(db, firm_id, keep_id), firm_client(db, firm_id, merge_id)


def merge_clients(db: Session, request: Any, user: User, keep_id: int, merge_id: int, fill_blanks: bool = True) -> Correction:
    lock(db, user.firm_id)
    keep, dup = _merge_pair(db, user.firm_id, keep_id, merge_id)
    preview = merge_preview(db, user.firm_id, keep_id, merge_id)
    keep_name, dup_name, dup_family = keep.name, dup.name, dup.family_id
    dup_head, keep_family, keep_guardian = dup.is_family_head, keep.family_id, keep.guardian_client_id
    dup_profile = {k: getattr(dup, k) for k in FILL_FIELDS}
    keep_profile = {k: getattr(keep, k) for k in FILL_FIELDS}
    steps = Steps(db)
    clients = table_of(Client)
    if keep_guardian == dup.id:
        steps.update(clients, {"id": keep_id}, guardian_client_id=None)
    merged_folios: list[dict] = []
    refs = references("clients", steps.present)
    refs.sort(key=lambda r: r[0].name != "folios")  # folios first: their rows move with them
    for table, col in refs:
        steps.repoint(table, col, merge_id, keep_id,
                      *([table.c.id != keep_id] if table.name == "clients" else []),
                      on_conflict=_merge_folio(steps, keep_id, merged_folios) if table.name == "folios" else None)
    if keep_family is None and dup_family is not None:
        steps.update(clients, {"id": keep_id}, family_id=dup_family, is_family_head=bool(dup_head))
    steps.delete(clients, clients.c.id == merge_id)
    if dup_family is not None and not db.scalar(select(func.count()).select_from(Client).where(Client.family_id == dup_family)):
        steps.delete(Family, Family.id == dup_family)
    fills = {}
    if fill_blanks:
        fills = {k: v for k, v in dup_profile.items() if _blank(keep_profile[k]) and not _blank(v)}
        if fills:
            steps.update(clients, {"id": keep_id}, **fills)
    summary = f"Merged {dup_name} (client {merge_id}) into {keep_name}"
    return journal(db, request, user, "merge", summary, steps, client_id=keep_id, client_ids=[merge_id],
                   detail={"merged_client_id": merge_id, "moves": preview["moves"], "combined_folios": len(merged_folios),
                           "duplicate_rows": sum(m["duplicate_rows"] for m in merged_folios),
                           "filled": sorted(fills)},
                   before={"keep": {"id": keep_id, **keep_profile}, "merged": {"id": merge_id, "name": dup_name, **dup_profile}},
                   after={"keep": {"id": keep_id, **{k: getattr(db.get(Client, keep_id), k) for k in FILL_FIELDS}}})


# ---------------------------------------------------------------- folios

def move_folio(db: Session, request: Any, user: User, folio_id: int, to_client_id: int) -> Correction:
    """Give a folio, with its transactions, SIPs and folio records, to another client. Goal links to
    the old client's goals are removed (the goals stay with the old client)."""
    lock(db, user.firm_id)
    folio = firm_folio(db, user.firm_id, folio_id)
    target = firm_client(db, user.firm_id, to_client_id)
    old_id = folio.client_id
    if old_id == target.id:
        raise CorrectionError("The folio already belongs to that client.")
    if db.scalar(select(func.count()).select_from(Folio).where(Folio.client_id == target.id, Folio.amc_id == folio.amc_id,
                                                               Folio.folio_no == folio.folio_no)):
        raise CorrectionError(f"{target.name} already has folio {folio.folio_no} at this fund house. "
                              "Merge the two clients instead, if they are the same person.", 409)
    folio_no, old_name = folio.folio_no, db.get(Client, old_id).name
    steps = Steps(db)
    steps.update(Folio, {"id": folio_id}, client_id=target.id)
    for table, col in references("folios", steps.present):
        if table.name == "folios":
            continue
        if "client_id" in table.c and any(fk.column.table.name == "clients" for fk in table.c.client_id.foreign_keys):
            steps.repoint(table, table.c.client_id, old_id, target.id, col == folio_id)
        elif table.name == "goal_mappings":
            from ..models import Goal, GoalMapping

            steps.delete(GoalMapping, GoalMapping.folio_id == folio_id,
                         GoalMapping.goal_id.in_(select(Goal.id).where(Goal.client_id != target.id)))
    summary = f"Moved folio {folio_no} from {old_name} to {target.name}"
    return journal(db, request, user, "folio_move", summary, steps, client_id=old_id, other_client_id=target.id,
                   detail={"folio_id": folio_id}, before={"client_id": old_id}, after={"client_id": target.id})


def set_held_via(db: Session, request: Any, user: User, folio_id: int, held_via: str, platform: str | None = None) -> Correction:
    lock(db, user.firm_id)
    folio = firm_folio(db, user.firm_id, folio_id)
    if held_via not in ("agent", "external"):
        raise CorrectionError("Choose held through the firm or held elsewhere.")
    before = {"held_via": folio.held_via, "platform": folio.platform, "arn_id": folio.arn_id}
    values: dict[str, Any] = {"held_via": held_via}
    if held_via == "external":
        values["platform"] = (platform or folio.platform or "").strip()[:80] or None
    elif folio.held_via != "agent":
        # the firm's own now: under the ARN its broker code names (a statement's advisor code), else the one it
        # had, else the firm's primary ARN, so per-ARN AUM and brokerage count it; the outside platform goes
        values["platform"] = None
        values["arn_id"] = folio_arn(db, user.firm_id, folio)
    steps = Steps(db)
    steps.update(Folio, {"id": folio_id}, **values)
    if not steps.ops:
        raise CorrectionError("Nothing changed.")
    folio = db.get(Folio, folio_id)
    where = "held through the firm" if held_via == "agent" else "held elsewhere"
    summary = f"Folio {folio.folio_no} marked as {where}"
    return journal(db, request, user, "held_via", summary, steps, client_id=folio.client_id, detail={"folio_id": folio_id},
                   before=before, after={"held_via": folio.held_via, "platform": folio.platform, "arn_id": folio.arn_id})


def folio_arn(db: Session, firm_id: int, folio: Folio) -> int | None:
    """The firm's ARN a folio moved to the firm belongs under: the one its broker code names, else the
    one it already has, else the firm's primary ARN."""
    from ..models import Arn
    from .rta.transactions import arn_key

    arns = list(db.scalars(select(Arn).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id)))
    if folio.broker_code and (named := next((a for a in arns if arn_key(a.code) == arn_key(folio.broker_code)), None)):
        return named.id
    if folio.arn_id is not None and any(a.id == folio.arn_id for a in arns):
        return folio.arn_id
    return arns[0].id if arns else None


# ---------------------------------------------------------------- the journal and undo

def standing(db: Session, firm_id: int, after_id: int = 0) -> list[Correction]:
    """Changes not undone, newest first."""
    return list(db.scalars(select(Correction).where(Correction.firm_id == firm_id, Correction.id > after_id,
                                                    Correction.undone_at.is_(None)).order_by(Correction.id.desc())))


def blocking(db: Session, entry: Correction, live: list[Correction] | None = None) -> Correction | None:
    """The latest change still standing that came after `entry` and touches any of its clients."""
    if entry.undone_at is not None:
        return None
    ids = set(entry.client_ids or [])
    later = standing(db, entry.firm_id, entry.id) if live is None else live
    return next((c for c in later if c.id > entry.id and ids & set(c.client_ids or [])), None)


def entry_json(db: Session, c: Correction, names: dict[int, str] | None = None, live: list[Correction] | None = None) -> dict:
    block = blocking(db, c, live)
    return {
        "id": c.id, "kind": c.kind, "label": KIND_LABEL.get(c.kind, c.kind), "summary": c.summary,
        "client_id": c.client_id, "other_client_id": c.other_client_id, "detail": c.detail or {},
        "by": (names or {}).get(c.created_by) if c.created_by else None,
        "at": c.created_at.isoformat() if c.created_at else None,
        "undone_at": c.undone_at.isoformat() if c.undone_at else None,
        "can_undo": c.undone_at is None and block is None,
        "blocked_by": None if block is None else {"id": block.id, "summary": block.summary},
    }


def history(db: Session, firm_id: int, client_id: int | None = None, limit: int = 100) -> list[dict]:
    q = select(Correction).where(Correction.firm_id == firm_id)
    if client_id is not None:
        q = q.where(or_(Correction.client_id == client_id, Correction.other_client_id == client_id))
    rows = list(db.scalars(q.order_by(Correction.id.desc()).limit(limit)))
    names = dict(db.execute(select(User.id, User.name).where(User.id.in_({r.created_by for r in rows if r.created_by} or {0}))).all())
    live = standing(db, firm_id, min((r.id for r in rows), default=0))
    return [entry_json(db, r, names, live) for r in rows]


def _check_combined_folios(db: Session, ops: list[dict]) -> None:
    """A merge combined folios: rows written into the combined folio since (by an import) cannot be told
    apart as the kept client's or the duplicate's, so the demerge waits until they are gone."""
    present = present_tables(db)
    found: list[str] = []
    for op in ops:
        if op["op"] != "mark" or not db.get(Folio, op["folio_id"]):
            continue
        for child, col in references("folios", present):
            mark = op["marks"].get(child.name)
            if mark is None:
                continue
            n = db.scalar(select(func.count()).select_from(child).where(col == op["folio_id"], child.c.id > mark)) or 0
            if n:
                found.append(f"{n} {child.name.replace('_', ' ')} in folio {op['folio_no']}")
    if found:
        raise CorrectionError(
            "This merge cannot be undone: records were added to a folio it combined after the merge ("
            + "; ".join(found) + "). They cannot be split between the two clients. Delete the import that added "
            "them first, or keep the merge.", 409)


def _folios_moved_back(ops: list[dict]) -> set[int]:
    """Folios whose client the undo changes: moved with a merge (repointed) or by a folio move (updated)."""
    out: set[int] = set()
    for op in ops:
        if op.get("table") != "folios":
            continue
        if op["op"] == "repoint" and op["col"] == "client_id":
            out.update(int(dec(key[0])) for key in op["pks"])
        elif op["op"] == "update" and "client_id" in op["before"]:
            out.add(int(dec(op["pk"]["id"])))
    return out


def _follow_folios(db: Session, folio_ids: set[int]) -> None:
    """Rows of these folios that carry a client (transactions, SIPs, folio records) take the folio's client,
    the rows written into the folio after the change as well as the ones it moved."""
    if not folio_ids:
        return
    present = present_tables(db)
    folios = table_of(Folio)
    for child, col in references("folios", present):
        if child.name == "folios" or "client_id" not in child.c:
            continue
        if not any(fk.column.table.name == "clients" for fk in child.c.client_id.foreign_keys):
            continue
        owner = select(folios.c.client_id).where(folios.c.id == col).scalar_subquery()
        try:
            with db.begin_nested():
                db.execute(update(child).where(col.in_(folio_ids), child.c.client_id.is_distinct_from(owner))
                           .values(client_id=owner))
        except IntegrityError:
            raise CorrectionError(f"This cannot be undone: {child.name.replace('_', ' ')} in a folio it moved "
                                  "clash with records the old client has.", 409) from None
    db.expire_all()


def undo(db: Session, request: Any, user: User, correction_id: int) -> dict:
    lock(db, user.firm_id)
    entry = db.get(Correction, correction_id)
    if entry is None or entry.firm_id != user.firm_id:
        raise CorrectionError("Change not found", 404)
    if entry.undone_at is not None:
        raise CorrectionError("This change has already been undone.", 409)
    block = blocking(db, entry)
    if block is not None:
        raise CorrectionError(f"Undo the later change first: {block.summary}.", 409)
    if entry.kind == "merge":
        from .billing import limits

        limits.check_limit(db, user.firm_id, "clients", 1)
    ops = json.loads(entry.ops or "[]")
    _check_combined_folios(db, ops)
    kept = undo_ops(db, ops)
    _follow_folios(db, _folios_moved_back(ops))
    entry = db.get(Correction, correction_id)
    entry.undone_at, entry.undone_by, entry.ops = datetime.now(UTC), user.id, None
    action = "Demerged" if entry.kind == "merge" else "Undid"
    audit.record(db, request, "correction.undo", "correction", entry.id, {"summary": entry.summary, "kind": entry.kind},
                 {"undone": True, "kept_later_changes": kept}, user=user, note=f"{action}: {entry.summary}")
    db.flush()
    return {"id": entry.id, "undone": True, "kept_later_changes": sorted(set(kept))}
