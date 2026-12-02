"""Which scheme a registrar row means.

`SchemeMatcher(db, firm_id).resolve(rta, amc_code, product_code, isin, amfi_code, name)`
returns a `Match` or an `Unmatched`, trying in turn:

1. the ISIN (either of a scheme's two: growth / payout, or IDCW reinvestment),
2. the AMFI code,
3. an unknown ISIN or AMFI code an office mapped by hand,
4. the registrar's own code (rta, amc_code, product_code, plan, option), learned from
   earlier rows or confirmed by an office,
5. a name an office confirmed by hand,
6. the name itself, ranked against every AMFI scheme.

Plan and option columns are reduced to canonical tokens (REGULAR / DIRECT, GROWTH / IDCW /
IDCW-PAYOUT / IDCW-REINVEST / IDCW-BONUS, "" when not recognised) before they become part of
a key, so 'Reg' and 'Regular Plan' are the same code and long registrar text always fits.

A row with a product code that resolves by ISIN or AMFI code teaches us that code, so the
next file resolves without an ISIN. Learnings are kept in memory and written in one sorted
batch by `flush_learned()`, which the importer calls once, just before it commits. Name
ranking ignores punctuation and the words for plan and option, never picks Regular for
Direct or Growth for IDCW, puts schemes with no recent NAV and AMFI names that do not state
their plan or option below ones that do, and auto-matches only a clear winner: two equally
good candidates come back Unmatched with both listed. With a `firm_id`, every Unmatched row
lands in that firm's queue (GET /scheme-mapping).
"""

from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..model_parts.scheme_codes import RtaSchemeCode, SchemeIsin, UnmatchedSchemeCode
from ..models import Amc, Scheme

AUTO_SCORE = 0.9  # a name must score this well to be used without a person
MARGIN = 0.08  # ... and beat the next candidate by this much
SHOW_SCORE = 0.3  # candidates below this are not worth listing
CANDIDATES = 5
INDEX_TTL = 900  # seconds a loaded name index is reused
STALE_DAYS = 30  # a scheme whose NAV is older than this (behind the newest NAV we hold) is not live
STALE_PENALTY = 0.15  # taken off a stale scheme's score when a live one is also a candidate
DEFAULTED_PENALTY = 0.1  # ... off an AMFI name that does not state the plan (or option) the row asks for
CODE_KEY = ("rta", "amc_code", "product_code", "plan", "option", "name_key")

# ----------------------------------------------------------------------------- names

PHRASES = [
    (r"income distribution cum capital withdrawal", " idcw "),
    (r"re[\s-]*investment|re[\s-]*invest\b", " reinvest "),
    (r"pay[\s-]*out", " payout "),
    (r"half[\s-]*yearly", " halfyearly "),
    (r"&", " and "),
    (r"(\w)'s\b", r"\1s"),
]
SPLIT = {  # glued words registrars use
    "largecap": "large cap", "midcap": "mid cap", "smallcap": "small cap", "multicap": "multi cap",
    "flexicap": "flexi cap", "largemidcap": "large mid cap", "bluechip": "blue chip", "taxsaver": "tax saver",
}
SYNONYMS = {
    "pru": "prudential", "eq": "equity", "opp": "opportunities", "opps": "opportunities", "opportunity": "opportunities",
    "adv": "advantage", "funds": "fund", "fof": "fof", "st": "short term", "mgmt": "management", "govt": "government",
    "sec": "securities", "inst": "institutional", "ret": "retail",
}
NOISE = {"fund", "scheme", "plan", "option", "options", "the", "mf", "mutual", "a", "an", "under"}
PLAN_WORDS = {"regular": "regular", "reg": "regular", "rg": "regular", "direct": "direct", "dir": "direct"}
OPTION_WORDS = {
    "growth": "growth", "gr": "growth", "g": "growth", "cumulative": "growth",
    "idcw": "idcw", "dividend": "idcw", "div": "idcw", "dividends": "idcw", "bonus": "idcw",
}
PAYOUT_WORDS = {"payout": "payout", "reinvest": "reinvest", "reinv": "reinvest", "bonus": "bonus"}
# kept in the name (they tell IDCW variants apart) but may sit among the plan and option words
FREQUENCY = {"daily", "weekly", "fortnightly", "monthly", "quarterly", "halfyearly", "annual", "yearly"}
SEPARATORS = re.compile(r"\s[-–]\s|[()\[\]/,;|]|\s[-–]|[-–]\s")


@dataclass(frozen=True)
class NormName:
    core: tuple[str, ...]
    plan: str | None = None  # regular | direct
    option: str | None = None  # growth | idcw
    payout: str | None = None  # payout | reinvest | bonus

    @property
    def key(self) -> str:
        """Stable text for a confirmed name mapping."""
        tail = "|".join(x or "" for x in (self.plan, self.option, self.payout))
        return f"{' '.join(self.core)}|{tail}"[:200]


def _tokens(text: str) -> list[str]:
    out = []
    for word in re.sub(r"[^a-z0-9]+", " ", text).split():
        word = SPLIT.get(word, word)
        for part in word.split():
            out.extend(SYNONYMS.get(part, part).split())
    return out


def normalise_name(name: str | None) -> NormName:
    """'HDFC Flexi Cap Fund - Regular Plan - Growth Option' and 'HDFC FLEXICAP FUND-REG-GR'
    both become core ('cap', 'flexi', 'hdfc'), plan regular, option growth."""
    text = (name or "").lower()
    for pattern, repl in PHRASES:
        text = re.sub(pattern, repl, text)
    segments = [s for s in SEPARATORS.split(text) if s and s.strip()]
    plan = option = payout = None
    plan_firm = False  # the plan came from "<word> plan" ("Direct Plan - Regular IDCW" is Direct)
    core: list[str] = []

    def take(word: str, nxt: str | None = None) -> bool:
        nonlocal plan, option, payout, plan_firm
        hit = False
        if word in PLAN_WORDS:
            firm = nxt == "plan"
            if plan is None or (firm and not plan_firm):
                plan = PLAN_WORDS[word]
            plan_firm = plan_firm or firm
            hit = True
        if word in OPTION_WORDS:
            option, hit = OPTION_WORDS[word], True
        if word in PAYOUT_WORDS:
            payout, hit = PAYOUT_WORDS[word], True
            option = option or "idcw"
        return hit

    for i, segment in enumerate(segments):
        words = _tokens(segment)
        if i and words and words[0] in ("erstwhile", "formerly", "earlier", "previously"):
            continue  # "(erstwhile Bluechip Fund)" is an old name, not part of this one
        nxt = [*words[1:], None]
        if i == 0:
            # The scheme's own name: only the trailing run of plan / option words describes the
            # plan and option ("Axis Growth Opportunities Fund" keeps "growth"), and a plan word
            # followed by "plan" anywhere ("... Regular Plan Daily IDCW").
            end = len(words)
            while end > 1 and (words[end - 1] in NOISE or words[end - 1] in FREQUENCY or words[end - 1] in PLAN_WORDS
                               or words[end - 1] in OPTION_WORDS or words[end - 1] in PAYOUT_WORDS):
                end -= 1
            for j, w in enumerate(words):
                if j >= end:
                    if w in FREQUENCY:
                        core.append(w)
                    else:
                        take(w, nxt[j])
                elif w in PLAN_WORDS and nxt[j] == "plan":
                    take(w, nxt[j])
                elif w not in NOISE:
                    core.append(w)
        else:
            core.extend(w for j, w in enumerate(words) if w not in NOISE and not take(w, nxt[j]))
    return NormName(tuple(sorted(set(core))), plan, option, payout)


# ----------------------------------------------------------------------------- results

@dataclass
class Candidate:
    scheme_id: int
    name: str
    score: float
    amfi_code: int | None = None
    isin: str | None = None
    plan: str | None = None
    option: str | None = None
    amc: str | None = None

    def as_dict(self) -> dict:
        return {
            "scheme_id": self.scheme_id, "name": self.name, "score": round(self.score, 3), "amfi_code": self.amfi_code,
            "isin": self.isin, "plan": self.plan, "option": self.option, "amc": self.amc,
        }


@dataclass
class Match:
    scheme_id: int
    via: str  # isin | amfi_code | code | name_manual | name
    confidence: float = 1.0
    name: str | None = None
    source: str | None = None  # for "code": learned | manual

    matched = True


@dataclass
class Unmatched:
    reason: str  # ambiguous | weak | no_candidate | nothing_to_match
    candidates: list[Candidate] = field(default_factory=list)

    matched = False

    @property
    def message(self) -> str:
        return {
            "ambiguous": "more than one scheme fits the name equally well",
            "weak": "no scheme name is close enough to use without a person",
            "no_candidate": "no scheme with a similar name",
            "nothing_to_match": "no ISIN, AMFI code, scheme code or name on the row",
        }[self.reason]


# ----------------------------------------------------------------------------- name index

@dataclass
class _Entry:
    id: int
    name: str
    plan: str
    option: str
    amc_id: int
    amfi_code: int
    isin: str | None
    norm: NormName
    nav_date: date | None = None


class NameIndex:
    """Every scheme's normalised name, with an inverted index from word to schemes."""

    def __init__(self, entries: list[_Entry]):
        self.entries = {e.id: e for e in entries}
        self.postings: dict[str, set[int]] = defaultdict(set)
        for e in entries:
            for word in e.norm.core:
                self.postings[word].add(e.id)
        n = max(len(entries), 1)
        self.idf = {w: math.log(1 + n / len(ids)) for w, ids in self.postings.items()}
        self.unknown_idf = math.log(1 + n)
        # "live" is measured from the newest NAV we hold, not today, so an old copy of the data still ranks sensibly
        newest = max((e.nav_date for e in entries if e.nav_date), default=None)
        self.live_from = newest - timedelta(days=STALE_DAYS) if newest else None

    def is_live(self, e: _Entry) -> bool:
        return self.live_from is None or (e.nav_date is not None and e.nav_date >= self.live_from)

    def weight(self, word: str) -> float:
        return self.idf.get(word, self.unknown_idf)

    def score(self, a: NormName, b: NormName) -> float:
        sa, sb = set(a.core), set(b.core)
        union = sum(self.weight(w) for w in sa | sb)
        return sum(self.weight(w) for w in sa & sb) / union if union else 0.0

    def rank(self, norm: NormName, amc_ids: set[int] | None = None, limit: int = CANDIDATES) -> list[tuple[float, _Entry]]:
        words = sorted(set(norm.core), key=lambda w: len(self.postings.get(w, ())) or 10**9)
        pool: set[int] = set()
        for word in words[:3]:  # the rarest words find the scheme; the rest only score it
            pool |= self.postings.get(word, set())
        if amc_ids:
            narrowed = {i for i in pool if self.entries[i].amc_id in amc_ids}
            pool = narrowed or pool
        scored = []
        for i in pool:
            e = self.entries[i]
            if norm.plan and norm.plan != e.plan.lower():
                continue
            if norm.option and norm.option != e.option.lower():
                continue
            if norm.payout and e.norm.payout and norm.payout != e.norm.payout:
                continue
            s = self.score(norm, e.norm)
            if s >= SHOW_SCORE:
                scored.append((s, e))
        scored = self._adjust(norm, scored)
        scored.sort(key=lambda x: (-x[0], x[1].name))
        return scored[:limit]

    def _adjust(self, norm: NormName, scored: list[tuple[float, _Entry]]) -> list[tuple[float, _Entry]]:
        """Tie-breaks before the auto-match test: a scheme with no recent NAV (closed, merged or
        renamed) ranks below a live one, and an AMFI name that does not state its plan or option
        (so it only got the defaults) ranks below one that states what the row asks for."""
        if len(scored) < 2:
            return scored
        any_live = any(self.is_live(e) for s, e in scored if s >= 0.5)
        top = max(s for s, _ in scored) - MARGIN  # a stated plan or option only counts among the best names
        plan_stated = bool(norm.plan) and any(e.norm.plan for s, e in scored if s >= top)
        option_stated = bool(norm.option) and any(e.norm.option for s, e in scored if s >= top)
        out = []
        for s, e in scored:
            if any_live and not self.is_live(e):
                s -= STALE_PENALTY
            if plan_stated and not e.norm.plan:
                s -= DEFAULTED_PENALTY
            if option_stated and not e.norm.option:
                s -= DEFAULTED_PENALTY
            out.append((max(s, 0.0), e))
        return out


_index: tuple[tuple, float, NameIndex] | None = None


def name_index(db: Session) -> NameIndex:
    """Built once and reused while the scheme table is unchanged (count, last id) and fresh."""
    global _index
    stamp = tuple(db.execute(select(func.count(Scheme.id), func.max(Scheme.id))).one())
    if _index and _index[0] == stamp and time.monotonic() - _index[1] < INDEX_TTL:
        return _index[2]
    rows = db.execute(select(Scheme.id, Scheme.name, Scheme.plan, Scheme.option, Scheme.amc_id, Scheme.amfi_code, Scheme.isin,
                             Scheme.nav_date))
    index = NameIndex([_Entry(*r[:7], norm=normalise_name(r[1]), nav_date=r[7]) for r in rows])
    _index = (stamp, time.monotonic(), index)
    return index


def clear_cache() -> None:
    global _index
    _index = None


# ----------------------------------------------------------------------------- matcher

def norm_rta(rta: str | None) -> str:
    text = (rta or "").strip().upper()
    return ("KFINTECH" if text.startswith(("KFIN", "KARVY")) else text)[:10]


def _part(text: object, size: int) -> str:
    """One part of a key, upper case and cut to its column's width."""
    return str(text or "").strip().upper()[:size]


def _digits(text: object) -> str:
    text = str(text or "").strip()
    return text[:12] if text.isdigit() else ""


@lru_cache(maxsize=512)
def canon_plan_option(plan: str | None, option: str | None) -> tuple[str, str]:
    """A registrar's plan and option text as short canonical tokens: ('Reg', 'Daily Dividend
    Reinvestment') -> ('REGULAR', 'IDCW-REINVEST'). Anything not recognised becomes ''. The
    tokens are stable across files that spell them differently and always fit varchar(20)."""
    norm = normalise_name(f"x - {plan or ''} - {option or ''}")
    option_k = ""
    if norm.option == "growth":
        option_k = "GROWTH"
    elif norm.option == "idcw":
        option_k = f"IDCW-{norm.payout.upper()}" if norm.payout else "IDCW"
    return (norm.plan or "").upper(), option_k


def row_name_key(product_code: str | None, name: str | None, isin: str | None = None, amfi_code: object = None) -> str:
    """What a row without a product code is known by: its normalised name (name only; the plan
    and option columns are separate key parts), else its unknown ISIN or AMFI code."""
    if _part(product_code, 30):
        return ""
    norm = normalise_name(name)
    if norm.core:
        return norm.key
    if _part(isin, 12):
        return f"isin:{_part(isin, 12)}"
    if _digits(amfi_code):
        return f"amfi:{_digits(amfi_code)}"
    return ""


def code_key(rta: str, amc_code: str | None, product_code: str | None, plan: str | None, option: str | None,
             name: str | None = None, isin: str | None = None, amfi_code: object = None) -> str:
    """The queue's key: by registrar code when the row has one, else by normalised name, else by
    the ISIN or AMFI code that did not resolve."""
    plan_k, option_k = canon_plan_option(plan, option)
    product = _part(product_code, 30)
    name_key = row_name_key(product, name, isin, amfi_code)
    return "|".join((norm_rta(rta), _part(amc_code, 20), product, plan_k, option_k, name_key))[:300]


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class _Code:
    scheme_id: int
    confidence: float
    source: str


class MappingConflict(Exception):
    """A mapping was refused because one already stands that this caller may not replace."""


class SchemeMatcher:
    """One per import (or request). Caches what it has looked up; learns codes and queues
    unmatched rows as it goes. It flushes but never commits: the caller owns the transaction.
    Call `flush_learned()` once at the end of a file, just before committing."""

    def __init__(self, db: Session, firm_id: int | None = None, *, learn: bool = True, record: bool = True):
        self.db = db
        self.firm_id = firm_id
        self.learn_codes = learn
        self.record_unmatched = record and firm_id is not None
        self._isin: dict[str, int | None] = {}
        self._amfi: dict[str, int | None] = {}
        self._amc_ids: dict[tuple[str, str], set[int]] = {}
        self._names: dict[int, str] = {}
        self._codes: dict[tuple[str, ...], _Code | None] = {}
        self._aliases: dict[str, _Code | None] = {}
        # (rta, amc, product, plan, option) -> [scheme_id, rows seen]; written by flush_learned()
        self._learned: dict[tuple[str, str, str, str, str], list[int]] = {}

    # -- lookups

    def by_isin(self, isin: str | None) -> int | None:
        isin = _part(isin, 12)
        if not isin:
            return None
        if isin not in self._isin:
            found = self.db.scalar(select(SchemeIsin.scheme_id).where(SchemeIsin.isin == isin))
            if found is None:  # before the first refresh fills scheme_isins
                ids = list(self.db.scalars(select(Scheme.id).where(Scheme.isin == isin).limit(2)))
                found = ids[0] if len(ids) == 1 else None
            self._isin[isin] = found
        return self._isin[isin]

    def by_amfi_code(self, amfi_code: object) -> int | None:
        text = _digits(amfi_code)
        if not text:
            return None
        if text not in self._amfi:
            self._amfi[text] = self.db.scalar(select(Scheme.id).where(Scheme.amfi_code == int(text)))
        return self._amfi[text]

    def code_row(self, rta: str, amc_code: str, product_code: str, plan: str, option: str, name_key: str = "") -> RtaSchemeCode | None:
        return self.db.scalar(select(RtaSchemeCode).where(
            RtaSchemeCode.rta == rta, RtaSchemeCode.amc_code == amc_code, RtaSchemeCode.product_code == product_code,
            RtaSchemeCode.plan == plan, RtaSchemeCode.option == option, RtaSchemeCode.name_key == name_key,
        ).execution_options(populate_existing=True))

    def _code(self, *key: str) -> _Code | None:
        """code_row, cached for the matcher's life (cleared by flush_learned)."""
        if key not in self._codes:
            row = self.code_row(*key)
            self._codes[key] = _Code(row.scheme_id, float(row.confidence), row.source) if row else None
        return self._codes[key]

    def _alias(self, name_key: str) -> _Code | None:
        """A hand-made mapping of an ISIN or AMFI code that AMFI does not list (yet)."""
        if name_key not in self._aliases:
            row = self.db.execute(
                select(RtaSchemeCode.scheme_id, RtaSchemeCode.confidence, RtaSchemeCode.source)
                .where(RtaSchemeCode.product_code == "", RtaSchemeCode.name_key == name_key)
                .order_by((RtaSchemeCode.source == "manual").desc(), RtaSchemeCode.last_seen.desc()).limit(1)
            ).first()
            self._aliases[name_key] = _Code(row[0], float(row[1]), row[2]) if row else None
        return self._aliases[name_key]

    def amc_ids_for(self, rta: str, amc_code: str) -> set[int]:
        """AMCs whose schemes this registrar AMC code has already been mapped to."""
        if not amc_code:
            return set()
        key = (rta, amc_code)
        if key not in self._amc_ids:
            self._amc_ids[key] = set(self.db.scalars(
                select(Scheme.amc_id).join(RtaSchemeCode, RtaSchemeCode.scheme_id == Scheme.id)
                .where(RtaSchemeCode.rta == rta, RtaSchemeCode.amc_code == amc_code).distinct()
            ))
        return self._amc_ids[key]

    def name_of(self, scheme_id: int) -> str | None:
        if scheme_id not in self._names:
            self._names[scheme_id] = self.db.scalar(select(Scheme.name).where(Scheme.id == scheme_id))
        return self._names[scheme_id]

    def rank(self, name: str | None, *, rta: str = "", amc_code: str = "", plan: str | None = None, option: str | None = None,
             limit: int = CANDIDATES) -> list[Candidate]:
        norm = self._norm(name, plan, option)
        if not norm.core:
            return []
        index = name_index(self.db)
        ranked = index.rank(norm, self.amc_ids_for(norm_rta(rta), _part(amc_code, 20)), limit)
        amcs = dict(self.db.execute(select(Amc.id, Amc.name).where(Amc.id.in_({e.amc_id for _, e in ranked}))).all()) if ranked else {}
        return [Candidate(e.id, e.name, s, e.amfi_code, e.isin, e.plan, e.option, amcs.get(e.amc_id)) for s, e in ranked]

    @staticmethod
    def _norm(name: str | None, plan: str | None, option: str | None) -> NormName:
        """The name's own plan and option words, or the row's plan and option columns."""
        norm = normalise_name(name)
        extra = normalise_name(f"x - {plan or ''} - {option or ''}")
        return NormName(norm.core, norm.plan or extra.plan, norm.option or extra.option, norm.payout or extra.payout)

    # -- the one call

    def resolve(self, rta: str, amc_code: str | None = None, product_code: str | None = None, isin: str | None = None,
                amfi_code: object = None, name: str | None = None, *, plan: str | None = None,
                option: str | None = None) -> Match | Unmatched:
        rta = norm_rta(rta)
        amc, product = _part(amc_code, 20), _part(product_code, 30)
        plan_k, option_k = canon_plan_option(plan, option)
        isin_k, amfi_k = _part(isin, 12), _digits(amfi_code)

        for via, scheme_id in (("isin", lambda: self.by_isin(isin_k)), ("amfi_code", lambda: self.by_amfi_code(amfi_k))):
            found = scheme_id()
            if found is not None:
                if product and self.learn_codes:
                    self.learn(rta, amc, product, plan_k, option_k, found)
                return Match(found, via, 1.0, self.name_of(found))

        for via, key in (("isin_manual", f"isin:{isin_k}" if isin_k else ""), ("amfi_manual", f"amfi:{amfi_k}" if amfi_k else "")):
            alias = self._alias(key) if key else None
            if alias is not None:
                return Match(alias.scheme_id, via, alias.confidence, self.name_of(alias.scheme_id), alias.source)

        if product:
            row = self._code(rta, amc, product, plan_k, option_k, "")
            pending = self._learned.get((rta, amc, product, plan_k, option_k))
            if row is not None and row.source == "manual":
                return Match(row.scheme_id, "code", row.confidence, self.name_of(row.scheme_id), row.source)
            if pending is not None:  # learned earlier in this file, not written yet
                confidence = 1.0 if row is None or row.scheme_id == pending[0] else 0.5
                return Match(pending[0], "code", confidence, self.name_of(pending[0]), "learned")
            if row is not None:
                return Match(row.scheme_id, "code", row.confidence, self.name_of(row.scheme_id), row.source)

        norm = normalise_name(name)
        if norm.core:
            row = self._code(rta, amc, "", plan_k, option_k, norm.key)
            if row is not None:
                return Match(row.scheme_id, "name_manual", row.confidence, self.name_of(row.scheme_id), row.source)
        else:
            if not (product or isin_k or amfi_k):
                return Unmatched("nothing_to_match")
            result = Unmatched("no_candidate")
            self.record(rta, amc, product, plan_k, option_k, name, isin_k, amfi_k, result)
            return result

        candidates = self.rank(name, rta=rta, amc_code=amc, plan=plan, option=option, limit=CANDIDATES)
        if not candidates:
            result = Unmatched("no_candidate")
        elif candidates[0].score >= AUTO_SCORE and (len(candidates) == 1 or candidates[0].score - candidates[1].score >= MARGIN):
            best = candidates[0]
            return Match(best.scheme_id, "name", round(best.score, 3), best.name)
        elif len(candidates) > 1 and candidates[0].score - candidates[1].score < MARGIN:
            result = Unmatched("ambiguous", candidates)
        else:
            result = Unmatched("weak", candidates)
        self.record(rta, amc, product, plan_k, option_k, name, isin_k, amfi_k, result)
        return result

    # -- writing

    def learn(self, rta: str, amc_code: str, product_code: str, plan: str, option: str, scheme_id: int) -> None:
        """Remember, in memory, that this registrar code is this scheme. Written by flush_learned()."""
        key = (norm_rta(rta), _part(amc_code, 20), _part(product_code, 30), *canon_plan_option(plan, option))
        seen = self._learned.get(key)
        if seen is not None and seen[0] == scheme_id:
            seen[1] += 1
        else:
            self._learned[key] = [scheme_id, 1]  # first sight, or the file's later ISIN says otherwise

    def flush_learned(self) -> int:
        """Write this file's learned codes in one batch, sorted by key so two imports lock shared
        rows in the same order, and close the queue items they answer. A manual mapping is never
        changed; a learned one that disagrees follows the latest ISIN at lower confidence.
        Returns how many codes were written."""
        if not self._learned:
            return 0
        now = _now()
        values = [
            {"rta": k[0], "amc_code": k[1], "product_code": k[2], "plan": k[3], "option": k[4], "name_key": "",
             "scheme_id": sid, "source": "learned", "confidence": Decimal(1), "seen_count": n, "first_seen": now, "last_seen": now}
            for k, (sid, n) in sorted(self._learned.items())
        ]
        t = RtaSchemeCode.__table__.c
        closed: list[tuple[str, int]] = []
        for i in range(0, len(values), 1000):
            stmt = insert(RtaSchemeCode).values(values[i : i + 1000])
            x = stmt.excluded
            same = t.scheme_id == x.scheme_id
            stmt = stmt.on_conflict_do_update(
                index_elements=list(CODE_KEY),
                set_={
                    "scheme_id": x.scheme_id,
                    "confidence": case((same, t.confidence), else_=Decimal("0.5")),
                    "seen_count": case((same, t.seen_count + x.seen_count), else_=x.seen_count),
                    "last_seen": x.last_seen,
                },
                where=or_(t.source != "manual", same),
            ).returning(t.rta, t.amc_code, t.product_code, t.plan, t.option, t.scheme_id)
            closed += [(code_key(*r[:5]), r[5]) for r in self.db.execute(stmt)]
        by_scheme: dict[int, list[str]] = defaultdict(list)
        for key, sid in sorted(closed):
            by_scheme[sid].append(key)
        for sid, keys in sorted(by_scheme.items()):
            self._close(keys, sid, None)
        written = len(values)
        self._learned.clear()
        self._codes.clear()
        self.db.flush()
        return written

    def record(self, rta: str, amc_code: str, product_code: str, plan: str, option: str, name: str | None,
               isin: str | None, amfi_code: object, result: Unmatched) -> None:
        if not self.record_unmatched:
            return
        now = _now()
        plan_k, option_k = canon_plan_option(plan, option)
        values = {
            "firm_id": self.firm_id, "key": code_key(rta, amc_code, product_code, plan_k, option_k, name, isin, amfi_code),
            "rta": norm_rta(rta), "amc_code": _part(amc_code, 20), "product_code": _part(product_code, 30),
            "plan": plan_k, "option": option_k,
            "name": (name or "").strip()[:300] or None, "isin": _part(isin, 12) or None,
            "amfi_code": _digits(amfi_code) or None, "reason": result.reason,
            "candidates": [{"scheme_id": c.scheme_id, "score": round(c.score, 3)} for c in result.candidates],
            "seen_count": 1, "first_seen": now, "last_seen": now,
        }
        stmt = insert(UnmatchedSchemeCode).values(values)
        x = stmt.excluded
        self.db.execute(stmt.on_conflict_do_update(
            index_elements=["firm_id", "key"],
            set_={
                "seen_count": UnmatchedSchemeCode.seen_count + 1, "last_seen": x.last_seen, "reason": x.reason,
                "candidates": x.candidates, "name": func.coalesce(x.name, UnmatchedSchemeCode.name),
                "isin": func.coalesce(x.isin, UnmatchedSchemeCode.isin), "amfi_code": func.coalesce(x.amfi_code, UnmatchedSchemeCode.amfi_code),
                # it came back unmatched, so whatever closed it did not cover it
                "resolved_scheme_id": None, "resolved_at": None, "resolved_by": None,
            },
        ))

    def _close(self, keys: str | list[str], scheme_id: int, user_id: int | None) -> None:
        """Close every firm's open queue items for these keys: the mapping is shared."""
        keys = [keys] if isinstance(keys, str) else keys
        if not keys:
            return
        self.db.execute(
            update(UnmatchedSchemeCode)
            .where(UnmatchedSchemeCode.key.in_(keys), UnmatchedSchemeCode.resolved_at.is_(None))
            .values(resolved_scheme_id=scheme_id, resolved_at=_now(), resolved_by=user_id)
        )


def confirm(db: Session, item: UnmatchedSchemeCode, scheme_id: int, user_id: int | None, firm_id: int) -> RtaSchemeCode:
    """An office says what an unmatched code, name, ISIN or AMFI code is. The mapping is shared by
    every firm and marked manual; files resolve with it from now on. It never replaces another
    firm's manual mapping or a code the registrar's own ISINs proved (MappingConflict).
    Flushes, does not commit."""
    if item.resolved_at is not None:
        raise MappingConflict("This row is already mapped.")
    rta, amc, product = norm_rta(item.rta), _part(item.amc_code, 20), _part(item.product_code, 30)
    plan, option = canon_plan_option(item.plan, item.option)
    name_key = row_name_key(product, item.name, item.isin, item.amfi_code)
    if not product and not name_key:
        raise MappingConflict("This row has no code, name, ISIN or AMFI code to map by.")
    matcher = SchemeMatcher(db, firm_id, record=False)
    existing = matcher.code_row(rta, amc, product, plan, option, name_key)
    if existing is not None and existing.scheme_id != scheme_id:
        if existing.source == "manual" and existing.firm_id != firm_id:
            raise MappingConflict(f"Another agent has already mapped this to {matcher.name_of(existing.scheme_id)}.")
        if existing.source == "learned" and existing.confidence >= 1:
            raise MappingConflict(f"The registrar's own ISINs map this code to {matcher.name_of(existing.scheme_id)}.")
    if existing is None or existing.scheme_id != scheme_id:
        now = _now()
        values = {
            "rta": rta, "amc_code": amc, "product_code": product, "plan": plan, "option": option, "name_key": name_key,
            "scheme_id": scheme_id, "source": "manual", "confidence": Decimal(1), "seen_count": item.seen_count or 1,
            "first_seen": item.first_seen or now, "last_seen": now, "firm_id": firm_id, "user_id": user_id,
        }
        t = RtaSchemeCode.__table__.c
        stmt = insert(RtaSchemeCode).values(values)
        x = stmt.excluded
        done = db.execute(stmt.on_conflict_do_update(
            index_elements=list(CODE_KEY),
            set_={k: x[k] for k in ("scheme_id", "source", "confidence", "last_seen", "firm_id", "user_id")},
            # the same guard as above, for a mapping saved by someone else since we looked
            where=or_(t.scheme_id == x.scheme_id, and_(t.source == "manual", t.firm_id == firm_id),
                      and_(t.source == "learned", t.confidence < 1)),
        ).returning(t.id)).first()
        if done is None:
            raise MappingConflict("Someone else mapped this a moment ago. Reload to see it.")
    matcher._close(item.key, scheme_id, user_id)
    db.flush()
    db.refresh(item)
    row = matcher.code_row(rta, amc, product, plan, option, name_key)
    assert row is not None
    return row


def resolve(db: Session, rta: str, amc_code: str | None = None, product_code: str | None = None, isin: str | None = None,
            amfi_code: object = None, name: str | None = None, *, firm_id: int | None = None, plan: str | None = None,
            option: str | None = None) -> Match | Unmatched:
    """One-off resolve; for a whole file make one SchemeMatcher, reuse it, and call flush_learned() at the end."""
    matcher = SchemeMatcher(db, firm_id)
    result = matcher.resolve(rta, amc_code, product_code, isin, amfi_code, name, plan=plan, option=option)
    matcher.flush_learned()
    return result


__all__ = [
    "Candidate",
    "MappingConflict",
    "Match",
    "NameIndex",
    "NormName",
    "SchemeMatcher",
    "Unmatched",
    "canon_plan_option",
    "clear_cache",
    "code_key",
    "confirm",
    "name_index",
    "norm_rta",
    "normalise_name",
    "resolve",
    "row_name_key",
]
