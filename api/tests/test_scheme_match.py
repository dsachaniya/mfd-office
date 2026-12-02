"""Scheme master (P06): both ISINs, learned and manual registrar codes, name matching,
the unmatched queue and its API, the NAVAll refresh and the history backfill.

Every test runs inside one database transaction that is rolled back at the end, so the
dev database is left as it was. Network calls are replaced by httpx.MockTransport.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.db import Base, engine, get_db
from app.main import app
from app.model_parts.scheme_codes import (
    NavBackfill,
    RtaSchemeCode,
    SchemeIsin,
    UnmatchedSchemeCode,
)
from app.models import Firm, NavHistory, Scheme, User
from app.services import amfi, scheme_match
from app.services.scheme_match import (
    MappingConflict,
    Match,
    SchemeMatcher,
    Unmatched,
    canon_plan_option,
    confirm,
    normalise_name,
)

MY_TABLES = [SchemeIsin.__table__, RtaSchemeCode.__table__, UnmatchedSchemeCode.__table__, NavBackfill.__table__]

HEADER = "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date\n\n"


def nav_all(section: str = "Equity Scheme - Flexi Cap Fund", reg_name: str = "Zeta Quokka Flexi Cap Fund - Regular Plan - Growth") -> str:
    return HEADER + f"""Open Ended Schemes({section})

Zeta Quokka Mutual Fund

991001;INF0Q6K01AA1;-;{reg_name};101.5000;27-Nov-2026
991002;INF0Q6K01AB9;-;Zeta Quokka Flexi Cap Fund - Direct Plan - Growth;110.2500;27-Nov-2026
991003;INF0Q6K01AC7;INF0Q6K01AD5;Zeta Quokka Flexi Cap Fund - Regular Plan - IDCW;21.1000;27-Nov-2026
991004;INF0Q6K01AE3;INF0Q6K01AF0;Zeta Quokka Flexi Cap Fund - Direct Plan - IDCW;23.4000;27-Nov-2026
991005;INF0Q6K01AG8;-;Zeta Quokka Liquid Fund - Regular Plan - Growth;N.A.;27-Nov-2026
991006;INF0Q6K01AJ2;-;Zeta Quokka Dividend Yield Fund - Regular Plan - Growth;55.0000;27-Nov-2026
991007;INF0Q6K01AK0;INF0Q6K01AL8;Zeta Quokka Dividend Yield Fund - Regular Plan - IDCW;15.0000;27-Nov-2026
991008;INF0Q6K01AM6;-;Zeta Quokka Dividend Yield Fund;12.0000;24-Apr-2020
"""


@pytest.fixture(scope="module", autouse=True)
def tables():
    Base.metadata.create_all(engine, tables=MY_TABLES)


@pytest.fixture
def db():
    """A session whose commits are savepoints inside one transaction that is rolled back."""
    conn = engine.connect()
    outer = conn.begin()
    session = Session(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)
    scheme_match.clear_cache()
    try:
        yield session
    finally:
        session.close()
        outer.rollback()
        conn.close()
        scheme_match.clear_cache()


@pytest.fixture
def schemes(db) -> dict[int, int]:
    """AMFI code -> scheme id for the test schemes, loaded through the real refresh."""
    amfi.refresh_navs(db, nav_all())
    return dict(db.execute(select(Scheme.amfi_code, Scheme.id).where(Scheme.amfi_code.between(991001, 991009))).all())


@pytest.fixture
def firm_id(db) -> int:
    return db.scalar(select(User.firm_id).where(User.email == "partner@demo.test"))


# ------------------------------------------------------------------------------ parsing

def test_navall_keeps_both_isin_columns():
    rows = {r["amfi_code"]: r for r in amfi.parse_nav_all(nav_all())}
    assert rows[991003]["isin_main"] == "INF0Q6K01AC7" and rows[991003]["isin_reinvest"] == "INF0Q6K01AD5"
    assert rows[991001]["isin_main"] == "INF0Q6K01AA1" and rows[991001]["isin_reinvest"] is None
    assert rows[991003]["option"] == "IDCW" and rows[991002]["plan"] == "Direct"
    assert 991005 not in rows  # a row without a NAV is not loaded
    # "dividend" in the scheme's own name is not its option
    assert (rows[991006]["plan"], rows[991006]["option"]) == ("Regular", "Growth")
    assert rows[991007]["option"] == "IDCW"
    # a bare plan word after "Direct Plan" describes the IDCW, not the plan
    axis = amfi.parse_nav_all(nav_all(reg_name="Axis Gilt Fund - Direct Plan - Regular IDCW Option"))
    assert {r["amfi_code"]: (r["plan"], r["option"]) for r in axis}[991001] == ("Direct", "IDCW")


def test_names_normalise_plan_option_and_punctuation():
    a = normalise_name("HDFC Flexi Cap Fund - Regular Plan - Growth Option")
    b = normalise_name("HDFC FLEXICAP FUND-REG-GR")
    assert a == b and a.plan == "regular" and a.option == "growth"
    # a word that is part of the scheme's own name stays in it
    assert "growth" in normalise_name("Axis Growth Opportunities Fund - Direct Plan - IDCW Reinvestment").core
    c = normalise_name("Kotak Liquid Fund Regular Plan Daily IDCW Re-investment")
    assert (c.plan, c.option, c.payout) == ("regular", "idcw", "reinvest") and "daily" in c.core
    assert normalise_name("ICICI Pru Bluechip Fund (G)").core == normalise_name("ICICI Prudential Blue Chip Fund").core


def test_plan_and_option_columns_become_short_canonical_tokens():
    assert canon_plan_option("Regular", "Dividend Reinvestment") == ("REGULAR", "IDCW-REINVEST")
    assert canon_plan_option("Reg", "Daily Dividend Reinvestment") == ("REGULAR", "IDCW-REINVEST")
    assert canon_plan_option("Regular Plan", "Growth Option") == canon_plan_option("REG", "G") == ("REGULAR", "GROWTH")
    assert canon_plan_option("DIRECT", "IDCW-PAYOUT") == ("DIRECT", "IDCW-PAYOUT")  # canonical in, same out
    assert canon_plan_option(None, "Something the registrar made up") == ("", "")


# ------------------------------------------------------------------------------ ISINs and codes

def test_both_isins_of_a_scheme_resolve_to_it(db, schemes):
    idcw = schemes[991003]
    stored = dict(db.execute(select(SchemeIsin.isin, SchemeIsin.kind).where(SchemeIsin.scheme_id == idcw)).all())
    assert stored == {"INF0Q6K01AC7": "main", "INF0Q6K01AD5": "reinvest"}
    m = SchemeMatcher(db)
    for isin in ("INF0Q6K01AC7", "inf0q6k01ad5 "):
        r = m.resolve("CAMS", None, None, isin, None, None)
        assert isinstance(r, Match) and r.scheme_id == idcw and r.via == "isin"


def test_learned_code_resolves_without_an_isin_next_time(db, schemes):
    reg = schemes[991001]
    m = SchemeMatcher(db)
    first = m.resolve("CAMS", "ZQ", "ZQ01RG", "INF0Q6K01AA1", None, "Zeta Quokka Flexi Cap - Reg - Gr")
    assert isinstance(first, Match) and first.via == "isin"
    # later rows of the same file use the learning before it is written, and add to its count
    same_file = m.resolve("CAMS", "ZQ", "ZQ01RG", None, None, None)
    assert isinstance(same_file, Match) and same_file.scheme_id == reg and same_file.via == "code"
    m.resolve("CAMS", "ZQ", "ZQ01RG", "INF0Q6K01AA1", None, None)
    assert db.scalar(select(RtaSchemeCode).where(RtaSchemeCode.product_code == "ZQ01RG")) is None  # nothing written per row
    assert m.flush_learned() == 1
    db.commit()
    code = db.scalar(select(RtaSchemeCode).where(RtaSchemeCode.product_code == "ZQ01RG"))
    assert code and code.source == "learned" and code.scheme_id == reg and code.first_seen is not None
    assert code.seen_count == 2

    # the next file: no ISIN, a name that would not match on its own
    nxt = SchemeMatcher(db).resolve("CAMS", "ZQ", "ZQ01RG", None, None, "ZQFC REG GR")
    assert isinstance(nxt, Match) and nxt.scheme_id == reg and nxt.via == "code" and nxt.source == "learned"
    # a different registrar's same code is not the same thing
    assert not SchemeMatcher(db).resolve("KFINTECH", "ZQ", "ZQ01RG", None, None, None).matched


def test_long_plan_and_option_text_is_stored_as_tokens(db, schemes, firm_id):
    option = "Dividend Reinvestment"  # 21 characters: longer than the column
    assert len(option) > 20
    m = SchemeMatcher(db, firm_id)
    r = m.resolve("KFINTECH", "117", "117DRRG", "INF0Q6K01AD5", None, "Some fund", plan="Regular", option=option)
    assert isinstance(r, Match) and r.scheme_id == schemes[991003]
    m.flush_learned()
    db.commit()
    code = db.scalar(select(RtaSchemeCode).where(RtaSchemeCode.product_code == "117DRRG"))
    assert (code.plan, code.option) == ("REGULAR", "IDCW-REINVEST")
    # the next file spells it differently and still finds the code
    nxt = SchemeMatcher(db).resolve("KFIN", "117", "117drrg", None, None, None, plan="Reg Plan", option="Daily Dividend Re-investment")
    assert isinstance(nxt, Match) and nxt.via == "code" and nxt.scheme_id == schemes[991003]
    # an unmatched row with long text and over-long codes is queued, cut to fit
    miss = SchemeMatcher(db, firm_id).resolve("KFINTECH", "A" * 30, "P" * 40, None, None, "ZQ FC",
                                              plan="Regular Plan of the scheme", option="Daily Dividend Reinvestment Option")
    assert not miss.matched
    item = db.scalar(select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.product_code == "P" * 30))
    assert item and (item.amc_code, item.plan, item.option) == ("A" * 20, "REGULAR", "IDCW-REINVEST")


def test_two_equally_good_names_come_back_unmatched_with_both(db, schemes, firm_id):
    r = SchemeMatcher(db, firm_id).resolve("CAMS", None, None, None, None, "ZETA QUOKKA FLEXI CAP FUND - GROWTH")
    assert isinstance(r, Unmatched) and r.reason == "ambiguous"
    listed = {c.scheme_id for c in r.candidates}
    assert {schemes[991001], schemes[991002]} <= listed  # Regular and Direct, both growth
    assert schemes[991003] not in listed  # never IDCW for a growth row
    item = db.scalar(select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.firm_id == firm_id,
                                                       UnmatchedSchemeCode.name == "ZETA QUOKKA FLEXI CAP FUND - GROWTH"))
    assert item and item.reason == "ambiguous" and item.resolved_at is None

    # a clear name auto-matches, and never across plans
    clear = SchemeMatcher(db).resolve("CAMS", None, None, None, None, "Zeta Quokka FlexiCap Fund Direct Growth")
    assert isinstance(clear, Match) and clear.scheme_id == schemes[991002] and clear.via == "name"


def test_names_prefer_live_schemes_that_state_their_plan(db, schemes):
    # a Dividend Yield fund's Growth plan matches by name (it used to be stored as IDCW)
    r = SchemeMatcher(db).resolve("CAMS", None, None, None, None, "ZETA QUOKKA DIVIDEND YIELD FUND - REGULAR PLAN - GROWTH OPTION")
    assert isinstance(r, Match) and r.scheme_id == schemes[991006] and r.via == "name"
    # the plan-less entry with a 2020 NAV is still listed, below the live one
    ranked = SchemeMatcher(db).rank("Zeta Quokka Dividend Yield Fund - Regular Plan - Growth")
    assert [c.scheme_id for c in ranked[:2]] == [schemes[991006], schemes[991008]]
    assert ranked[0].score - ranked[1].score >= scheme_match.MARGIN


def test_confirmed_manual_mapping_is_used(db, schemes, firm_id):
    reg = schemes[991001]
    # by code: a row with a product code and an ambiguous name
    m = SchemeMatcher(db, firm_id)
    assert not m.resolve("CAMS", "ZQ", "ZQ77", None, None, "Zeta Quokka Flexi Cap Fund").matched
    item = db.scalar(select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.firm_id == firm_id, UnmatchedSchemeCode.product_code == "ZQ77"))
    code = confirm(db, item, reg, None, firm_id)
    db.commit()
    assert code.source == "manual" and code.firm_id == firm_id and item.resolved_scheme_id == reg
    r = SchemeMatcher(db, firm_id).resolve("CAMS", "ZQ", "ZQ77", None, None, "anything")
    assert isinstance(r, Match) and r.scheme_id == reg and r.via == "code" and r.source == "manual"
    # a later row whose ISIN says otherwise uses the ISIN, but does not overwrite the manual mapping
    other = SchemeMatcher(db, firm_id).resolve("CAMS", "ZQ", "ZQ77", "INF0Q6K01AB9", None, None)
    assert other.scheme_id == schemes[991002]
    db.refresh(code)
    assert code.scheme_id == reg and code.source == "manual"

    # by name, for a row with no code at all
    name = "Zeta Quokka Flexi Cap Fund - Growth"
    assert not SchemeMatcher(db, firm_id).resolve("KFINTECH", None, None, None, None, name).matched
    item = db.scalar(select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.firm_id == firm_id, UnmatchedSchemeCode.rta == "KFINTECH",
                                                       UnmatchedSchemeCode.name == name))
    confirm(db, item, reg, None, firm_id)
    db.commit()
    r = SchemeMatcher(db, firm_id).resolve("KFINTECH", None, None, None, None, "ZETA QUOKKA FLEXI CAP FUND-GROWTH")
    assert isinstance(r, Match) and r.scheme_id == reg and r.via == "name_manual"


def test_confirmed_name_with_plan_and_option_columns_is_used(db, schemes, firm_id):
    """KFintech rows carry plan and option columns; the name alone does not say them."""
    direct = schemes[991002]
    row = ("KFINTECH", None, None, None, None, "ZQ FLEXI CAP")  # too weak a name to match on its own
    first = SchemeMatcher(db, firm_id).resolve(*row, plan="Direct", option="Growth")
    assert not first.matched
    item = db.scalar(select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.firm_id == firm_id, UnmatchedSchemeCode.name == row[5]))
    confirm(db, item, direct, None, firm_id)
    db.commit()
    again = SchemeMatcher(db, firm_id).resolve(*row, plan="Direct Plan", option="Growth Option")
    assert isinstance(again, Match) and again.scheme_id == direct and again.via == "name_manual"
    db.refresh(item)
    assert item.resolved_at is not None  # not reopened by the next file


def test_confirmed_unknown_isin_is_used(db, schemes, firm_id):
    """An ISIN AMFI does not list yet (an NFO), on a row with no code and no name."""
    reg = schemes[991001]
    m = SchemeMatcher(db, firm_id)
    assert m.resolve("CAMS", "ZQ", None, "INF0Q6K01ZZ1", None, None).reason == "no_candidate"
    assert m.resolve("CAMS", "ZQ", None, "INF0Q6K01ZZ2", None, None).reason == "no_candidate"
    items = list(db.scalars(select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.firm_id == firm_id,
                                                              UnmatchedSchemeCode.isin.like("INF0Q6K01ZZ%"))))
    assert len(items) == 2  # two unknown ISINs are two items, not one
    first = next(i for i in items if i.isin == "INF0Q6K01ZZ1")
    code = confirm(db, first, reg, None, firm_id)
    db.commit()
    assert code.name_key == "isin:INF0Q6K01ZZ1" and code.source == "manual"
    r = SchemeMatcher(db, firm_id).resolve("KFINTECH", None, None, "inf0q6k01zz1", None, None)
    assert isinstance(r, Match) and r.scheme_id == reg and r.via == "isin_manual"
    assert not SchemeMatcher(db).resolve("CAMS", "ZQ", None, "INF0Q6K01ZZ2", None, None).matched


def test_confirm_never_replaces_another_firms_or_a_proven_mapping(db, schemes, firm_id):
    reg, direct = schemes[991001], schemes[991002]
    other = Firm(name="Another firm", slug="p06-other-firm-2")
    db.add(other)
    db.flush()
    SchemeMatcher(db, other.id).resolve("CAMS", "ZQ", "ZQ88", None, None, "Zeta Quokka Flexi Cap Fund")
    SchemeMatcher(db, firm_id).resolve("CAMS", "ZQ", "ZQ88", None, None, "Zeta Quokka Flexi Cap Fund")
    theirs = db.scalar(select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.firm_id == other.id, UnmatchedSchemeCode.product_code == "ZQ88"))
    mine = db.scalar(select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.firm_id == firm_id, UnmatchedSchemeCode.product_code == "ZQ88"))
    confirm(db, theirs, reg, None, other.id)
    db.refresh(mine)
    assert mine.resolved_at is not None  # their mapping answers my item too
    with pytest.raises(MappingConflict):
        confirm(db, mine, direct, None, firm_id)  # already mapped
    mine.resolved_at = None  # as if the item had been reopened
    with pytest.raises(MappingConflict):
        confirm(db, mine, direct, None, firm_id)  # another firm's manual mapping
    code = db.scalar(select(RtaSchemeCode).where(RtaSchemeCode.product_code == "ZQ88"))
    assert code.scheme_id == reg and code.firm_id == other.id

    # a code the registrar's own ISINs proved
    m = SchemeMatcher(db, firm_id)
    m.resolve("CAMS", "ZQ", "ZQ89", "INF0Q6K01AA1", None, None)
    m.flush_learned()
    item = UnmatchedSchemeCode(firm_id=firm_id, key="CAMS|ZQ|ZQ89|||", rta="CAMS", amc_code="ZQ", product_code="ZQ89",
                               plan="", option="", reason="weak")
    db.add(item)
    db.flush()
    with pytest.raises(MappingConflict):
        confirm(db, item, direct, None, firm_id)


# ------------------------------------------------------------------------------ refresh

def test_refresh_updates_a_changed_category_name_and_isin(db, schemes):
    reg = db.get(Scheme, schemes[991001])
    assert reg.category == "Equity"
    text = nav_all("Debt Scheme - Money Market Fund", "Zeta Quokka Money Market Fund - Regular Plan - Growth")
    text = text.replace("991001;INF0Q6K01AA1;-", "991001;INF0Q6K01AH6;-")
    result = amfi.refresh_navs(db, text)
    assert result["schemes"] == 7 and result["isins"] >= 10
    db.refresh(reg)
    assert reg.category == "Debt" and reg.sub_category == "Money Market Fund"
    assert reg.name == "Zeta Quokka Money Market Fund - Regular Plan - Growth" and reg.isin == "INF0Q6K01AH6"
    assert SchemeMatcher(db).by_isin("INF0Q6K01AH6") == reg.id
    # an older file never moves a NAV back
    older = text.replace("101.5000;27-Nov-2026", "99.0000;20-Nov-2026")
    amfi.refresh_navs(db, older)
    db.refresh(reg)
    assert reg.nav == Decimal("101.5000") and reg.nav_date == date(2026, 11, 27)


# ------------------------------------------------------------------------------ backfill

def weekday_series(start: date, end: date, nav: str = "40.10") -> list[dict]:
    """mfapi's answer: every weekday, newest first."""
    out, d = [], end
    while d >= start:
        if d.weekday() < 5:
            out.append({"date": d.strftime("%d-%m-%Y"), "nav": nav})
        d -= timedelta(days=1)
    return out


def store_series(db, scheme_id: int, start: date, end: date) -> None:
    rows = [{"scheme_id": scheme_id, "date": date(*map(int, reversed(r["date"].split("-")))), "nav": Decimal(50)}
            for r in weekday_series(start, end)]
    db.execute(NavHistory.__table__.insert(), rows)


@pytest.fixture
def mfapi(monkeypatch):
    """A fake mfapi and clock: records the calls and the sleeps; `data[code]` is what it answers."""
    now = [1000.0]
    state = {"calls": [], "sleeps": [], "data": {}}
    monkeypatch.setattr(amfi, "_clock", lambda: now[0])
    monkeypatch.setattr(amfi, "_sleep", lambda s: (state["sleeps"].append(s), now.__setitem__(0, now[0] + s)))

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"].append(request.url.path)
        now[0] += 0.5  # each download takes half a second
        answer = state["data"].get(int(request.url.path.rsplit("/", 1)[1]))
        return httpx.Response(500) if answer is None else httpx.Response(200, json={"data": answer})

    state["client"] = httpx.Client(transport=httpx.MockTransport(handler))
    return state


def test_backfill_skips_what_it_has_and_keeps_to_the_throttle(db, schemes, mfapi):
    have, fresh, broken = schemes[991001], schemes[991002], schemes[991003]
    store_series(db, have, date(2017, 6, 1), date(2026, 11, 27))  # already complete
    db.commit()
    mfapi["data"][991002] = weekday_series(date(2016, 6, 1), date(2026, 11, 27))

    result = amfi.backfill_history(db, [have, fresh, broken], client=mfapi["client"], throttle=2.0)
    assert mfapi["calls"] == ["/mf/991002", "/mf/991003"]  # the scheme that has its history is skipped
    assert result["skipped"] == 1 and result["fetched"] == 1 and len(result["failed"]) == 1
    assert result["reasons"] == {"new": 2}
    assert mfapi["sleeps"] == [pytest.approx(1.5)]  # two seconds between downloads, half of it spent downloading
    assert amfi.nav_on_grandfather_date(db, fresh) == Decimal("40.10")
    kept = list(db.scalars(select(NavHistory.date).where(NavHistory.scheme_id == fresh).order_by(NavHistory.date)))
    assert kept[0] == date(2018, 1, 22) and kept[-1] == date(2026, 11, 27)  # nothing older than needed
    assert result["rows"] == len(kept)

    # again: the backfilled scheme is skipped, only the failed one is tried again
    mfapi["calls"].clear()
    again = amfi.backfill_history(db, [have, fresh, broken], client=mfapi["client"], throttle=2.0)
    assert mfapi["calls"] == ["/mf/991003"] and again["skipped"] == 2


def test_backfill_retries_empty_answers_and_repairs_gaps(db, schemes, mfapi):
    fresh, empty = schemes[991002], schemes[991004]
    mfapi["data"][991002] = weekday_series(date(2016, 6, 1), date(2026, 11, 27))
    mfapi["data"][991004] = []  # mfapi answers 200 with no NAVs
    first = amfi.backfill_history(db, [fresh, empty], client=mfapi["client"], throttle=0)
    assert first["fetched"] == 1 and first["failed"][0]["scheme_id"] == empty
    assert db.get(NavBackfill, empty).error == "mfapi returned no NAVs"
    mfapi["calls"].clear()
    amfi.backfill_history(db, [fresh, empty], client=mfapi["client"], throttle=0)
    assert mfapi["calls"] == ["/mf/991004"]  # tried again, not marked done

    def run() -> dict:
        mfapi["calls"].clear()
        return amfi.backfill_history(db, [fresh], client=mfapi["client"], throttle=0)

    def age(days: int) -> None:
        db.execute(update(NavBackfill).where(NavBackfill.scheme_id == fresh)
                   .values(fetched_at=datetime.now(UTC) - timedelta(days=days)))
        db.commit()

    # a month the daily refresh missed: fetched again once the last download is a week old
    gone = delete(NavHistory).where(NavHistory.scheme_id == fresh, NavHistory.date.between(date(2024, 3, 1), date(2024, 3, 31)))
    db.execute(gone)
    db.commit()
    assert run()["skipped"] == 1  # downloaded moments ago: mfapi may have the same gap
    age(8)
    assert run()["reasons"] == {"gaps": 1} and mfapi["calls"] == ["/mf/991002"]
    assert db.scalar(select(NavHistory.nav).where(NavHistory.scheme_id == fresh, NavHistory.date == date(2024, 3, 15)))

    # history that stops short of the scheme's latest NAV
    db.execute(delete(NavHistory).where(NavHistory.scheme_id == fresh, NavHistory.date > date(2026, 11, 20)))
    age(2)
    assert run()["reasons"] == {"end": 1}

    # complete history is still downloaded again after mfapi_refetch_days, to fill single missed days
    age(5)
    assert run()["skipped"] == 1
    age(amfi.amfi_settings.mfapi_refetch_days + 1)
    assert run()["reasons"] == {"stale": 1}


# ------------------------------------------------------------------------------ API

@pytest.fixture
def api(db, partner):
    def override():
        yield db

    app.dependency_overrides[get_db] = override
    try:
        yield partner
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_queue_api_lists_candidates_and_confirms(api, db, schemes, firm_id):
    SchemeMatcher(db, firm_id).resolve("CAMS", "ZQ", "ZQ55", None, None, "Zeta Quokka Flexi Cap Fund Growth")
    other = Firm(name="Another firm", slug="p06-other-firm")
    db.add(other)
    db.flush()
    SchemeMatcher(db, other.id).resolve("CAMS", "ZQ", "ZQ56", None, None, "Zeta Quokka Flexi Cap Fund Growth")
    db.commit()

    r = api.get("/api/scheme-mapping")
    assert r.status_code == 200, r.text
    data = r.json()
    mine = [i for i in data["items"] if i["product_code"] == "ZQ55"]
    assert len(mine) == 1 and not any(i["product_code"] == "ZQ56" for i in data["items"])  # firm's own queue only
    item = mine[0]
    assert item["reason"] == "ambiguous"
    assert {schemes[991001], schemes[991002]} <= {c["scheme_id"] for c in item["candidates"]}

    theirs = db.scalar(select(UnmatchedSchemeCode.id).where(UnmatchedSchemeCode.firm_id == other.id))
    assert api.post("/api/scheme-mapping", json={"item_id": theirs, "scheme_id": schemes[991001]}).status_code == 404

    done = api.post("/api/scheme-mapping", json={"item_id": item["id"], "scheme_id": schemes[991001]})
    assert done.status_code == 200, done.text
    assert done.json()["item"]["resolved_scheme"]["id"] == schemes[991001]
    assert not any(i["id"] == item["id"] for i in api.get("/api/scheme-mapping").json()["items"])
    again = api.post("/api/scheme-mapping", json={"item_id": item["id"], "scheme_id": schemes[991002]})
    assert again.status_code == 409  # an item already mapped is not mapped again

    check = api.post("/api/scheme-mapping/check", json={"rta": "CAMS", "amc_code": "ZQ", "product_code": "ZQ55"}).json()
    assert check["matched"] and check["via"] == "code" and check["source"] == "manual" and check["scheme"]["id"] == schemes[991001]

    codes = api.get("/api/scheme-mapping/codes", params={"q": "ZQ55"}).json()
    assert len(codes) == 1 and codes[0]["mine"] and codes[0]["source"] == "manual"
    assert api.delete(f"/api/scheme-mapping/codes/{codes[0]['id']}").status_code == 204
    assert api.get("/api/scheme-mapping/codes", params={"q": "ZQ55"}).json() == []


def test_queue_api_is_office_only(investor):
    assert investor.get("/api/scheme-mapping").status_code == 403
