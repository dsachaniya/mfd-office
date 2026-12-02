"""Portfolio health: a plain score with its workings, the market-cap split,
concentration, best and worst funds, and red flags.

Every number here can be traced: the score is the sum of named parts, each with
the rule that gave it. Nothing depends on data we do not have (fund holdings,
expense ratios), so the market-cap split is estimated from each fund's SEBI
category and says so.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..models import Client, Folio, PortfolioSync, Scheme, Transaction
from . import risk
from .portfolio import Book, Holding
from .rows import amc_names
from .rta.transactions import live

# share of large / mid / small for each SEBI equity category. SEBI sets minimums
# (e.g. multi cap 25% each); the rest is a typical split. An estimate, labelled as one.
CAP_SPLIT: dict[str, tuple[float, float, float]] = {
    "large cap": (0.9, 0.1, 0), "index": (1, 0, 0), "etf": (1, 0, 0),
    "large & mid": (0.5, 0.45, 0.05), "mid cap": (0.1, 0.8, 0.1), "small cap": (0.05, 0.1, 0.85),
    "multi cap": (0.45, 0.28, 0.27), "flexi": (0.65, 0.2, 0.15), "elss": (0.65, 0.2, 0.15),
    "focused": (0.7, 0.2, 0.1), "value": (0.65, 0.2, 0.15), "contra": (0.65, 0.2, 0.15),
    "dividend yield": (0.7, 0.2, 0.1), "sectoral": (0.6, 0.25, 0.15), "thematic": (0.6, 0.25, 0.15),
}
# categories where owning two funds mostly buys the same stocks twice
DUPLICATE_PRONE = ("large cap", "mid cap", "small cap", "flexi", "multi cap", "large & mid", "elss", "focused", "value", "index")


def _kind(s: Scheme) -> str:
    sub = (s.sub_category or "").lower()
    name = s.name.lower()
    if s.is_elss or "elss" in sub or "tax saver" in name:
        return "elss"
    if "index" in sub or "nifty" in name and "index" in name or "sensex" in name:
        return "index"
    for key in CAP_SPLIT:
        if key in sub or (key in name and s.category == "Equity"):
            return key
    return ""


def _label(s: Scheme) -> str:
    k = _kind(s)
    names = {"elss": "Tax saver (ELSS)", "index": "Index", "large & mid": "Large & mid cap", "flexi": "Flexi cap"}
    if k:
        return names.get(k, k.title())
    return s.sub_category or s.category


def inr(x: Decimal | float) -> str:
    """1234567 -> '₹12,34,567' (Indian grouping)."""
    n = f"{abs(float(x)):.0f}"
    head, tail = n[:-3], n[-3:]
    while len(head) > 2:
        tail = f"{head[-2:]},{tail}"
        head = head[:-2]
    return f"₹{head + ',' if head else ''}{tail}"


def _part(key: str, label: str, points: float, max_points: int, note: str) -> dict:
    return {"key": key, "label": label, "points": round(max(0.0, min(points, max_points)), 1), "max": max_points, "note": note}


def _lerp(x: float, good: float, bad: float, max_points: int) -> float:
    """Full points at or better than `good`, none at or worse than `bad`."""
    if good == bad:
        return max_points
    t = (x - good) / (bad - good)
    return max_points * (1 - max(0.0, min(1.0, t)))


def estimated_keys(db: Session, client_ids: list[int] | None, firm_id: int) -> set[tuple[int, int]]:
    """(folio, scheme) whose cost was estimated: a statement that began with units already held."""
    q = select(Transaction.folio_id, Transaction.scheme_id).where(
        Transaction.firm_id == firm_id, Transaction.source == "cas",
        Transaction.rta_ref.like("CAS:%:OPEN:%") | Transaction.rta_ref.like("CAS:%:BAL:%"))
    if client_ids is not None:
        q = q.where(Transaction.client_id.in_(client_ids))
    return set(db.execute(q).all())


def detected_sips(db: Session, scope: Scope, today: date) -> list[dict]:
    """SIP instalments seen in the last 40 days of transactions, one per fund (the latest).
    Follows the scope like the book does: its clients, its ARN (the folio's), what is held where,
    and only rows that count (a reversed or bounced instalment is not a running SIP)."""
    q = (select(Transaction.folio_id, Transaction.scheme_id, Transaction.amount, Transaction.date)
         .where(Transaction.firm_id == scope.firm_id, Transaction.type == "sip", Transaction.date >= today - timedelta(days=40),
                live())
         .order_by(Transaction.date, Transaction.id))
    if scope.client_ids is not None:
        q = q.where(Transaction.client_id.in_(scope.client_ids))
    if scope.arn_id is not None or scope.held != "all":
        q = q.join(Folio, Folio.id == Transaction.folio_id)
        if scope.arn_id is not None:
            q = q.where(Folio.arn_id == scope.arn_id)
        if scope.held != "all":
            q = q.where(Folio.held_via == scope.held)
    latest: dict[tuple[int, int], tuple[Decimal, date]] = {}
    for folio_id, scheme_id, amount, day in db.execute(q).all():
        latest[(folio_id, scheme_id)] = (amount, day)
    return [{"folio_id": k[0], "scheme_id": k[1], "amount": float(v[0]), "last_date": v[1]} for k, v in latest.items()]


def health(db: Session, scope: Scope, book: Book) -> dict:
    today = book.as_on
    held: list[Holding] = sorted(book.open, key=lambda h: -h.value)
    total = sum((h.value for h in held), Decimal(0))
    if not held or total <= 0:
        return {"empty": True}
    share = {id(h): float(h.value / total) for h in held}
    estimated = estimated_keys(db, scope.client_ids, scope.firm_id)
    is_est = {id(h): (h.folio_id, h.scheme_id) in estimated for h in held}

    # concentration
    shares = [share[id(h)] for h in held]
    top = {n: round(sum(shares[:n]) * 100, 1) for n in (1, 3, 5, 10)}

    # market cap (equity part), estimated from categories
    cap = {"Large": 0.0, "Mid": 0.0, "Small": 0.0}
    equity_value = 0.0
    by_type: dict[str, float] = defaultdict(float)
    by_label: dict[str, list[Holding]] = defaultdict(list)
    for h in held:
        s = book.schemes[h.scheme_id]
        v = float(h.value)
        k = _kind(s)
        by_type["Equity" if k else s.category] += v
        if s.category == "Equity" or k:
            split = CAP_SPLIT.get(k, (0.6, 0.25, 0.15))
            equity_value += v
            for name, w in zip(cap, split, strict=True):
                cap[name] += v * w
        if k in DUPLICATE_PRONE:
            by_label[_label(s)].append(h)
    small_mid = (cap["Mid"] + cap["Small"]) / equity_value * 100 if equity_value else 0.0
    duplicates = {label: hs for label, hs in by_label.items() if len(hs) > 1}
    extra_funds = sum(len(hs) - 1 for hs in duplicates.values())

    # score: six named parts, 100 in all
    n = len(held)
    known = sum(shares[i] for i, h in enumerate(held) if not is_est[id(h)])
    parts = [
        _part("largest", "No single fund too big", _lerp(top[1], 20, 50, 20), 20,
              f"Largest fund is {top[1]:.0f}% of the portfolio (full marks at 20% or less)"),
        _part("top3", "Spread beyond the top three", _lerp(top[3], 50, 90, 15), 15,
              f"Top three funds hold {top[3]:.0f}% (full marks at 50% or less)"),
        _part("overlap", "No funds doing the same job", 20 - 7 * extra_funds, 20,
              "No two funds in the same category" if not extra_funds else
              f"{extra_funds} extra fund{'s' if extra_funds > 1 else ''} in a category already held"),
        _part("count", "A manageable number of funds",
              10 if 4 <= n <= 10 else (n / 4 * 10 if n < 4 else _lerp(n, 10, 18, 10)), 10, f"{n} funds (4 to 10 is easy to track)"),
        _part("tilt", "Risk from small and mid caps", _lerp(small_mid, 45, 80, 15) if equity_value else 15, 15,
              f"About {small_mid:.0f}% of the equity money is in mid and small caps (full marks at 45% or less)"),
        _part("data", "Complete purchase history", known * 20, 20,
              "Every fund has its full purchase history" if known > 0.999 else
              f"{(1 - known) * 100:.0f}% of the value has estimated costs; gains and XIRR there are rough"),
    ]
    score = round(sum(p["points"] for p in parts))
    grade = "Strong" if score >= 80 else "Good" if score >= 65 else "Fair" if score >= 50 else "Needs attention"

    def fund(h: Holding) -> dict:
        s = book.schemes[h.scheme_id]
        return {"folio_id": h.folio_id, "scheme_id": h.scheme_id, "scheme": s.name, "label": _label(s),
                "value": float(h.value), "share": round(share[id(h)] * 100, 1),
                "gain": float(h.gain), "abs_return": h.abs_return, "xirr": h.xirr(today), "estimated": is_est[id(h)]}

    ranked = [h for h in held if not is_est[id(h)] and h.abs_return is not None]
    ranked.sort(key=lambda h: -(h.abs_return or 0))

    # red flags, most serious first
    flags: list[dict] = []
    for label, hs in sorted(duplicates.items(), key=lambda kv: -len(kv[1])):
        flags.append({"level": "warn", "title": f"{len(hs)} {label} funds",
                      "detail": "Funds in the same category tend to hold many of the same stocks, so the extra ones add little spread.",
                      "funds": [fund(h) for h in hs]})
    if top[1] > 30:
        flags.append({"level": "warn", "title": f"One fund is {top[1]:.0f}% of the portfolio",
                      "detail": "A single fund's bad year would move the whole portfolio.", "funds": [fund(held[0])]})
    if equity_value and small_mid > 60:
        flags.append({"level": "warn", "title": f"{small_mid:.0f}% of equity in mid and small caps",
                      "detail": "These swing more than large caps, both up and down. Estimated from each fund's category.", "funds": []})
    losers = [h for h in held if not is_est[id(h)] and h.gain < 0 and h.first_date and h.first_date < today - timedelta(days=365)]
    if losers:
        flags.append({"level": "warn", "title": f"{len(losers)} fund{'s' if len(losers) > 1 else ''} below cost after a year or more",
                      "detail": "Worth a look at why: the market, the category, or the fund itself.", "funds": [fund(h) for h in losers]})
    est = [h for h in held if is_est[id(h)]]
    if est:
        flags.append({"level": "info", "title": f"Estimated costs for {len(est)} fund{'s' if len(est) > 1 else ''}",
                      "detail": "The statement began with units already held, so their purchase prices are guessed. Fetch or upload a statement from the first investment for exact gains and XIRR.",
                      "funds": [fund(h) for h in est]})

    # ELSS lock-in: lots bought in the last three years
    locked = Decimal(0)
    next_unlock: date | None = None
    for h in held:
        if book.schemes[h.scheme_id].is_elss or _kind(book.schemes[h.scheme_id]) == "elss":
            for lot in h.lots:
                ends = lot.date.replace(year=lot.date.year + 3) if not (lot.date.month == 2 and lot.date.day == 29) else lot.date + timedelta(days=1096)
                if ends > today and not is_est[id(h)]:
                    locked += lot.units * h.nav
                    next_unlock = min(next_unlock or ends, ends)
    if locked > 0:
        flags.append({"level": "info", "title": f"{inr(locked)} of tax-saver units still locked in",
                      "detail": f"ELSS units can be sold three years after each purchase. Next units free up on {next_unlock:%d %b %Y}.", "funds": []})

    # freshness of what is held elsewhere
    last_sync = None
    if scope.client_ids:
        last_sync = db.scalar(select(func.max(PortfolioSync.completed_at)).where(
            PortfolioSync.client_id.in_(scope.client_ids), PortfolioSync.status == "done"))
    ext = [h for h in held if book.folios[h.folio_id].held_via == "external"]
    ext_last = max((h.last_date for h in ext if h.last_date), default=None)
    if ext and ext_last and ext_last < today - timedelta(days=45) and not (last_sync and last_sync.date() > today - timedelta(days=45)):
        flags.append({"level": "info", "title": "Funds held elsewhere may be out of date",
                      "detail": f"Their latest entry is from {ext_last:%d %b %Y}. New SIPs or redemptions since then are missing until a fresh statement is added.",
                      "funds": []})

    # x-ray: the buckets the model portfolios use, and how much sits with each fund house
    buckets = risk.bucket_values(held, book.schemes)
    allocation = [{"key": k, "name": label, "value": round(float(buckets[k]), 2), "share": round(float(buckets[k] / total) * 100, 1)}
                  for k, label, _ in risk.BUCKETS if buckets.get(k)]
    names = amc_names(db)
    by_amc: dict[str, Decimal] = defaultdict(Decimal)
    amc_funds: dict[str, int] = defaultdict(int)
    for h in held:
        name = names.get(book.schemes[h.scheme_id].amc_id, "Other")
        by_amc[name] += h.value
        amc_funds[name] += 1
    amcs = [{"name": k, "value": round(float(v), 2), "share": round(float(v / total) * 100, 1), "funds": amc_funds[k]}
            for k, v in sorted(by_amc.items(), key=lambda kv: -kv[1])]
    if n >= 3 and len(amcs) > 0 and amcs[0]["share"] > 50:
        flags.append({"level": "warn", "title": f"{amcs[0]['share']:.0f}% with one fund house",
                      "detail": f"{amcs[0]['name']} manages most of the money. A problem at one fund house would touch most of the portfolio.",
                      "funds": [fund(h) for h in held if names.get(book.schemes[h.scheme_id].amc_id, "Other") == amcs[0]["name"]]})

    # against the client's risk profile and model portfolio (one client only)
    model = model_fit(db, scope, today)
    if model and model["fit"] and model["fit"]["over"]:
        f = model["fit"]
        gaps = sorted((r for r in f["rows"] if r["diff_pct"]), key=lambda r: -abs(r["diff_pct"]))[:2]
        flags.append({"level": "warn", "title": f"{f['drift']:.0f}% away from the {model['profile']} model portfolio",
                      "detail": "; ".join(f"{r['label']} is {r['actual_pct']:.0f}% against {r['target_pct']:.0f}% in the model" for r in gaps)
                      + ". Worth rebalancing towards the model.", "funds": []})
    if model and model["status"] == "expired":
        flags.append({"level": "info", "title": "Risk profile due for review",
                      "detail": f"It lapsed on {model['valid_until']:%d %b %Y}. Answer the questionnaire again so the model portfolio still fits.",
                      "funds": []})
    flags.sort(key=lambda fl: fl["level"] != "warn")  # most serious first; stable within a level

    sips = detected_sips(db, scope, today)
    nav_dates = [h.nav_date for h in held if h.nav_date]
    current_xirr = book.xirr(held)
    return {
        "empty": False,
        "score": score, "grade": grade, "parts": parts,
        "value": float(total), "funds": n,
        "concentration": top,
        "market_cap": [{"name": k, "value": round(v, 2)} for k, v in cap.items() if v > 0],
        "market_cap_note": "Estimated from each fund's SEBI category, not its actual stocks",
        "small_mid_share": round(small_mid, 1),
        "by_type": [{"name": k, "value": round(v, 2)} for k, v in sorted(by_type.items(), key=lambda kv: -kv[1])],
        "allocation": allocation,
        "amcs": amcs,
        "model": model,
        "best": [fund(h) for h in ranked[:3]],
        "worst": [fund(h) for h in ranked[::-1][:3] if (h.abs_return or 0) < (ranked[0].abs_return or 0)] if len(ranked) > 3 else [],
        "flags": flags,
        "xirr": {"current": current_xirr, "lifetime": book.xirr()},
        "sips_detected": {"count": len(sips), "monthly": round(sum(s["amount"] for s in sips), 2)},
        "data": {
            "nav_as_of": max(nav_dates) if nav_dates else None,
            "oldest_nav": min(nav_dates) if nav_dates else None,
            "elsewhere_last_entry": ext_last, "last_fetched": last_sync,
            "estimated_share": round((1 - known) * 100, 1),
        },
    }


def model_fit(db: Session, scope: Scope, today: date) -> dict | None:
    """For a single client: their risk profile's status and the fit of all their funds against
    the profile's model portfolio. None for a family or the whole firm."""
    if not scope.client_ids or len(scope.client_ids) != 1:
        return None
    client = db.get(Client, scope.client_ids[0])
    if client is None or client.firm_id != scope.firm_id:
        return None
    out = risk.client_fit(db, scope.firm_id, client, today)
    current = out["current"] or {}
    return {"status": out["status"], "profile": out["profile"], "profile_note": out["profile_note"],
            "valid_until": current.get("valid_until"), "fit": out["fit"], "basis": out["basis"]}
