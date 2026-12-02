"""Scheme master and NAVs from AMFI's public NAVAll.txt, history from mfapi.in.

Run daily:  python -m app.services.amfi
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..models import Amc, NavHistory, Scheme

NAV_ALL = "https://portal.amfiindia.com/spages/NAVAll.txt"
HISTORY = "https://api.mfapi.in/mf/{code}"
SECTION = re.compile(r"^(Open Ended|Close Ended|Interval Fund) Schemes\s*\((.*)\)\s*$", re.I)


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


def parse_nav_all(text: str) -> list[dict]:
    """Reads both layouts AMFI has used: 6 columns (plan and option inside the
    name) and 8 columns (Plan and Option on their own)."""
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
        isin = next((p for p in parts[1:3] if p.startswith("IN")), None)
        rows.append(
            {
                "amfi_code": code, "amc": amc, "name": name[:300], "category": category, "sub_category": sub[:80],
                "plan": "Direct" if "direct" in low else "Regular",
                "option": "IDCW" if any(k in low for k in ("idcw", "dividend", "payout", "bonus")) else "Growth",
                "isin": isin, "nav": nav, "nav_date": nav_date,
                "is_elss": "elss" in sub.lower() or "tax saver" in low,
                "is_closed_ended": closed,
            }
        )
    return rows


def sync_schemes(db: Session, text: str | None = None) -> int:
    """Insert new schemes and refresh every scheme's latest NAV."""
    if text is None:
        text = httpx.get(NAV_ALL, timeout=60, follow_redirects=True).text
    rows = parse_nav_all(text)
    amcs = {a.name: a.id for a in db.scalars(select(Amc))}
    for name in {r["amc"] for r in rows} - amcs.keys():
        amc = Amc(name=name)
        db.add(amc)
        db.flush()
        amcs[name] = amc.id
    payload = [{**{k: v for k, v in r.items() if k != "amc"}, "amc_id": amcs[r["amc"]]} for r in rows]
    for i in range(0, len(payload), 2000):
        stmt = insert(Scheme).values(payload[i : i + 2000])
        db.execute(
            stmt.on_conflict_do_update(
                index_elements=["amfi_code"],
                set_={"nav": stmt.excluded.nav, "nav_date": stmt.excluded.nav_date, "name": stmt.excluded.name},
            )
        )
    # today's NAV also goes into history for schemes we already track
    tracked = set(db.scalars(select(NavHistory.scheme_id).distinct()))
    if tracked:
        latest = [
            {"scheme_id": s.id, "date": s.nav_date, "nav": s.nav}
            for s in db.scalars(select(Scheme).where(Scheme.id.in_(tracked)))
            if s.nav is not None and s.nav_date
        ]
        if latest:
            db.execute(insert(NavHistory).values(latest).on_conflict_do_nothing())
    db.commit()
    return len(payload)


def fetch_history(code: int, since: date) -> list[tuple[date, Decimal]]:
    data = httpx.get(HISTORY.format(code=code), timeout=60).json().get("data", [])
    out = []
    for row in data:
        try:
            d = datetime.strptime(row["date"], "%d-%m-%Y").date()
            nav = Decimal(row["nav"])
        except (ValueError, InvalidOperation, KeyError):
            continue
        if d >= since and nav > 0:
            out.append((d, nav))
    return sorted(out)


def load_history(db: Session, scheme: Scheme, since: date) -> list[tuple[date, Decimal]]:
    rows = fetch_history(scheme.amfi_code, since)
    for i in range(0, len(rows), 3000):
        db.execute(
            insert(NavHistory)
            .values([{"scheme_id": scheme.id, "date": d, "nav": n} for d, n in rows[i : i + 3000]])
            .on_conflict_do_nothing()
        )
    db.commit()
    return rows


if __name__ == "__main__":
    from ..db import SessionLocal

    with SessionLocal() as session:
        print(f"{sync_schemes(session)} schemes refreshed")
