"""Client segments: rules combined with AND / OR that pick clients of one firm.

A segment is a group:

    {"match": "all", "rules": [
        {"field": "aum", "op": "gte", "value": 500000},
        {"match": "any", "rules": [
            {"field": "city", "op": "in", "value": ["Surat", "Pune"]},
            {"field": "tag", "op": "has", "value": "HNI"},
        ]},
    ]}

"all" is AND, "any" is OR; groups nest up to MAX_DEPTH deep. Fields:

- aum        gte | lte | between   rupees, what the client holds through the firm today (build_book)
- category   holds | not_holds     Equity, Debt, Hybrid, Other, or a sub-category such as "Flexi Cap Fund"
- sip        is                    active (has a live SIP) | none (no live SIP) | paused | ceased
- city       is | is_not | in      case does not matter
- age        gte | lte | between   whole years from the date of birth; no birth date never matches
- tag        has | not_has         the office's own tags (client_tags)

Everything is read for the caller's firm only; the rules never carry a firm or client id.
"""

from __future__ import annotations

import csv
import io
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..model_parts.client_tags import ClientTag
from ..models import Client, Family, Sip
from .portfolio import build_book
from .rows import f

MAX_DEPTH = 3
MAX_RULES = 40

FIELDS: dict[str, dict[str, Any]] = {
    "aum": {"label": "AUM through the firm", "ops": ["gte", "lte", "between"], "type": "money"},
    "category": {"label": "Holds category", "ops": ["holds", "not_holds"], "type": "text",
                 "choices": ["Equity", "Debt", "Hybrid", "Other"]},
    "sip": {"label": "SIP status", "ops": ["is"], "type": "choice", "choices": ["active", "none", "paused", "ceased"]},
    "city": {"label": "City", "ops": ["is", "is_not", "in"], "type": "text"},
    "age": {"label": "Age", "ops": ["gte", "lte", "between"], "type": "number"},
    "tag": {"label": "Tag", "ops": ["has", "not_has"], "type": "text"},
}
OP_LABELS = {"gte": "at least", "lte": "at most", "between": "between", "holds": "holds", "not_holds": "does not hold",
             "is": "is", "is_not": "is not", "in": "is one of", "has": "has", "not_has": "does not have"}


class SegmentError(ValueError):
    """A rule that cannot be read, in plain words."""


# ---------------------------------------------------------------- reading the rules


def _number(value: Any, label: str) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise SegmentError(f"{label} needs a number") from None
    if math.isnan(n) or math.isinf(n):
        raise SegmentError(f"{label} needs a number")
    return n


def _text(value: Any, label: str) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise SegmentError(f"{label} needs a value")
    text = " ".join(str(value).split())
    if not text:
        raise SegmentError(f"{label} needs a value")
    if len(text) > 80:
        raise SegmentError(f"{label} is too long")
    return text


def clean_rule(rule: Any) -> dict:
    if not isinstance(rule, dict):
        raise SegmentError("Each rule needs a field, a test and a value")
    name = rule.get("field")
    spec = FIELDS.get(name) if isinstance(name, str) else None
    if spec is None:
        raise SegmentError(f"Unknown field: {name!r}")
    label = spec["label"]
    op = rule.get("op")
    if op not in spec["ops"]:
        raise SegmentError(f"{label} cannot use the test {op!r}")
    value = rule.get("value")
    if op == "between":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise SegmentError(f"{label} between needs two numbers")
        lo, hi = (_number(v, label) for v in value)
        if lo > hi:
            lo, hi = hi, lo
        value = [lo, hi]
    elif spec["type"] in ("money", "number"):
        value = _number(value, label)
    elif op == "in":
        items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
        value = [t for t in (" ".join(str(v).split()) for v in items) if t][:50]
        if not value:
            raise SegmentError(f"{label} needs at least one value")
        if any(len(v) > 80 for v in value):
            raise SegmentError(f"{label} has a value that is too long")
    else:
        value = _text(value, label)
        if spec["type"] == "choice" and value not in spec["choices"]:
            raise SegmentError(f"{label} must be one of {', '.join(spec['choices'])}")
    return {"field": name, "op": op, "value": value}


def clean_group(group: Any, depth: int = 1, _count: list[int] | None = None) -> dict:
    """The rules, checked and tidied; raises SegmentError with what is wrong."""
    count = _count if _count is not None else [0]
    if not isinstance(group, dict):
        raise SegmentError("The rules must be a group with a match and a list of rules")
    match = group.get("match", "all")
    if match not in ("all", "any"):
        raise SegmentError("A group matches all (AND) or any (OR) of its rules")
    rules = group.get("rules")
    if not isinstance(rules, list):
        raise SegmentError("A group needs a list of rules")
    out = []
    for item in rules:
        count[0] += 1
        if count[0] > MAX_RULES:
            raise SegmentError(f"A segment can have at most {MAX_RULES} rules")
        if isinstance(item, dict) and "rules" in item:
            if depth >= MAX_DEPTH:
                raise SegmentError(f"Groups can go at most {MAX_DEPTH} deep")
            out.append(clean_group(item, depth + 1, count))
        else:
            out.append(clean_rule(item))
    return {"match": match, "rules": out}


# ---------------------------------------------------------------- what each client is


@dataclass
class Facts:
    client: Client
    aum: Decimal = Decimal(0)
    cost: Decimal = Decimal(0)
    categories: set[str] = field(default_factory=set)  # lower-case category and sub-category names
    sip_statuses: set[str] = field(default_factory=set)  # statuses of the client's SIPs (kind SIP)
    sip_monthly: Decimal = Decimal(0)
    tags: list[str] = field(default_factory=list)

    @property
    def age(self) -> int | None:
        dob = self.client.dob
        if dob is None:
            return None
        today = date.today()
        return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


MONTHLY = {"Daily": Decimal(21), "Weekly": Decimal(52) / 12, "Fortnightly": Decimal(26) / 12, "Monthly": Decimal(1),
           "Quarterly": Decimal(1) / 3, "Half-yearly": Decimal(1) / 6, "Yearly": Decimal(1) / 12, "Annual": Decimal(1) / 12}


def tags_by_client(db: Session, firm_id: int, client_ids: list[int] | None = None) -> dict[int, list[str]]:
    q = select(ClientTag.client_id, ClientTag.tag).where(ClientTag.firm_id == firm_id)
    if client_ids is not None:
        if not client_ids:
            return {}
        q = q.where(ClientTag.client_id.in_(client_ids))
    out: dict[int, list[str]] = defaultdict(list)
    for cid, tag in db.execute(q.order_by(ClientTag.tag)):
        out[cid].append(tag)
    return out


def facts(db: Session, firm_id: int, arn_id: int | None = None) -> dict[int, Facts]:
    """One Facts per client of the firm (of one ARN when given)."""
    q = select(Client).where(Client.firm_id == firm_id)
    if arn_id is not None:
        q = q.where(Client.arn_id == arn_id)
    out = {c.id: Facts(c) for c in db.scalars(q.order_by(Client.name))}
    if not out:
        return out
    book = build_book(db, Scope(firm_id, None, arn_id))
    for h in book.open:
        fx = out.get(h.client_id)
        if fx is None:
            continue
        fx.aum += h.value
        fx.cost += h.cost
        scheme = book.schemes.get(h.scheme_id)
        if scheme is not None:
            for name in (scheme.category, scheme.sub_category):
                if name:
                    fx.categories.add(name.strip().lower())
    sips = db.execute(select(Sip.client_id, Sip.status, Sip.amount, Sip.frequency)
                      .where(Sip.firm_id == firm_id, Sip.kind == "SIP"))
    for cid, status, amount, frequency in sips:
        fx = out.get(cid)
        if fx is None:
            continue
        fx.sip_statuses.add(status)
        if status == "active":
            fx.sip_monthly += (amount or Decimal(0)) * MONTHLY.get(frequency or "Monthly", Decimal(1))
    for cid, tags in tags_by_client(db, firm_id).items():
        if cid in out:
            out[cid].tags = tags
    return out


# ---------------------------------------------------------------- evaluating


def _between(n: float | None, op: str, value: Any) -> bool:
    if n is None:
        return False
    if op == "gte":
        return n >= value
    if op == "lte":
        return n <= value
    lo, hi = value
    return lo <= n <= hi


def matches_rule(rule: dict, fx: Facts) -> bool:
    name, op, value = rule["field"], rule["op"], rule["value"]
    if name == "aum":
        return _between(float(fx.aum), op, value)
    if name == "age":
        return _between(fx.age, op, value)
    if name == "category":
        held = value.strip().lower() in fx.categories
        return held if op == "holds" else not held
    if name == "sip":
        if value == "active":
            return "active" in fx.sip_statuses
        if value == "none":
            return "active" not in fx.sip_statuses
        return value in fx.sip_statuses
    if name == "city":
        city = (fx.client.city or "").strip().lower()
        if op == "in":
            return city in {v.lower() for v in value}
        same = city == value.lower()
        return same if op == "is" else not same
    if name == "tag":
        has = value.lower() in {t.lower() for t in fx.tags}
        return has if op == "has" else not has
    return False


def matches_group(group: dict, fx: Facts) -> bool:
    results = (matches_group(r, fx) if "rules" in r else matches_rule(r, fx) for r in group["rules"])
    if not group["rules"]:
        return True  # an empty group picks everyone
    return all(results) if group["match"] == "all" else any(results)


def row(fx: Facts) -> dict:
    c = fx.client
    family: Family | None = c.family
    return {
        "id": c.id, "name": c.name, "pan": c.pan, "email": c.email, "mobile": c.mobile, "city": c.city,
        "age": fx.age, "family_id": c.family_id, "family": family.name if family else None,
        "is_family_head": c.is_family_head, "kyc_status": c.kyc_status, "risk_profile": c.risk_profile,
        "aum": f(fx.aum), "cost": f(fx.cost), "sip_monthly": f(fx.sip_monthly),
        "sip_status": "active" if "active" in fx.sip_statuses else ("paused" if "paused" in fx.sip_statuses else "none"),
        "tags": fx.tags,
    }


def run(db: Session, firm_id: int, group: dict, arn_id: int | None = None) -> list[dict]:
    """The firm's clients the (already cleaned) rules pick, largest AUM first."""
    picked = [row(fx) for fx in facts(db, firm_id, arn_id).values() if matches_group(group, fx)]
    picked.sort(key=lambda r: (-(r["aum"] or 0), r["name"]))
    return picked


def _num(value: float, money: bool) -> str:
    """12 → "12"; 1000000 → "₹10,00,000" (Indian grouping) for money."""
    whole = float(value).is_integer()
    text = f"{abs(value):.0f}" if whole else f"{abs(value):.2f}"
    if money:
        head, _, tail = text.partition(".")
        if len(head) > 3:
            rest, last = head[:-3], head[-3:]
            groups = []
            while len(rest) > 2:
                groups.insert(0, rest[-2:])
                rest = rest[:-2]
            head = ",".join([rest, *groups] if rest else groups) + "," + last
        text = "₹" + head + (f".{tail}" if tail else "")
    return ("-" if value < 0 else "") + text


def describe(group: dict) -> str:
    """The rules in words: "AUM through the firm at least ₹5,00,000 and (City is one of Surat, Pune or Tag has HNI)"."""
    parts = []
    for r in group["rules"]:
        if "rules" in r:
            parts.append(f"({describe(r)})")
            continue
        value = r["value"]
        money = FIELDS[r["field"]]["type"] == "money"
        if r["op"] == "between":
            shown = " and ".join(_num(v, money) for v in value)
        elif isinstance(value, list):
            shown = ", ".join(value)
        elif isinstance(value, float):
            shown = _num(value, money)
        else:
            shown = str(value)
        parts.append(f"{FIELDS[r['field']]['label']} {OP_LABELS[r['op']]} {shown}")
    return f" {'and' if group['match'] == 'all' else 'or'} ".join(parts) or "Every client"


# ---------------------------------------------------------------- CSV

CSV_COLUMNS = [("name", "Name"), ("pan", "PAN"), ("email", "Email"), ("mobile", "Mobile"), ("city", "City"),
               ("age", "Age"), ("family", "Family"), ("kyc_status", "KYC"), ("risk_profile", "Risk profile"),
               ("aum", "AUM"), ("cost", "Invested"), ("sip_monthly", "Monthly SIP"), ("sip_status", "SIP status"),
               ("tags", "Tags")]


def _safe(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, list):
        value = "; ".join(value)
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value  # a spreadsheet would run it as a formula
    return value


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in CSV_COLUMNS])
    for r in rows:
        w.writerow([_safe(r.get(key)) for key, _ in CSV_COLUMNS])
    return buf.getvalue()
