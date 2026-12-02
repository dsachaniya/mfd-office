"""Which registrar (CAMS or KFintech) serves each fund house, and how recent a firm's data from
each registrar is. The schema keeps no registrar on an AMC, so it is read from the data:

- the firm's own transactions that came in a registrar file (transaction → upload → rta), and,
  for fund houses the firm's files did not cover, the shared registrar scheme codes;
- the data date of a registrar is the day its last transaction file was loaded, or the latest
  transaction from its fund houses when that is later (CAS imports, manual entries).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...model_parts.scheme_codes import RtaSchemeCode
from ...models import RtaUpload, Scheme, Transaction
from ..rta.transactions import live
from .engine import IST

RTA_CODES = ("CAMS", "KFINTECH")
LOADED = ("processed", "partial")  # an upload that brought data in
TRANSACTION_FILES = ("transactions", "mixed")


def amc_registrars(db: Session, firm_id: int, amc_ids: Iterable[int] | None = None) -> dict[int, str]:
    """amc_id → "CAMS" | "KFINTECH" for the fund houses whose registrar the data shows."""
    wanted = set(amc_ids) if amc_ids is not None else None
    if wanted is not None and not wanted:
        return {}
    votes: dict[int, Counter] = defaultdict(Counter)
    q = (select(Scheme.amc_id, RtaUpload.rta, func.count())
         .select_from(Transaction).join(Scheme, Scheme.id == Transaction.scheme_id)
         .join(RtaUpload, RtaUpload.id == Transaction.upload_id)
         .where(Transaction.firm_id == firm_id, RtaUpload.firm_id == firm_id, RtaUpload.rta.in_(RTA_CODES))
         .group_by(Scheme.amc_id, RtaUpload.rta))
    if wanted is not None:
        q = q.where(Scheme.amc_id.in_(wanted))
    for amc_id, rta, n in db.execute(q).all():
        votes[amc_id][rta] += n
    out = {amc: c.most_common(1)[0][0] for amc, c in votes.items()}
    rest = None if wanted is None else wanted - set(out)
    if rest is None or rest:
        shared: dict[int, Counter] = defaultdict(Counter)
        q = (select(Scheme.amc_id, RtaSchemeCode.rta, func.count())
             .join(Scheme, Scheme.id == RtaSchemeCode.scheme_id)
             .where(RtaSchemeCode.rta.in_(RTA_CODES)).group_by(Scheme.amc_id, RtaSchemeCode.rta))
        if rest is not None:
            q = q.where(Scheme.amc_id.in_(rest))
        for amc_id, rta, n in db.execute(q).all():
            if amc_id not in out:
                shared[amc_id][rta] += n
        out.update({amc: c.most_common(1)[0][0] for amc, c in shared.items()})
    return out


def data_dates(db: Session, firm_id: int, amc_rta: dict[int, str]) -> tuple[dict[str, date], date | None]:
    """(rta → the day the firm's data from that registrar is known up to, the latest day of any
    live transaction the firm has). A registrar with neither a loaded transaction file nor a
    transaction is left out."""
    known: dict[str, date] = {}
    for rta, at in db.execute(
        select(RtaUpload.rta, func.max(RtaUpload.uploaded_at))
        .where(RtaUpload.firm_id == firm_id, RtaUpload.status.in_(LOADED), RtaUpload.file_type.in_(TRANSACTION_FILES),
               RtaUpload.rta.in_(RTA_CODES))
        .group_by(RtaUpload.rta)
    ).all():
        if at is not None:
            known[rta] = at.astimezone(IST).date()
    latest_any: date | None = None
    for amc_id, last in db.execute(
        select(Scheme.amc_id, func.max(Transaction.date)).join(Scheme, Scheme.id == Transaction.scheme_id)
        .where(Transaction.firm_id == firm_id, live()).group_by(Scheme.amc_id)
    ).all():
        if last is None:
            continue
        latest_any = last if latest_any is None or last > latest_any else latest_any
        rta = amc_rta.get(amc_id)
        if rta is not None and (rta not in known or last > known[rta]):
            known[rta] = last
    return known, latest_any
