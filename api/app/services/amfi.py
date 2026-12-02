"""Scheme master and NAVs from AMFI's public NAVAll.txt, history from mfapi.in.

Run daily:  python -m app.services.amfi            (scheme master and latest NAVs)
            python -m app.services.amfi --backfill (full history for every held scheme)

Entry points for jobs: `refresh_navs(db) -> dict` and `backfill_history(db, scheme_ids) -> dict`.
`sync_schemes` and `load_history` stay for the seed and the research pages.
"""

from __future__ import annotations

import logging
import re
import time
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..model_parts.scheme_codes import NavBackfill, SchemeIsin
from ..models import Amc, NavHistory, Scheme, Transaction
from .scheme_match import normalise_name

log = logging.getLogger(__name__)


class AmfiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    amfi_nav_url: str = "https://portal.amfiindia.com/spages/NAVAll.txt"
    mfapi_url: str = "https://api.mfapi.in/mf/{code}"
    mfapi_throttle_seconds: float = 1.0  # at least this long between two history downloads
    mfapi_refetch_days: int = 30  # download a held scheme's history again after this many days (0: never), to fill missed days


amfi_settings = AmfiSettings()
NAV_ALL = amfi_settings.amfi_nav_url
HISTORY = amfi_settings.mfapi_url
SECTION = re.compile(r"^(Open Ended|Close Ended|Interval Fund) Schemes\s*\((.*)\)\s*$", re.IGNORECASE)
ISIN = re.compile(r"^IN[A-Z0-9]{10}$")
# Long-term capital gains on equity bought before 1 Feb 2018 use the NAV of 31 Jan 2018 (grandfathering).
GRANDFATHER_DATE = date(2018, 1, 31)
GRANDFATHER_LEAD = timedelta(days=10)  # also keep the days before, for a scheme with no NAV that day
TAIL_DAYS = 3  # history that stops more than this many days before the scheme's latest NAV is short
HOLIDAY_SHARE = 0.06  # weekdays in a year with no NAV: about 15 market and bank holidays (allowance adds 3 more)
GAP_RETRY = timedelta(days=7)  # a scheme whose history still has gaps after a download is tried again after this
TAIL_RETRY = timedelta(days=1)  # ... and one whose history stops short, after this

# the clock and the pause between downloads, replaced in tests
_clock = time.monotonic
_sleep = time.sleep


def classify(section: str) -> tuple[str, str]:
    """'Equity Schemes - Large Cap Fund' -> ('Equity', 'Large Cap Fund')."""
    head, _, sub = section.partition(" - ")
    sub = (sub or section).strip()

    def bucket(text: str) -> str | None:
        text = text.lower()
        if "hybrid" in text:
            return "Hybrid"
        if "equity" in text or "elss" in text or text.strip() == "growth":
            return "Equity"
        if any(k in text for k in ("debt", "income", "gilt", "liquid", "money market")):
            return "Debt"
        return None

    return bucket(head) or bucket(sub) or "Other", sub


def clean_isin(text: str | None) -> str | None:
    text = (text or "").strip().upper()
    return text if ISIN.match(text) else None


def parse_nav_all(text: str) -> list[dict]:
    """Reads both layouts AMFI has used: 6 columns (plan and option inside the
    name) and 8 columns (Plan and Option on their own). Each row keeps both ISIN
    columns: `isin` (growth, or IDCW payout) and `isin_reinvest` (IDCW reinvestment)."""
    rows, closed, category, sub, amc = [], False, "Other", None, None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("Scheme Code"):
            continue
        m = SECTION.match(line)
        if m:
            closed = not m.group(1).lower().startswith("open")
            category, sub = classify(m.group(2))
            continue
        if ";" not in line:
            amc = line
            continue
        parts = [p.strip() for p in line.split(";")]
        if len(parts) < 6 or not amc:
            continue
        plan_col, option_col = (parts[4], parts[5]) if len(parts) >= 8 else ("", "")
        try:
            code = int(parts[0])
            nav = Decimal(parts[-2])
            nav_date = datetime.strptime(parts[-1], "%d-%b-%Y").date()
        except (ValueError, InvalidOperation):
            continue
        name = " - ".join(p for p in (parts[3], plan_col, option_col) if p)
        low = name.lower()
        # plan and option come from the name's plan / option words, not from a word anywhere in
        # it: "X Dividend Yield Fund - Regular Plan - Growth" is a Growth plan
        norm = normalise_name(name)
        cols = normalise_name(f"x - {plan_col} - {option_col}")  # the 8-column layout's own columns come first
        plan, option = cols.plan or norm.plan, cols.option or norm.option
        isin, reinvest = clean_isin(parts[1]), clean_isin(parts[2])
        rows.append(
            {
                "amfi_code": code, "amc": amc, "name": name[:300], "category": category, "sub_category": (sub or "")[:80],
                "plan": "Direct" if plan == "direct" else "Regular",
                "option": "IDCW" if option == "idcw" else "Growth",
                "isin": isin or reinvest, "isin_main": isin, "isin_reinvest": reinvest, "nav": nav, "nav_date": nav_date,
                "is_elss": "elss" in (sub or "").lower() or "tax saver" in low,
                "is_closed_ended": closed,
            }
        )
    return rows


def _upsert_isins(db: Session, rows: list[dict]) -> tuple[int, int]:
    """Every ISIN in the file -> its scheme. An ISIN printed against two AMFI codes is left out
    (and dropped if we held it), so it can never pick the wrong scheme."""
    codes: dict[str, set[int]] = defaultdict(set)
    kinds: dict[str, str] = {}
    for r in rows:
        if r["isin_main"]:
            codes[r["isin_main"]].add(r["amfi_code"])
            kinds.setdefault(r["isin_main"], "main")
        if r["isin_reinvest"]:
            codes[r["isin_reinvest"]].add(r["amfi_code"])
            kinds.setdefault(r["isin_reinvest"], "reinvest")
    ambiguous = [isin for isin, c in codes.items() if len(c) > 1]
    if ambiguous:
        log.warning("%s ISINs appear against more than one AMFI code and are not used: %s", len(ambiguous), ambiguous[:10])
        db.execute(delete(SchemeIsin).where(SchemeIsin.isin.in_(ambiguous)))
    ids = dict(db.execute(select(Scheme.amfi_code, Scheme.id).where(Scheme.amfi_code.in_({r["amfi_code"] for r in rows}))).all())
    payload = [
        {"isin": isin, "scheme_id": ids[next(iter(c))], "kind": kinds[isin]}
        for isin, c in codes.items()
        if len(c) == 1 and next(iter(c)) in ids
    ]
    for i in range(0, len(payload), 5000):
        stmt = insert(SchemeIsin).values(payload[i : i + 5000])
        db.execute(stmt.on_conflict_do_update(
            index_elements=["isin"],
            set_={"scheme_id": stmt.excluded.scheme_id, "kind": stmt.excluded.kind, "updated_at": func.now()},
        ))
    return len(payload), len(ambiguous)


def _sync(db: Session, text: str | None) -> dict:
    if text is None:
        text = httpx.get(NAV_ALL, timeout=60, follow_redirects=True).text
    rows = parse_nav_all(text)
    if not rows:
        raise ValueError("NAVAll had no scheme rows; nothing was changed")
    amcs = {a.name: a.id for a in db.scalars(select(Amc))}
    for name in {r["amc"] for r in rows} - amcs.keys():
        amc = Amc(name=name)
        db.add(amc)
        db.flush()
        amcs[name] = amc.id
    skip = {"amc", "isin_main", "isin_reinvest"}
    payload = [{**{k: v for k, v in r.items() if k not in skip}, "amc_id": amcs[r["amc"]]} for r in rows]
    t = Scheme.__table__.c
    for i in range(0, len(payload), 2000):
        stmt = insert(Scheme).values(payload[i : i + 2000])
        x = stmt.excluded
        newer = or_(t.nav_date.is_(None), x.nav_date >= t.nav_date)  # never step back to an older NAV
        db.execute(
            stmt.on_conflict_do_update(
                index_elements=["amfi_code"],
                set_={
                    "nav": case((newer, x.nav), else_=t.nav), "nav_date": case((newer, x.nav_date), else_=t.nav_date),
                    "name": x.name, "isin": func.coalesce(x.isin, t.isin), "category": x.category,
                    "sub_category": x.sub_category, "plan": x.plan, "option": x.option, "is_elss": x.is_elss,
                    "is_closed_ended": x.is_closed_ended,
                },
            )
        )
    isins, ambiguous = _upsert_isins(db, rows)
    # today's NAV also goes into history for schemes we already track
    tracked = set(db.scalars(select(NavHistory.scheme_id).distinct()))
    history = 0
    if tracked:
        latest = [
            {"scheme_id": s.id, "date": s.nav_date, "nav": s.nav}
            for s in db.scalars(select(Scheme).where(Scheme.id.in_(tracked)))
            if s.nav is not None and s.nav_date
        ]
        for i in range(0, len(latest), 5000):
            history += db.execute(insert(NavHistory).values(latest[i : i + 5000]).on_conflict_do_nothing()).rowcount or 0
    db.commit()
    return {
        "schemes": len(payload), "isins": isins, "ambiguous_isins": ambiguous, "history_rows": history,
        "nav_date": max(r["nav_date"] for r in rows).isoformat(),
    }


def refresh_navs(db: Session, text: str | None = None) -> dict:
    """Load NAVAll: new schemes are added; existing ones get their latest NAV, name, ISIN,
    category, plan and option; both ISINs of every scheme go into `scheme_isins`; and the
    day's NAV is added to the history of every scheme we already track."""
    return _sync(db, text)


def sync_schemes(db: Session, text: str | None = None) -> int:
    """The number of scheme rows refreshed (kept for the seed)."""
    return _sync(db, text)["schemes"]


# ------------------------------------------------------------------------------- history

def fetch_history(code: int, since: date, client: httpx.Client | None = None) -> list[tuple[date, Decimal]]:
    url = HISTORY.format(code=code)
    response = client.get(url, timeout=60) if client else httpx.get(url, timeout=60)
    response.raise_for_status()
    data = response.json().get("data", [])
    out = []
    for row in data:
        try:
            d = datetime.strptime(row["date"], "%d-%m-%Y").date()
            nav = Decimal(row["nav"])
        except (ValueError, InvalidOperation, KeyError, TypeError):
            continue
        if d >= since and nav > 0:
            out.append((d, nav))
    return sorted(out)


def _store(db: Session, scheme_id: int, rows: list[tuple[date, Decimal]]) -> None:
    for i in range(0, len(rows), 3000):
        db.execute(
            insert(NavHistory)
            .values([{"scheme_id": scheme_id, "date": d, "nav": n} for d, n in rows[i : i + 3000]])
            .on_conflict_do_nothing()
        )


def load_history(db: Session, scheme: Scheme, since: date) -> list[tuple[date, Decimal]]:
    rows = fetch_history(scheme.amfi_code, since)
    _store(db, scheme.id, rows)
    db.commit()
    return rows


def held_schemes(db: Session) -> dict[int, date]:
    """Every scheme with a transaction in any folio, with its first transaction date."""
    return dict(db.execute(select(Transaction.scheme_id, func.min(Transaction.date)).group_by(Transaction.scheme_id)).all())


def wanted_from(first_txn: date | None) -> date:
    """History must reach back to the first transaction and to 31 Jan 2018 (with a few days
    before it, so the last NAV on or before that day is there for any scheme)."""
    gf = GRANDFATHER_DATE - GRANDFATHER_LEAD
    return min(first_txn, gf) if first_txn else gf


def weekdays(a: date, b: date) -> int:
    """Monday to Friday days from a to b, both included."""
    if b < a:
        return 0
    full, rest = divmod((b - a).days + 1, 7)
    return full * 5 + sum(1 for i in range(rest) if (a.weekday() + i) % 7 < 5)


def history_stats(db: Session, ids: list[int]) -> dict[int, list[tuple[date, date, int]]]:
    """Per scheme and calendar year: first and last NAV date and how many weekday NAVs we hold.
    Liquid funds also publish weekend NAVs, so only weekdays are counted."""
    year = func.extract("year", NavHistory.date)
    rows = db.execute(
        select(NavHistory.scheme_id, func.min(NavHistory.date), func.max(NavHistory.date),
               func.count().filter(func.extract("isodow", NavHistory.date) < 6))
        .where(NavHistory.scheme_id.in_(ids)).group_by(NavHistory.scheme_id, year).order_by(NavHistory.scheme_id, year)
    ).all() if ids else []
    out: dict[int, list[tuple[date, date, int]]] = defaultdict(list)
    for sid, lo, hi, n in rows:
        out[sid].append((lo, hi, n))
    return out


def has_gaps(years: list[tuple[date, date, int]]) -> bool:
    """A year (between the first and last NAV we hold) missing more weekdays than holidays explain."""
    if not years:
        return False
    first, last = years[0][0], years[-1][1]
    for lo, hi, n in years:
        a, b = max(first, date(lo.year, 1, 1)), min(last, date(lo.year, 12, 31))
        expected = weekdays(a, b)
        if expected - n > expected * HOLIDAY_SHARE + 3:
            return True
    return False


def backfill_reason(scheme: Scheme, want: date, years: list[tuple[date, date, int]], before: NavBackfill | None,
                    now: datetime, refetch_days: int) -> str | None:
    """Why a held scheme's history should be downloaded (again), or None when it is complete.

    - new: no history, or no download has worked yet (an error, or mfapi answered with no NAVs)
    - start: it does not reach back to the first transaction / 31 Jan 2018, and no earlier
      download showed that the scheme starts later
    - end: it stops more than TAIL_DAYS before the scheme's latest NAV (missed daily refreshes)
    - gaps: a year misses more weekdays than holidays explain
    - stale: the last download is older than `refetch_days`, which also fills single missed days
    Rows insert with ON CONFLICT DO NOTHING, so downloading again is always safe."""
    ok = before is not None and before.error is None and (before.rows or 0) > 0
    if not years:
        return "new"
    if before is not None and not ok:
        return "new"
    first, last = years[0][0], years[-1][1]
    since = (now - before.fetched_at) if ok and before.fetched_at else None
    starts_later = ok and before.wanted_from <= want and before.first_date is not None and first <= before.first_date
    if first > want + GRANDFATHER_LEAD and not starts_later:
        return "start"
    if scheme.nav_date and last < scheme.nav_date - timedelta(days=TAIL_DAYS) and (since is None or since >= TAIL_RETRY):
        return "end"
    if has_gaps(years) and (since is None or since >= GAP_RETRY):
        return "gaps"
    if refetch_days and since is not None and since >= timedelta(days=refetch_days):
        return "stale"
    return None


def backfill_history(
    db: Session,
    scheme_ids: list[int] | None = None,
    *,
    client: httpx.Client | None = None,
    throttle: float | None = None,
    force: bool = False,
) -> dict:
    """Download the full NAV history from mfapi.in for held schemes (all of them when
    `scheme_ids` is None), one scheme at a time with at least `throttle` seconds between
    downloads. A scheme is skipped when its history is complete (see backfill_reason): it
    reaches back far enough, reaches the latest NAV, has no gaps and was not downloaded too
    long ago. A download that fails or brings no NAVs is tried again on the next run."""
    throttle = amfi_settings.mfapi_throttle_seconds if throttle is None else throttle
    held = held_schemes(db)
    ids = sorted(held) if scheme_ids is None else sorted(set(scheme_ids))
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_(ids)))} if ids else {}
    stats = history_stats(db, ids)
    done = {b.scheme_id: b for b in db.scalars(select(NavBackfill).where(NavBackfill.scheme_id.in_(ids)))} if ids else {}
    now = datetime.now(UTC)

    result: dict = {"checked": len(ids), "skipped": 0, "fetched": 0, "rows": 0, "reasons": defaultdict(int), "failed": [],
                    "missing": [], "without_31jan2018": []}
    own_client = client is None
    client = client or httpx.Client(follow_redirects=True)
    last_call: float | None = None
    try:
        for scheme_id in ids:
            scheme = schemes.get(scheme_id)
            if scheme is None:
                result["missing"].append(scheme_id)
                continue
            want = wanted_from(held.get(scheme_id))
            reason = "forced" if force else backfill_reason(
                scheme, want, stats.get(scheme_id, []), done.get(scheme_id), now, amfi_settings.mfapi_refetch_days)
            if reason is None:
                result["skipped"] += 1
                continue
            result["reasons"][reason] += 1
            if last_call is not None:
                wait = throttle - (_clock() - last_call)
                if wait > 0:
                    _sleep(wait)
            last_call = _clock()
            try:
                rows = fetch_history(scheme.amfi_code, want, client)
                if not rows:  # mfapi answers 200 with no data for codes it does not carry (yet)
                    raise ValueError("mfapi returned no NAVs")
            except Exception as exc:  # noqa: BLE001 - one bad scheme must not stop the rest
                log.warning("NAV history for scheme %s failed: %s", scheme.amfi_code, exc)
                result["failed"].append({"scheme_id": scheme_id, "amfi_code": scheme.amfi_code, "error": str(exc)[:200]})
                _mark(db, scheme_id, want, [], str(exc)[:300] or type(exc).__name__)
                db.commit()
                continue
            _store(db, scheme_id, rows)
            _mark(db, scheme_id, want, rows, None)
            db.commit()
            result["fetched"] += 1
            result["rows"] += len(rows)
            if rows[0][0] <= GRANDFATHER_DATE and not any(
                GRANDFATHER_DATE - GRANDFATHER_LEAD <= d <= GRANDFATHER_DATE for d, _ in rows
            ):
                result["without_31jan2018"].append(scheme_id)
    finally:
        if own_client:
            client.close()
    result["reasons"] = dict(result["reasons"])
    return result


def _mark(db: Session, scheme_id: int, want: date, rows: list[tuple[date, Decimal]], error: str | None) -> None:
    values = {
        "scheme_id": scheme_id, "wanted_from": want, "first_date": rows[0][0] if rows else None,
        "last_date": rows[-1][0] if rows else None, "rows": len(rows), "error": error, "fetched_at": func.now(),
    }
    stmt = insert(NavBackfill).values(values)
    db.execute(stmt.on_conflict_do_update(index_elements=["scheme_id"], set_={k: v for k, v in values.items() if k != "scheme_id"}))


def nav_on_grandfather_date(db: Session, scheme_id: int) -> Decimal | None:
    """The NAV on 31 Jan 2018, or the last one before it."""
    return db.scalar(
        select(NavHistory.nav)
        .where(NavHistory.scheme_id == scheme_id, NavHistory.date <= GRANDFATHER_DATE,
               NavHistory.date >= GRANDFATHER_DATE - GRANDFATHER_LEAD)
        .order_by(NavHistory.date.desc())
        .limit(1)
    )


if __name__ == "__main__":
    import sys

    from ..db import SessionLocal

    with SessionLocal() as session:
        if "--backfill" in sys.argv:
            print(backfill_history(session))
        else:
            print(refresh_navs(session))
