"""Risk profiling, model portfolios and drift.

    q = risk.questionnaire(db, firm_id)                  # the firm's questionnaire, or the default
    a = risk.submit(db, firm_id, client, answers, user, filled_by="office")
    risk.status_report(db, firm_id, arn_id=None)          # pending | link_sent | submitted | expired
    risk.client_fit(db, firm_id, client_id)              # actual allocation against the model

The questionnaire is scored: each option carries points and the total maps to one of five
profiles through the bands (the lowest score each profile starts at). A profile lasts
`review_months` from the day it is answered; after that it is due for review.

A model portfolio is a set of weights (percent) over a few allocation buckets that every scheme
falls into by its SEBI category (`bucket_for`). Drift is half the sum of the gaps between the
actual and the model weights: the share of the money that would have to move to match the model.
It counts all of the client's mutual funds, including those held elsewhere, because the model is
about the investor's whole mix.
"""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..model_parts.risk import RiskAssessment, RiskModel, RiskQuestionnaire
from ..models import Client, Firm, Scheme, User

# ---------------------------------------------------------------- profiles

PROFILES = ("Conservative", "Moderately conservative", "Moderate", "Moderately aggressive", "Aggressive")

PROFILE_NOTES = {
    "Conservative": "Keeping what you have matters most. Mostly debt and liquid funds, with a little equity.",
    "Moderately conservative": "Mainly steady, with some growth. Led by debt, with a modest share in equity.",
    "Moderate": "A balance of growth and steadiness: about half in equity, the rest in debt and hybrid funds.",
    "Moderately aggressive": "Growth first, accepting ups and downs. Mostly equity, with some debt to soften falls.",
    "Aggressive": "The most growth over the long run, accepting big swings. Almost all in equity.",
}

# words people and older records use for each profile (the seed and imports use some of these)
_ALIASES = {
    "Conservative": ("conservative", "low", "very low", "low risk", "safe", "capital protection"),
    "Moderately conservative": ("moderately conservative", "moderate conservative", "low to moderate", "low moderate",
                                "conservative moderate", "cautious"),
    "Moderate": ("moderate", "balanced", "medium", "moderate risk"),
    "Moderately aggressive": ("moderately aggressive", "moderate aggressive", "moderately high", "growth",
                              "moderate to high", "moderately high risk"),
    "Aggressive": ("aggressive", "high", "very high", "high risk", "very aggressive"),
}


def normal_profile(value: str | None) -> str | None:
    """One of PROFILES for a free-text profile ("Growth" → "Moderately aggressive"), or None."""
    if not value:
        return None
    text = re.sub(r"[^a-z ]+", " ", value.lower()).strip()
    text = re.sub(r"\s+", " ", text)
    for profile, words in _ALIASES.items():
        if text in words:
            return profile
    return None


# ---------------------------------------------------------------- the default questionnaire

DEFAULT_TITLE = "Investor risk profile"
DEFAULT_REVIEW_MONTHS = 12


def _q(key: str, text: str, *labels: str) -> dict:
    return {"key": key, "text": text, "options": [{"label": label, "score": i + 1} for i, label in enumerate(labels)]}


DEFAULT_QUESTIONS: list[dict] = [
    _q("age", "How old are you?", "Over 60", "51 to 60", "41 to 50", "30 to 40", "Under 30"),
    _q("horizon", "When will you need most of this money?",
       "Within a year", "In 1 to 3 years", "In 3 to 5 years", "In 5 to 10 years", "In more than 10 years"),
    _q("income", "How steady is your income?",
       "No regular income", "A pension or rent only", "A salary or business income that could change",
       "A steady salary or business income", "Steady and rising, with more than one source"),
    _q("emergency", "How many months of expenses have you set aside for emergencies?",
       "None", "Less than 3 months", "3 to 6 months", "6 to 12 months", "More than 12 months"),
    _q("dependants", "How many people depend on your income?", "4 or more", "3", "2", "1", "Nobody"),
    _q("experience", "Which of these have you invested in before?",
       "Only bank deposits or small savings schemes", "Debt or hybrid funds",
       "Equity funds, for less than 3 years", "Equity funds or shares, for 3 to 7 years",
       "Equity for more than 7 years, through at least one big fall"),
    _q("fall", "If your investments fell 20% in a few months, what would you do?",
       "Sell everything", "Sell some of them", "Wait, and stop new investments", "Hold, and keep my SIPs going",
       "Invest more while prices are low"),
    _q("aim", "What matters most to you with this money?",
       "Not losing any of it", "A steady income with little risk", "Some growth, with small ups and downs",
       "Good growth, accepting ups and downs", "The most growth, accepting big swings"),
]
# lowest score of each profile; eight questions of 1 to 5 points give 8 to 40
DEFAULT_BANDS: list[dict] = [
    {"profile": "Conservative", "min": 8},
    {"profile": "Moderately conservative", "min": 15},
    {"profile": "Moderate", "min": 21},
    {"profile": "Moderately aggressive", "min": 28},
    {"profile": "Aggressive", "min": 34},
]


# ---------------------------------------------------------------- allocation buckets and models

BUCKETS: list[tuple[str, str, str]] = [
    ("large_cap", "Large cap", "Large cap funds, Nifty and Sensex index funds and equity ETFs"),
    ("mid_small", "Mid and small cap", "Mid cap and small cap funds, and their index funds"),
    ("flexi_multi", "Flexi and multi cap", "Flexi, multi, large and mid, ELSS, focused, value and contra funds"),
    ("sectoral", "Sectoral and thematic", "Funds, index funds and ETFs that buy one sector or theme"),
    ("hybrid", "Hybrid", "Balanced advantage, aggressive and conservative hybrid, multi asset, arbitrage, equity savings"),
    ("debt", "Debt", "Short, medium and long duration, corporate bond, gilt, credit risk and debt index funds"),
    ("liquid", "Liquid and money market", "Liquid, overnight and money market funds"),
    ("other", "Gold, overseas and other", "Gold and silver, overseas funds, fund of funds, retirement and children's funds"),
]
BUCKET_KEYS = tuple(k for k, _, _ in BUCKETS)
BUCKET_LABEL = {k: label for k, label, _ in BUCKETS}

DEFAULT_MODELS: dict[str, dict[str, float]] = {
    "Conservative": {"large_cap": 10, "flexi_multi": 5, "hybrid": 15, "debt": 50, "liquid": 15, "other": 5},
    "Moderately conservative": {"large_cap": 15, "flexi_multi": 10, "hybrid": 20, "debt": 40, "liquid": 10, "other": 5},
    "Moderate": {"large_cap": 20, "mid_small": 10, "flexi_multi": 15, "hybrid": 15, "debt": 30, "liquid": 5, "other": 5},
    "Moderately aggressive": {"large_cap": 25, "mid_small": 15, "flexi_multi": 20, "sectoral": 5, "hybrid": 10,
                              "debt": 20, "other": 5},
    "Aggressive": {"large_cap": 30, "mid_small": 25, "flexi_multi": 25, "sectoral": 5, "hybrid": 5, "debt": 5,
                   "other": 5},
}
DEFAULT_DRIFT_PCT = 10

# A passive scheme in AMFI's "Other" group is debt only when its name marks a fixed-income index.
# Words like "PSU" or "financial services" alone are not enough: Nifty PSU Bank BeES is all equity,
# and the CRISIL-IBX financial services indices are debt, so the debt check runs before the sector one.
_DEBT_WORDS = ("gilt", "sdl", "g-sec", "gsec", "bond", "t-bill", "tbill", "crisil", "ibx", "treasury",
               "target maturity", "debt")
_LIQUID_WORDS = ("liquid", "overnight", "money market", "1d rate")
_OVERSEAS_WORDS = ("overseas", "international", "global", "nasdaq", "s&p 500", "us equity", "world", "emerging market",
                   "hang seng", "nyse", "fang+", "fang +", "japan", "china", "taiwan", "europe")
# index funds and ETFs that buy one sector or theme (matched at the start of a word; "it" as a whole word).
# Checked before size, so "Nifty MidSmall Healthcare" or "Nifty 500 Healthcare" count as sectoral.
_SECTOR_RE = re.compile(
    r"\b(?:it\b|niftyit|information tech|bank|financial|insurance|capital market|pharma|healthcare|hospital"
    r"|auto|ev\b|realty|reit|real estate|housing|infra|cement|fmcg|consum|energy|oil|power|psu|pse\b|cpse"
    r"|metal|commodit|chemical|defence|railway|manufactur|digital|internet|tech|media|tourism|mnc\b"
    r"|logistic|environment|ipo\b|esg\b|business group|services sector)")
_MID_SMALL_WORDS = ("midcap", "mid cap", "smallcap", "small cap", "microcap", "micro cap", "midsmall")
_BROAD_WORDS = ("largemid", "large midcap", "large mid cap", "large & midcap", "large and midcap",
                "nifty 500", "nifty500", "bse 500", "bse 1000", "total market", "multicap", "multi cap",
                "flexicap", "flexi cap")


def _is_passive(sub: str, name: str) -> bool:
    return ("index" in sub or "etf" in sub or " index" in f" {name}" or " etf" in f" {name}"
            or "bees" in name)


def bucket_for(scheme: Scheme) -> str:
    """The allocation bucket a scheme counts in, from its SEBI category and name."""
    sub = (scheme.sub_category or "").lower()
    name = (scheme.name or "").lower()
    cat = scheme.category or ""
    if any(w in sub or w in name for w in ("gold", "silver")):
        return "other"
    if any(w in sub or w in name for w in _OVERSEAS_WORDS):
        return "other"
    if cat == "Debt":
        return "liquid" if any(w in sub for w in ("liquid", "overnight", "money market")) else "debt"
    if cat == "Hybrid":
        return "hybrid"
    passive = _is_passive(sub, name)
    if cat == "Other" and passive:
        if any(w in name for w in _LIQUID_WORDS):
            return "liquid"
        if any(w in name for w in _DEBT_WORDS):
            # an equity index blended with gilts, such as "Nifty LargeMidcap250 Plus 8-13yr G-Sec 70:30"
            return "hybrid" if any(w in name for w in _BROAD_WORDS + _MID_SMALL_WORDS) else "debt"
    if cat == "Equity" or passive:
        if "sectoral" in sub or "thematic" in sub:
            return "sectoral"
        if "large & mid" in sub or "large and mid" in sub:
            return "flexi_multi"
        if any(w in sub for w in ("mid cap", "small cap")):
            return "mid_small"
        if "large cap" in sub:
            return "large_cap"
        if passive:
            if _SECTOR_RE.search(name):
                return "sectoral"
            if any(w in name for w in _BROAD_WORDS):
                return "flexi_multi"
            if any(w in name for w in _MID_SMALL_WORDS):
                return "mid_small"
            return "large_cap"
        return "flexi_multi"
    return "other"


def variance(actual: Mapping[str, Decimal | float], weights: Mapping[str, float]) -> dict[str, Any]:
    """Actual allocation (rupees per bucket) against model weights (percent per bucket).

    Each row: the value and share held, the model's share, the gap in percentage points
    (actual − model) and the rupees to add (+) or take out (−) to match the model.
    `drift` is half the sum of the gaps, the share of the money that is in the wrong place;
    `largest` is the biggest single gap."""
    total = sum((float(v) for v in actual.values() if v and float(v) > 0), 0.0)
    rows, gaps = [], []
    for key, label, _ in BUCKETS:
        value = max(float(actual.get(key) or 0), 0.0)
        target = float(weights.get(key) or 0)
        if not value and not target:
            continue
        share = value / total * 100 if total else 0.0
        gap = share - target if total else None
        if gap is not None:
            gaps.append(gap)
        target_value = total * target / 100
        rows.append({
            "key": key, "label": label, "value": round(value, 2), "actual_pct": round(share, 2),
            "target_pct": round(target, 2), "diff_pct": None if gap is None else round(gap, 2),
            "target_value": round(target_value, 2), "change": round(target_value - value, 2),
        })
    return {
        "total": round(total, 2), "rows": rows,
        "drift": round(sum(abs(g) for g in gaps) / 2, 2) if total else None,
        "largest": round(max((abs(g) for g in gaps), default=0.0), 2) if total else None,
    }


def bucket_values(holdings: Iterable, schemes: Mapping[int, Scheme]) -> dict[str, Decimal]:
    out: dict[str, Decimal] = defaultdict(Decimal)
    for h in holdings:
        if h.value > 0:
            out[bucket_for(schemes[h.scheme_id])] += h.value
    return dict(out)


def allocations(db: Session, firm_id: int, client_ids: list[int]) -> dict[int, dict[str, Decimal]]:
    """client → bucket → rupees, for every mutual fund the clients hold (here and elsewhere)."""
    if not client_ids:
        return {}
    from .portfolio import build_book

    book = build_book(db, Scope(firm_id, list(client_ids), None, "all"))
    out: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for h in book.open:
        if h.value > 0:
            out[h.client_id][bucket_for(book.schemes[h.scheme_id])] += h.value
    return {c: dict(v) for c, v in out.items()}


# ---------------------------------------------------------------- questionnaire

class RiskInputError(ValueError):
    """A questionnaire, model or set of answers that cannot be used; the message says why."""


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40]


def score_range(questions: list[dict]) -> tuple[int, int]:
    lo = sum(min(int(o["score"]) for o in q["options"]) for q in questions)
    hi = sum(max(int(o["score"]) for o in q["options"]) for q in questions)
    return lo, hi


def clean_questionnaire(title: str, questions: list[dict], bands: list[dict], review_months: int) -> dict:
    """Check a questionnaire from the builder and return it tidied, or raise RiskInputError."""
    title = (title or "").strip()
    if not 2 <= len(title) <= 160:
        raise RiskInputError("Give the questionnaire a title of 2 to 160 characters")
    if not 1 <= int(review_months) <= 60:
        raise RiskInputError("Review every 1 to 60 months")
    if not 3 <= len(questions) <= 30:
        raise RiskInputError("Ask between 3 and 30 questions")
    out_q: list[dict] = []
    keys: set[str] = set()
    for i, q in enumerate(questions, start=1):
        text = str(q.get("text") or "").strip()
        if not 3 <= len(text) <= 300:
            raise RiskInputError(f"Question {i} needs its wording (3 to 300 characters)")
        key = _slug(str(q.get("key") or "")) or _slug(text) or f"q{i}"
        base, n = key, 2
        while key in keys:
            key, n = f"{base}_{n}", n + 1
        keys.add(key)
        options = q.get("options") or []
        if not 2 <= len(options) <= 8:
            raise RiskInputError(f"Question {i} needs 2 to 8 answers")
        out_o = []
        for j, o in enumerate(options, start=1):
            label = str(o.get("label") or "").strip()
            if not 1 <= len(label) <= 160:
                raise RiskInputError(f"Answer {j} of question {i} needs its wording")
            try:
                points = int(o.get("score"))
            except (TypeError, ValueError):
                raise RiskInputError(f"Answer {j} of question {i} needs points from 0 to 20") from None
            if not 0 <= points <= 20:
                raise RiskInputError(f"Answer {j} of question {i} needs points from 0 to 20")
            out_o.append({"label": label, "score": points})
        out_q.append({"key": key, "text": text, "options": out_o})
    lo, hi = score_range(out_q)
    if len(bands) != len(PROFILES):
        raise RiskInputError(f"Give the lowest score of each of the {len(PROFILES)} profiles")
    by_profile = {str(b.get("profile")): b for b in bands}
    if set(by_profile) != set(PROFILES):
        raise RiskInputError(f"The profiles are {', '.join(PROFILES)}")
    out_b = []
    for profile in PROFILES:
        try:
            out_b.append({"profile": profile, "min": int(by_profile[profile].get("min"))})
        except (TypeError, ValueError):
            raise RiskInputError(f"Give the lowest score for {profile}") from None
    if out_b[0]["min"] > lo:
        raise RiskInputError(f"{PROFILES[0]} must start at {lo} or less, the lowest score anyone can get")
    for a, b in zip(out_b, out_b[1:], strict=False):
        if b["min"] <= a["min"]:
            raise RiskInputError(f"{b['profile']} must start above {a['profile']} ({a['min']})")
    if out_b[-1]["min"] > hi:
        raise RiskInputError(f"{PROFILES[-1]} must start at {hi} or less, the highest score anyone can get")
    return {"title": title, "questions": out_q, "bands": out_b, "review_months": int(review_months)}


def questionnaire(db: Session, firm_id: int) -> dict:
    """The firm's questionnaire, or the built-in default."""
    row = db.scalar(select(RiskQuestionnaire).where(RiskQuestionnaire.firm_id == firm_id))
    if row is None:
        data = {"title": DEFAULT_TITLE, "questions": DEFAULT_QUESTIONS, "bands": DEFAULT_BANDS,
                "review_months": DEFAULT_REVIEW_MONTHS, "version": 0, "is_default": True, "updated_at": None}
    else:
        data = {"title": row.title, "questions": row.questions, "bands": row.bands, "review_months": row.review_months,
                "version": row.version, "is_default": False, "updated_at": row.updated_at}
    lo, hi = score_range(data["questions"])
    return {**data, "min_score": lo, "max_score": hi, "profiles": [{"name": p, "note": PROFILE_NOTES[p]} for p in PROFILES]}


def save_questionnaire(db: Session, firm_id: int, user: User, cleaned: dict) -> RiskQuestionnaire:
    row = db.scalar(select(RiskQuestionnaire).where(RiskQuestionnaire.firm_id == firm_id))
    if row is None:
        row = RiskQuestionnaire(firm_id=firm_id, version=0)
        db.add(row)
    row.title, row.questions, row.bands = cleaned["title"], cleaned["questions"], cleaned["bands"]
    row.review_months = cleaned["review_months"]
    row.version = (row.version or 0) + 1
    row.updated_by = user.id
    db.flush()
    return row


def profile_for(score: int, bands: list[dict]) -> str:
    """The profile whose band holds the score: the highest band that starts at or below it."""
    chosen = bands[0]["profile"]
    for b in sorted(bands, key=lambda b: b["min"]):
        if score >= b["min"]:
            chosen = b["profile"]
    return chosen


def score_answers(questions: list[dict], answers: Mapping[str, Any]) -> tuple[int, dict[str, int]]:
    """Total points for the chosen options (answers: question key → option index). Every
    question must be answered."""
    clean: dict[str, int] = {}
    total = 0
    for i, q in enumerate(questions, start=1):
        pick = answers.get(q["key"])
        if isinstance(pick, bool) or not isinstance(pick, int) or not 0 <= pick < len(q["options"]):
            raise RiskInputError(f"Answer question {i}: {q['text']}")
        clean[q["key"]] = pick
        total += int(q["options"][pick]["score"])
    return total, clean


def add_months(day: date, months: int) -> date:
    m = day.month - 1 + months
    y, m = day.year + m // 12, m % 12 + 1
    return date(y, m, min(day.day, calendar.monthrange(y, m)[1]))


def now() -> datetime:
    return datetime.now(UTC)


def _open_requests(db: Session, firm_id: int, client_id: int) -> list[RiskAssessment]:
    return list(db.scalars(select(RiskAssessment).where(
        RiskAssessment.firm_id == firm_id, RiskAssessment.client_id == client_id, RiskAssessment.status == "requested",
    ).order_by(RiskAssessment.id.desc())))


def submit(db: Session, firm_id: int, client: Client, answers: Mapping[str, Any], user: User | None,
           filled_by: str, today: date | None = None, notes: str | None = None) -> RiskAssessment:
    """Score the answers and record them as the client's profile. An open request becomes this
    submission (others are cancelled), and the client's risk_profile is set. Flushes."""
    today = today or date.today()
    q = questionnaire(db, firm_id)
    score, clean = score_answers(q["questions"], answers)
    profile = profile_for(score, q["bands"])
    open_rows = _open_requests(db, firm_id, client.id)
    row = open_rows[0] if open_rows else RiskAssessment(firm_id=firm_id, client_id=client.id)
    for other in open_rows[1:]:
        other.status = "cancelled"
    if row.id is None:
        db.add(row)
    row.status, row.submitted_at, row.submitted_by, row.filled_by = "submitted", now(), getattr(user, "id", None), filled_by
    row.questionnaire_version, row.questions, row.answers = q["version"], q["questions"], clean
    row.score, row.max_score, row.profile = score, q["max_score"], profile
    row.valid_until = add_months(today, q["review_months"])
    row.notes = (notes or "").strip()[:2000] or None
    client.risk_profile = profile
    db.flush()
    return row


# ---------------------------------------------------------------- status

STATUSES = ("pending", "link_sent", "submitted", "expired")
STATUS_LABEL = {"pending": "Pending", "link_sent": "Link sent", "submitted": "Submitted", "expired": "Expired"}


def latest(db: Session, firm_id: int, client_ids: Iterable[int]) -> dict[int, dict[str, RiskAssessment | None]]:
    """client → {"submitted": latest submission, "request": latest open request}."""
    ids = list(client_ids)
    out: dict[int, dict[str, RiskAssessment | None]] = {c: {"submitted": None, "request": None} for c in ids}
    if not ids:
        return out
    rows = db.scalars(select(RiskAssessment).where(
        RiskAssessment.firm_id == firm_id, RiskAssessment.client_id.in_(ids), RiskAssessment.status != "cancelled",
    ).order_by(RiskAssessment.id))
    for r in rows:
        slot = "submitted" if r.status == "submitted" else "request"
        cur = out[r.client_id][slot]
        if slot == "submitted":
            if cur is None or (r.submitted_at or now()) >= (cur.submitted_at or now()):
                out[r.client_id][slot] = r
        else:
            out[r.client_id][slot] = r
    return out


def status_of(found: dict[str, RiskAssessment | None], today: date) -> str:
    sub, req = found["submitted"], found["request"]
    if req is not None and (sub is None or (req.requested_at or now()) >= (sub.submitted_at or now())):
        return "link_sent"
    if sub is not None:
        return "submitted" if sub.valid_until is None or sub.valid_until >= today else "expired"
    return "pending"


def assessment_json(a: RiskAssessment | None, with_answers: bool = False) -> dict | None:
    if a is None:
        return None
    out = {
        "id": a.id, "status": a.status, "profile": a.profile, "score": a.score, "max_score": a.max_score,
        "submitted_at": a.submitted_at, "requested_at": a.requested_at, "filled_by": a.filled_by,
        "valid_until": a.valid_until, "notes": a.notes,
    }
    if with_answers and a.questions:
        out["answers"] = [
            {"question": q["text"], "answer": q["options"][a.answers[q["key"]]]["label"],
             "score": q["options"][a.answers[q["key"]]]["score"]}
            for q in a.questions if a.answers and q["key"] in a.answers and a.answers[q["key"]] < len(q["options"])
        ]
    return out


def drift_threshold(db: Session, firm_id: int) -> int:
    """The firm's drift alert threshold (percent), from its alert settings."""
    from .alerts import engine

    try:
        return int(engine.rule_settings(db, firm_id).get("model_drift", {}).get("params", {}).get("drift_pct", DEFAULT_DRIFT_PCT))
    except Exception:  # noqa: BLE001 - the page must show even if alert settings cannot be read
        return DEFAULT_DRIFT_PCT


def model_weights(db: Session, firm_id: int) -> dict[str, dict]:
    """profile → {"weights", "is_default", "notes", "updated_at"} for all five profiles."""
    rows = {r.profile: r for r in db.scalars(select(RiskModel).where(RiskModel.firm_id == firm_id))}
    out = {}
    for p in PROFILES:
        r = rows.get(p)
        if r is None:
            out[p] = {"weights": {k: float(v) for k, v in DEFAULT_MODELS[p].items()}, "is_default": True, "notes": None,
                      "updated_at": None}
        else:
            out[p] = {"weights": {k: float(v) for k, v in (r.weights or {}).items()}, "is_default": False,
                      "notes": r.notes, "updated_at": r.updated_at}
    return out


def clean_weights(weights: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, value in (weights or {}).items():
        if key not in BUCKET_KEYS:
            raise RiskInputError(f"Unknown part of the mix: {key}")
        try:
            v = round(float(value), 2)
        except (TypeError, ValueError):
            raise RiskInputError(f"{BUCKET_LABEL[key]} needs a percentage") from None
        if not 0 <= v <= 100:
            raise RiskInputError(f"{BUCKET_LABEL[key]} must be between 0% and 100%")
        if v:
            out[key] = v
    total = round(sum(out.values()), 2)
    if abs(total - 100) > 0.01:
        raise RiskInputError(f"The weights add up to {total:g}%; they must add up to 100%")
    return out


def save_model(db: Session, firm_id: int, profile: str, weights: dict[str, float], notes: str | None, user: User) -> RiskModel:
    row = db.scalar(select(RiskModel).where(RiskModel.firm_id == firm_id, RiskModel.profile == profile))
    if row is None:
        row = RiskModel(firm_id=firm_id, profile=profile)
        db.add(row)
    row.weights, row.notes, row.updated_by = weights, (notes or "").strip()[:2000] or None, user.id
    db.flush()
    return row


def fit(profile: str | None, values: Mapping[str, Decimal], models: dict[str, dict], threshold: int) -> dict | None:
    """The variance of one client's allocation against their profile's model, or None."""
    if profile is None:
        return None
    v = variance(values, models[profile]["weights"])
    return {**v, "profile": profile, "threshold": threshold,
            "over": v["drift"] is not None and v["drift"] >= threshold}


def client_fit(db: Session, firm_id: int, client: Client, today: date | None = None) -> dict:
    """Profile status, the latest answers and the fit against the model, for one client."""
    today = today or date.today()
    found = latest(db, firm_id, [client.id])[client.id]
    profile = normal_profile(client.risk_profile)
    models = model_weights(db, firm_id)
    threshold = drift_threshold(db, firm_id)
    values = allocations(db, firm_id, [client.id]).get(client.id, {}) if profile else {}
    return {
        "client_id": client.id, "name": client.name,
        "status": status_of(found, today), "profile": profile, "profile_text": client.risk_profile,
        "profile_note": PROFILE_NOTES.get(profile or ""),
        "current": assessment_json(found["submitted"], with_answers=True),
        "request": assessment_json(found["request"]),
        "fit": fit(profile, values, models, threshold),
        "basis": "Every mutual fund the client holds, here and elsewhere, valued at the latest NAV.",
    }


def status_report(db: Session, firm_id: int, arn_id: int | None = None, today: date | None = None,
                  client_ids: list[int] | None = None) -> dict:
    today = today or date.today()
    q = select(Client).where(Client.firm_id == firm_id)
    if arn_id is not None:
        q = q.where(Client.arn_id == arn_id)
    if client_ids is not None:
        q = q.where(Client.id.in_(client_ids))
    clients = list(db.scalars(q.order_by(Client.name)))
    ids = [c.id for c in clients]
    found = latest(db, firm_id, ids)
    logins = set(db.scalars(select(User.client_id).where(User.client_id.in_(ids), User.is_active.is_(True)))) if ids else set()
    profiles = {c.id: normal_profile(c.risk_profile) for c in clients}
    models = model_weights(db, firm_id)
    threshold = drift_threshold(db, firm_id)
    values = allocations(db, firm_id, [c for c, p in profiles.items() if p])
    counts = dict.fromkeys(STATUSES, 0)
    items = []
    for c in clients:
        f = found[c.id]
        status = status_of(f, today)
        counts[status] += 1
        sub, req = f["submitted"], f["request"]
        fitted = fit(profiles[c.id], values.get(c.id, {}), models, threshold) if profiles[c.id] else None
        items.append({
            "client_id": c.id, "name": c.name, "email": c.email, "has_login": c.id in logins, "arn_id": c.arn_id,
            "status": status, "status_label": STATUS_LABEL[status],
            "profile": profiles[c.id], "profile_text": c.risk_profile,
            "score": sub.score if sub else None, "max_score": sub.max_score if sub else None,
            "submitted_at": sub.submitted_at if sub else None, "valid_until": sub.valid_until if sub else None,
            "filled_by": sub.filled_by if sub else None, "requested_at": req.requested_at if req else None,
            "value": fitted["total"] if fitted else None, "drift": fitted["drift"] if fitted else None,
            "over": bool(fitted and fitted["over"]),
        })
    return {"today": today, "counts": counts, "threshold": threshold, "items": items}


# ---------------------------------------------------------------- asking the investor

def web_url() -> str:
    from .alerts.engine import web_url as alerts_web_url

    return alerts_web_url()


def has_login(db: Session, client_id: int) -> bool:
    return db.scalar(select(User.id).where(User.client_id == client_id, User.is_active.is_(True)).limit(1)) is not None


def request_message(firm: Firm, client: Client, questions: int) -> tuple[str, str]:
    first = (client.name or "").split(" ")[0] or "there"
    url = f"{web_url()}/my/risk-profile"
    subject = "A few questions to find the right mix of funds for you"
    body = (
        f"Dear {first},\n\n"
        f"{firm.name} would like to understand how much risk suits you, so the funds we suggest fit you. "
        f"It takes about five minutes: sign in and answer {questions} short questions.\n\n"
        f"{url}\n\n"
        "There are no right or wrong answers. Reply to this email if you would rather go through it with us.\n\n"
        f"{firm.name}"
    )
    return subject, body


def send_requests(db: Session, firm: Firm, clients: list[Client], user: User) -> dict:
    """Email each client a link to the questionnaire and record the request. Clients with no
    email address, no investor login, or who turned off reminders are skipped with the reason.
    Joins the caller's transaction (the email is queued in the outbox)."""
    from .email_templates import render_text_email
    from .engage import consent_block
    from .mailer import MailInputError, send_email, valid_address

    q = questionnaire(db, firm.id)
    sent: list[int] = []
    skipped: list[dict] = []
    for c in clients:
        why = None
        if not valid_address(c.email):
            why = "No email address"
        elif not has_login(db, c.id):
            why = "No investor login yet: invite them first, or fill it in for them"
        else:
            why = consent_block(db, c, "reminder")
        if why:
            skipped.append({"client_id": c.id, "name": c.name, "reason": why})
            continue
        subject, body = request_message(firm, c, len(q["questions"]))
        html, text = render_text_email(firm, subject, body, category="transactional")
        try:
            outbox = send_email(db, firm.id, c.email, subject, html, text, "transactional")
        except MailInputError as exc:
            skipped.append({"client_id": c.id, "name": c.name, "reason": str(exc)})
            continue
        if outbox.status == "suppressed":
            skipped.append({"client_id": c.id, "name": c.name, "reason": outbox.error or "The address is on the do-not-mail list"})
            continue
        open_rows = _open_requests(db, firm.id, c.id)
        row = open_rows[0] if open_rows else RiskAssessment(firm_id=firm.id, client_id=c.id, status="requested")
        if row.id is None:
            db.add(row)
        row.requested_at, row.requested_by = now(), user.id
        sent.append(c.id)
    db.flush()
    return {"sent": len(sent), "sent_ids": sent, "skipped": skipped}


def cancel_request(db: Session, firm_id: int, client_id: int) -> int:
    rows = _open_requests(db, firm_id, client_id)
    for r in rows:
        r.status = "cancelled"
    db.flush()
    return len(rows)


# ---------------------------------------------------------------- the investor's view

def investor_questions(q: dict) -> list[dict]:
    """The questions without their points, so nobody answers for the score."""
    return [{"key": x["key"], "text": x["text"], "options": [o["label"] for o in x["options"]]} for x in q["questions"]]
