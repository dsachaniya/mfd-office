"""Research: returns maths, risk ratios, rolling and SIP returns, category ranks, scheme pages,
queued NAV history (no download on a page view), TER / AUM files, fact-sheet entry, holdings
files, overlap and news."""

import io
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select, update

from app.db import SessionLocal
from app.jobs import queue
from app.model_parts.factsheet import CategoryStats, FactLoad, NavHistoryRequest, SchemeFacts
from app.model_parts.jobs import Job
from app.model_parts.scheme_codes import NavBackfill
from app.models import NavHistory, Scheme
from app.services import amfi
from app.services import factsheet as fs
from app.services import returns as ret


# The offline seed (CI) has placeholder AMFI codes and short NAV histories; these checks need the online seed.
NEEDS_REAL_DATA = "needs the real AMFI scheme list and NAV history (run app.seed without --offline)"

def daily(start: date, days: int, first: float, step: float) -> list[tuple[date, float]]:
    return [(start + timedelta(days=i), first + i * step) for i in range(days + 1)]


# ---------------------------------------------------------------- trailing returns (unchanged maths)

def test_trailing_returns_on_a_hand_made_series():
    # 100 on 1 Jan 2020, doubling every year: 200, 400, ... 3200 on 1 Jan 2025
    series = [(date(2020 + y, 1, 1), 100.0 * 2**y) for y in range(6)]
    series += [(date(2024, 7, 1), 2400.0), (date(2024, 10, 1), 2800.0), (date(2024, 12, 1), 3000.0)]
    series.sort()
    r = ret.trailing_returns(series)
    assert r["1m"] == pytest.approx((3200 / 3000 - 1) * 100, abs=0.01)
    assert r["3m"] == pytest.approx((3200 / 2800 - 1) * 100, abs=0.01)
    assert r["6m"] == pytest.approx((3200 / 2400 - 1) * 100, abs=0.01)
    assert r["1y"] == pytest.approx(100.0)
    assert r["3y"] == pytest.approx(100.0) and r["5y"] == pytest.approx(100.0)  # CAGR of doubling yearly
    assert r["since"] == pytest.approx(100.0, abs=0.1) and r["since_annualised"] and r["since_date"] == date(2020, 1, 1)


def test_start_nav_is_the_one_on_or_just_before():
    series = [(date(2024, 12, 28), 90.0), (date(2025, 1, 2), 95.0), (date(2025, 1, 31), 110.0)]
    assert ret.period_return(series, 1, False) == pytest.approx((110 / 90 - 1) * 100, abs=0.01)
    assert ret.nav_on_or_before(series, date(2024, 12, 27)) is None
    assert ret.months_back(date(2025, 3, 31), 1) == date(2025, 2, 28)


def test_too_short_history_gives_none():
    series = daily(date(2025, 1, 1), 100, 10.0, 0.01)
    r = ret.trailing_returns(series)
    assert r["1m"] is not None and r["3m"] is not None
    assert r["6m"] is None and r["1y"] is None and r["3y"] is None and r["5y"] is None
    assert ret.trailing_returns([])["1m"] is None and ret.trailing_returns([(date(2025, 1, 1), 10.0)])["since"] is None
    holed = [(date(2024, 1, 1), 10.0), (date(2025, 1, 1), 12.0)]
    assert ret.period_return(holed, 6, False) is None and ret.period_return(holed, 12, False) == pytest.approx(20.0)


def test_high_low_and_rebase():
    series = daily(date(2023, 1, 1), 800, 10.0, 0.01)
    hl = ret.high_low(series)
    assert hl["high"] == pytest.approx(18.0) and hl["low"] == pytest.approx(18.0 - 3.65) and hl["high_date"] == series[-1][0]
    a = [(date(2025, 1, 1), 50.0), (date(2025, 1, 2), 55.0), (date(2025, 1, 3), 60.0)]
    b = [(date(2025, 1, 2), 200.0), (date(2025, 1, 3), 100.0)]
    start, rows = ret.rebased({1: a, 2: b})
    assert start == date(2025, 1, 2) and rows[0] == {"date": date(2025, 1, 2), "1": 100.0, "2": 100.0}
    assert ret.rebased({1: a, 2: []}) == (None, [])


# ---------------------------------------------------------------- risk ratios against a hand-computed fixture

MONTH_ENDS = [date(2025, m, 1) for m in range(1, 13)] + [date(2026, 1, 1)]
SCHEME_R = [0.05, -0.03, 0.02, 0.04, -0.06, 0.01, 0.03, -0.02, 0.05, 0.00, -0.04, 0.06]
CATEGORY_R = [0.04, -0.02, 0.01, 0.03, -0.05, 0.02, 0.02, -0.01, 0.04, 0.01, -0.03, 0.05]


def month_end(d: date) -> date:
    nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


def risk_fixture() -> list[tuple[date, float]]:
    """Month-end NAVs from 100 on 31 Jan 2025 with the monthly returns above, and one mid-month
    dip to 99 on 15 Jul 2025 (it moves no month end, only the drawdown)."""
    navs, nav = [], 100.0
    for i, d in enumerate(MONTH_ENDS):
        if i:
            nav *= 1 + SCHEME_R[i - 1]
        navs.append((month_end(d), nav))
    navs.append((date(2025, 7, 15), 99.0))
    return sorted(navs)


def test_risk_ratios_match_the_hand_computed_fixture():
    """Worked by hand (risk-free 6% a year, so 0.5% a month):
    Σr = 0.11, mean = 0.0091667 a month → 11.00% a year.
    Σr² = 0.0181; SS = 0.0181 − 12 × 0.0091667² = 0.0170917; var = SS / 11 = 0.0015538;
    sd = 0.039418 a month × √12 = 13.65% a year. Sharpe = (0.11 − 0.06) / 0.136548 = 0.37.
    Downside: r − 0.005 below zero are −0.035, −0.065, −0.025, −0.005, −0.045; squares add to
    0.00815; / 12 months = 0.00067917; √ = 0.0260608 × √12 = 0.0902773; Sortino = 0.05 / 0.0902773 = 0.55.
    Category mean is also 0.0091667; Σc² = 0.0115 → Scc = 0.0104917; Σrc = 0.0142 → Src = 0.0131917;
    beta = 0.0131917 / 0.0104917 = 1.26; alpha = (0.0041667 − 1.25734 × 0.0041667) × 12 = −1.29%.
    Max drawdown: the peak 108.04248 on 31 May 2025 to the dip of 99 on 15 Jul 2025 = −8.37%,
    back above the peak on 31 Oct 2025 (108.71673)."""
    series = risk_fixture()
    category = {f"{d.year:04d}-{d.month:02d}": c for d, c in zip(MONTH_ENDS[1:], CATEGORY_R, strict=True)}
    r = ret.risk_ratios(series, risk_free=6.0, category=category)
    assert r["months"] == 12 and r["from"] == "2025-02" and r["to"] == "2026-01"
    assert r["mean"] == 11.0
    assert r["sd"] == 13.65
    assert r["sharpe"] == 0.37
    assert r["sortino"] == 0.55
    assert r["beta"] == 1.26 and r["beta_months"] == 12
    assert r["alpha"] == -1.29
    assert r["max_drawdown"] == -8.37
    assert (r["peak_date"], r["trough_date"], r["recovered_date"]) == (date(2025, 5, 31), date(2025, 7, 15), date(2025, 10, 31))
    # the monthly returns it used are the fixture's
    assert [round(x, 10) for _, x in ret.monthly_returns(series)] == [round(x, 10) for x in SCHEME_R]
    # fewer than twelve months: nothing, never a guess
    short = ret.risk_ratios(series[:8], risk_free=6.0)
    assert short["sd"] is None and short["sharpe"] is None and short["beta"] is None
    # an unfinished last month is not a month
    assert ret.month_ends([(date(2026, 1, 31), 1.0), (date(2026, 2, 10), 2.0)]) == [(date(2026, 1, 31), 1.0)]


def test_rolling_returns_and_sip():
    # 1% a month for three years, month-end NAVs: every 1-year window gives 1.01^12 − 1
    series = []
    nav = 100.0
    for i in range(37):
        d = month_end(date(2022 + i // 12, i % 12 + 1, 1))
        series.append((d, nav))
        nav *= 1.01
    one = ret.rolling_returns(series, 1)
    assert one["count"] == 25 and one["min"] == one["max"] == pytest.approx((1.01**12 - 1) * 100, abs=0.01)
    assert one["positive_pct"] == 100.0 and one["points"][0][0] == series[12][0]
    three = ret.rolling_returns(series, 3)
    assert three["count"] == 1 and three["mean"] == pytest.approx(12.68, abs=0.01)  # a year, compounded
    assert ret.rolling_returns(series, 5)["count"] == 0 and ret.rolling_returns(series, 5)["mean"] is None

    # SIP: NAV 10 for a year, 11 at the end: 12 × ₹10,000 buys 12,000 units worth ₹1,32,000
    flat = [(month_end(date(2025, m, 1)), 10.0) for m in range(1, 13)] + [(date(2026, 1, 31), 11.0)]
    sip = ret.sip_return(flat, 12)
    assert sip["instalments"] == 12 and sip["invested"] == 120_000 and sip["value"] == 132_000
    assert sip["absolute"] == 10.0 and 15 < sip["xirr"] < 25  # 10% gained on money held ~6.5 months on average
    assert ret.sip_return(flat, 36)["xirr"] is None  # history too short


def test_category_ranks_and_quartiles():
    up = lambda rate: [(month_end(date(2023 + i // 12, i % 12 + 1, 1)), 100 * (1 + rate) ** i) for i in range(25)]  # noqa: E731
    data = fs.compute_group({1: up(0.02), 2: up(0.01), 3: up(0.0), 4: up(-0.01), 5: up(0.015)}, 6.5)
    assert {k: v["1y"]["rank"] for k, v in data["ranks"].items()} == {"1": 1, "5": 2, "2": 3, "3": 4, "4": 5}
    assert data["ranks"]["1"]["1y"]["quartile"] == 1 and data["ranks"]["4"]["1y"]["quartile"] == 4
    assert data["ranks"]["2"]["1y"]["quartile"] == 3  # rank 3 of 5 → ceil(12 / 5)
    assert data["returns"]["1y"] == pytest.approx(sum((1 + r) ** 12 - 1 for r in (0.02, 0.01, 0.0, -0.01, 0.015)) / 5 * 100, abs=0.02)
    assert data["monthly"] and data["returns_n"]["3y"] == 0
    assert fs.quartile(1, 3) is None  # too few peers


# ---------------------------------------------------------------- overlap

def test_overlap_of_two_fixture_portfolios():
    a = [{"name": "Infosys Ltd", "isin": "INE009A01021", "weight": 40}, {"name": "HDFC Bank Ltd", "isin": None, "weight": 30},
         {"name": "Tata Consultancy Services Ltd", "isin": None, "weight": 30}]
    b = [{"name": "Infosys Limited", "isin": None, "weight": 20}, {"name": "HDFC Bank Ltd.", "isin": None, "weight": 50},
         {"name": "Reliance Industries Ltd", "isin": None, "weight": 30}]
    out = fs.overlap({1: a, 2: b})
    # common: Infosys min(40, 20) + HDFC Bank min(30, 50) = 50%
    assert out["pairs"] == [{"a": 1, "b": 2, "overlap_pct": 50.0, "common": 2}]
    assert out["common_to_all"] == 2
    assert {r["name"] for r in out["shared"]} == {"Infosys Ltd", "HDFC Bank Ltd"}
    assert {s["id"]: s["unique_weight"] for s in out["schemes"]} == {1: 30.0, 2: 30.0}
    c = [{"name": "Larsen & Toubro Ltd", "isin": None, "weight": 60}, {"name": "Reliance Industries Limited", "isin": None, "weight": 40}]
    d = [{"name": "Larsen and Toubro Limited", "isin": None, "weight": 25}]
    three = fs.overlap({2: b, 3: c, 4: d})
    pairs = {(p["a"], p["b"]): p["overlap_pct"] for p in three["pairs"]}
    assert pairs == {(2, 3): 30.0, (2, 4): 0.0, (3, 4): 25.0}


# ---------------------------------------------------------------- scheme pages on seeded data

def test_explorer(partner, investor):
    page = partner.get("/api/research/schemes?page_size=5&open_only=false").json()
    assert page["total"] > 10_000 and len(page["rows"]) == 5
    found = partner.get("/api/research/schemes?q=flexi cap&plan=Direct&option=Growth&category=Equity").json()
    assert found["rows"] and all(r["plan"] == "Direct" and "flexi" in r["name"].lower() for r in found["rows"])
    cats = partner.get("/api/research/filters").json()["categories"]
    assert {c["name"] for c in cats} >= {"Equity", "Debt"} and cats[0]["sub_categories"]
    assert investor.get("/api/research/schemes?q=flexi cap").status_code == 200
    assert investor.get("/api/research/returns").status_code == 403
    assert investor.get("/api/research/news").status_code == 403
    assert investor.get("/api/research/overlap?ids=1,2").status_code == 403
    assert investor.post("/api/research/news", json={"title": "Nope"}).status_code == 403


def test_scheme_page_with_risk_rolling_sip_and_category(partner, investor):
    table = partner.get("/api/research/returns").json()
    assert len(table) >= 10
    flexi = [r for r in table if r["sub_category"] == "Flexi Cap Fund" and r["option"] == "Growth" and r["plan"] == "Regular"]
    if len(flexi) < 4 or max(r["points"] for r in flexi) <= 1000:
        pytest.skip(NEEDS_REAL_DATA)
    row = max(flexi, key=lambda r: r["points"])
    d = partner.get(f"/api/research/schemes/{row['id']}").json()
    assert d["name"] == row["name"] and d["history"]["points"] == len(d["series"]) > 1000 and d["history"]["note"] is None
    r = d["returns"]
    assert all(r[k] is not None and -95 < r[k] < 1000 for k in ("1m", "3m", "6m", "1y", "3y", "5y", "since"))
    assert r == {k: row[k] for k in r}
    risk = d["risk"]
    assert risk["months"] == 36 and 2 < risk["sd"] < 60 and risk["sharpe"] is not None and risk["max_drawdown"] < 0
    assert risk["beta"] is not None and 0.2 < risk["beta"] < 2
    assert [x["years"] for x in d["rolling"]] == [1, 3, 5] and d["rolling"][0]["count"] > 500
    assert d["rolling"][0]["min"] <= d["rolling"][0]["median"] <= d["rolling"][0]["max"]
    assert [x["months"] for x in d["sip"]] == [12, 36, 60] and d["sip"][1]["xirr"] is not None
    cat = d["category_stats"]
    assert cat["members"] == len(flexi) >= 4 and cat["ranked"]
    assert cat["ranks"]["1y"]["of"] == cat["members"] and cat["ranks"]["1y"]["quartile"] in (1, 2, 3, 4)
    assert row["quartile_1y"] == cat["ranks"]["1y"]["quartile"]
    assert cat["returns"]["1y"] == pytest.approx(sum(f["1y"] for f in flexi) / len(flexi), abs=0.02)
    assert investor.get(f"/api/research/schemes/{row['id']}").status_code == 200
    assert partner.get("/api/research/schemes/999999999").status_code == 404
    with SessionLocal() as db:  # worked out once and kept
        assert db.get(CategoryStats, "Flexi Cap Fund|Regular").members == len(flexi)


def test_compare(partner):
    table = sorted(partner.get("/api/research/returns").json(), key=lambda r: -r["points"])
    a, b = table[0]["id"], table[1]["id"]
    c = partner.get(f"/api/research/compare?ids={a},{b}").json()
    assert [s["id"] for s in c["schemes"]] == [a, b] and c["common_start"]
    assert c["chart"][0][str(a)] == 100 and c["chart"][0][str(b)] == 100 and len(c["chart"]) <= 401
    assert c["schemes"][0]["risk"]["sd"] is not None and c["schemes"][0]["category_stats"]["returns"]
    # the category stays the scheme's category name (the Compare page's "Category" row), never the figures
    assert all(isinstance(s["category"], str) for s in c["schemes"])
    assert partner.get(f"/api/research/compare?ids={a}").status_code == 400
    assert partner.get(f"/api/research/compare?ids={a},x").status_code == 400
    assert partner.get(f"/api/research/compare?ids={a},{a}").status_code == 400


# ---------------------------------------------------------------- NAV history: queued, never on a page view

@pytest.fixture
def untracked(partner, monkeypatch):
    """A scheme with no NAV history. Jobs this test queues wait an hour (so a running worker
    leaves them alone); everything the test makes is removed."""
    rows = partner.get("/api/research/schemes?q=liquid&page_size=50").json()["rows"]
    scheme = next(r for r in rows if not r["tracked"])
    real = queue.enqueue
    made: list[int] = []

    def later(db, kind, payload=None, **kw):
        kw["run_after"] = datetime.now(UTC) + timedelta(hours=1)
        job = real(db, kind, payload, **kw)
        made.append(job.id)
        return job

    monkeypatch.setattr(queue, "enqueue", later)
    scheme["jobs"] = made
    yield scheme
    with SessionLocal() as db:
        db.execute(delete(NavHistory).where(NavHistory.scheme_id == scheme["id"]))
        db.execute(delete(NavHistoryRequest).where(NavHistoryRequest.scheme_id == scheme["id"]))
        db.execute(delete(NavBackfill).where(NavBackfill.scheme_id == scheme["id"]))
        db.execute(delete(Job).where(Job.id.in_(made)))
        s = db.get(Scheme, scheme["id"])
        db.execute(delete(CategoryStats).where(CategoryStats.group_key == fs.group_key(s)))
        db.commit()


def test_scheme_page_keeps_the_category_name_beside_the_category_figures(partner, untracked):
    """The scheme's category stays its name (the page shows it as a badge); the category's
    averages and ranks come as category_stats, or null when the scheme has no NAV history."""
    held = partner.get("/api/research/returns").json()[0]
    d = partner.get(f"/api/research/schemes/{held['id']}").json()
    assert isinstance(d["category"], str) and d["category"] == held["category"]
    assert isinstance(d["category_stats"], dict) and "returns" in d["category_stats"]
    bare = partner.get(f"/api/research/schemes/{untracked['id']}").json()
    assert isinstance(bare["category"], str) and bare["category"] == untracked["category"]
    assert bare["category_stats"] is None


@pytest.fixture
def no_network(monkeypatch):
    """Records any outbound HTTP (the test client's own requests do not use this transport)."""
    import httpx

    calls: list[str] = []

    def refuse(self, request):
        calls.append(str(request.url))
        raise AssertionError(f"outbound HTTP call to {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)

    def no_fetch(code, since, client=None):
        calls.append(f"fetch_history {code}")
        raise AssertionError("fetch_history called")

    monkeypatch.setattr(amfi, "fetch_history", no_fetch)
    return calls


def test_an_investor_opening_a_scheme_page_makes_no_http_call(investor, partner, untracked, no_network, monkeypatch):
    sid = untracked["id"]
    page = investor.get(f"/api/research/schemes/{sid}")
    assert page.status_code == 200 and page.json()["series"] == []
    assert no_network == []  # no synchronous call, not even an attempt
    body = page.json()
    assert "being downloaded" in body["history"]["note"] and body["history"]["request"]["status"] == "pending"
    assert body["returns"]["1y"] is None and body["risk"]["sd"] is None and body["nav"] == untracked["nav"]
    investor.get(f"/api/research/schemes/{sid}")
    partner.get(f"/api/research/compare?ids={sid},{untracked['id'] + 0}")  # 400 (same id twice), still nothing sent
    assert no_network == []
    with SessionLocal() as db:
        jobs = list(db.scalars(select(Job).where(Job.dedupe_key == fs.HISTORY_DEDUPE, Job.status == "queued")))
        assert len(jobs) == 1 and jobs[0].kind == fs.HISTORY_KIND  # one shared job, however many views

    # the job downloads it, throttled; then the page shows it
    fetched: list[int] = []

    def loaded(code, since, client=None):
        fetched.append(code)
        assert since >= date.today() - timedelta(days=366 * 10 + 5)
        today = date.today()
        return [(today - timedelta(days=2 - i), nav) for i, nav in enumerate((10, 11, 12))]

    monkeypatch.setattr(amfi, "fetch_history", loaded)
    pauses: list[float] = []
    monkeypatch.setattr(fs, "_sleep", pauses.append)
    with SessionLocal() as db:
        # only this test's scheme: other pending requests in the shared database are left alone
        out = fs.drain_history(db, client=object(), throttle=1.5, scheme_ids=[sid])
    assert out["fetched"] == 1 and fetched == [untracked["amfi_code"]] and pauses == [] and out["follow_up"] is False
    d = partner.get(f"/api/research/schemes/{sid}").json()
    assert [p[1] for p in d["series"]] == [10, 11, 12] and d["returns"]["since"] == 20.0
    assert d["history"]["request"]["status"] == "done" and d["history"]["note"] is None
    assert any(r["id"] == sid for r in partner.get("/api/research/returns").json())
    assert partner.post(f"/api/research/schemes/{sid}/track").json()["queued"] is False
    assert partner.get(f"/api/research/history?ids={sid}").json() == [
        {"id": sid, "held": True, "request": d["history"]["request"]}]


def test_a_failed_download_is_asked_for_again_later(partner, untracked, monkeypatch):
    sid = untracked["id"]
    r = partner.post(f"/api/research/schemes/{sid}/track")
    assert r.status_code == 202 and r.json()["queued"] is True

    def down(code, since, client=None):
        raise OSError("network is down")

    monkeypatch.setattr(amfi, "fetch_history", down)
    monkeypatch.setattr(fs, "_sleep", lambda s: None)
    with SessionLocal() as db:
        fs.drain_history(db, client=object(), scheme_ids=[sid])
    d = partner.get(f"/api/research/schemes/{sid}").json()
    assert d["history"]["request"]["status"] == "failed" and "could not be downloaded" in d["history"]["note"]
    with SessionLocal() as db:  # after the retry wait, a view asks again
        req = db.get(NavHistoryRequest, sid)
        req.tried_at = datetime.now(UTC) - timedelta(minutes=fs.research_settings.history_retry_minutes + 1)
        db.commit()
    assert partner.get(f"/api/research/schemes/{sid}").json()["history"]["request"]["status"] == "pending"

    # a page polling /history keeps a job queued while the download waits (the job that was
    # running when it asked may have held the dedupe key and finished without seeing it)
    with SessionLocal() as db:
        db.execute(delete(Job).where(Job.id.in_(untracked["jobs"])))
        db.commit()
    assert partner.get(f"/api/research/history?ids={sid}").json()[0]["request"]["status"] == "pending"
    with SessionLocal() as db:
        assert db.scalar(select(Job.id).where(Job.dedupe_key == fs.HISTORY_DEDUPE, Job.status == "queued")) in untracked["jobs"]


def test_two_first_views_at_once_make_one_request(untracked):
    """The second insert waits for the first and then does nothing: no IntegrityError, no 500."""
    import threading

    from sqlalchemy.dialects.postgresql import insert

    sid = untracked["id"]
    errors: list[BaseException] = []
    states: list[dict] = []

    def second_view():
        try:
            with SessionLocal() as db:
                states.append(fs.request_history(db, db.get(Scheme, sid)))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    with SessionLocal() as first:
        first.execute(insert(NavHistoryRequest).values(scheme_id=sid, status="pending", attempts=0, rows=0,
                                                       requested_at=datetime.now(UTC)))
        t = threading.Thread(target=second_view)
        t.start()
        t.join(0.5)  # blocked on the first view's uncommitted row
        first.commit()
    t.join(10)
    assert not errors and states and states[0]["status"] == "pending"
    with SessionLocal() as db:
        s = db.get(Scheme, sid)
        assert fs.request_history(db, s)["status"] == "pending"  # asked again: still one row, still pending
        db.execute(update(NavHistoryRequest).where(NavHistoryRequest.scheme_id == sid)
                   .values(status="failed", tried_at=datetime.now(UTC)))
        db.commit()
        assert fs.request_history(db, s)["status"] == "failed"  # within the retry wait it stays failed
        db.execute(update(NavHistoryRequest).where(NavHistoryRequest.scheme_id == sid).values(status="done"))
        db.commit()
        assert fs.request_history(db, s)["status"] == "pending"  # done but nothing held: asked again


def test_a_job_that_runs_out_of_batch_queues_a_follow_up(untracked, monkeypatch):
    from app.jobs.handlers import research as handlers
    from app.jobs.registry import JobContext

    sid = untracked["id"]
    with SessionLocal() as db:
        fs.request_history(db, db.get(Scheme, sid))
        out = fs.drain_history(db, client=object(), limit=0, scheme_ids=[sid], follow_up_key=fs.HISTORY_NEXT)
        assert out["pending"] >= 1 and out["follow_up"] is True
        nxt = db.scalar(select(Job).where(Job.dedupe_key == fs.HISTORY_NEXT, Job.status == "queued"))
        assert nxt is not None and nxt.id in untracked["jobs"] and nxt.kind == fs.HISTORY_KIND

        # the handler queues its follow-up under the key it does not hold itself
        keys: list[str | None] = []
        monkeypatch.setattr(fs, "drain_history", lambda db, **kw: keys.append(kw["follow_up_key"]) or {})
        own = db.scalar(select(Job).where(Job.dedupe_key == fs.HISTORY_DEDUPE, Job.status == "queued"))
        for job in (own, nxt):
            handlers.nav_history(JobContext(job_id=job.id, kind=job.kind, firm_id=None, payload={}, attempt=1, db=db))
        assert keys == [fs.HISTORY_NEXT, fs.HISTORY_DEDUPE]


# ---------------------------------------------------------------- TER and AUM files, own figures

def xlsx(sheets: dict[str, list[list]]) -> bytes:
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        ws = book.create_sheet(name)
        for row in rows:
            ws.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


@pytest.fixture
def flexi_schemes():
    """Two seeded schemes the files below name. The TER file's names match every plan and
    option of both funds, so every fact row the test can touch is put back as it was: rows
    made during the test are deleted, rows that were there before are restored."""
    with SessionLocal() as db:
        hdfc = db.scalar(select(Scheme).where(Scheme.amfi_code == 101762))
        ppfas = db.scalar(select(Scheme).where(Scheme.amfi_code == 122640))
        if hdfc is None or ppfas is None:
            pytest.skip(NEEDS_REAL_DATA)
        ids = [hdfc.id, ppfas.id]
        rows, _ = fs.parse_ter(fs.read_sheets("ter.csv", TER_CSV.encode()))
        touched = set(fs.match_rows(db, rows)[0]) | set(ids)
        before = db.scalar(select(FactLoad.id).order_by(FactLoad.id.desc()).limit(1)) or 0
        facts_before = db.scalar(select(func.max(SchemeFacts.id))) or 0
        kept = [{c.key: getattr(r, c.key) for c in SchemeFacts.__table__.columns}
                for r in db.scalars(select(SchemeFacts).where(SchemeFacts.scheme_id.in_(touched)))]
    yield {"hdfc": ids[0], "ppfas": ids[1]}
    with SessionLocal() as db:
        db.execute(delete(SchemeFacts).where(SchemeFacts.scheme_id.in_(touched) | (SchemeFacts.id > facts_before)))
        if kept:
            db.execute(SchemeFacts.__table__.insert(), kept)
        db.execute(delete(FactLoad).where(FactLoad.id > before))
        db.commit()


TER_CSV = """Sr,Scheme Name,Scheme Type,Scheme Category,TER Date,Regular Plan - Base TER (%),Regular Plan - GST (%),\
Regular Plan - Total TER (%),Direct Plan - Base TER (%),Direct Plan - GST (%),Direct Plan - Total TER (%)
1,HDFC Flexi Cap Fund,Open Ended,Equity Scheme - Flexi Cap Fund,01-Nov-2026,1.18,0.21,1.39,0.62,0.11,0.73
2,Parag Parikh Flexi Cap Fund,Open Ended,Equity Scheme - Flexi Cap Fund,01-Nov-2026,1.12,0.20,1.32,0.53,0.10,0.63
3,Imaginary Moonshot Fund,Open Ended,Equity Scheme - Thematic,01-Nov-2026,2.00,0.36,2.36,1.00,0.18,1.18
"""


def test_ter_and_aum_files_and_own_figures(partner, owner, investor, flexi_schemes):
    hdfc, ppfas = flexi_schemes["hdfc"], flexi_schemes["ppfas"]
    # the platform owner loads AMFI's TER table for every firm
    r = owner.post("/api/research/facts/upload?kind=ter", files={"file": ("ter.csv", TER_CSV.encode(), "text/csv")})
    assert r.status_code == 201, r.text
    load = r.json()
    assert load["shared"] and load["rows"] == 6 and load["matched"] >= 2 and load["source"] == "amfi"
    assert any("Moonshot" in u for u in load["unmatched"])
    d = partner.get(f"/api/research/schemes/{hdfc}").json()
    assert d["fact_sheet"]["expense_ratio"] == 1.39  # Regular plan's total TER
    assert d["fact_sources"]["expense_ratio"] == {"source": "amfi", "label": "AMFI", "as_of": "2026-11-01"}
    assert partner.get(f"/api/research/schemes/{ppfas}").json()["fact_sheet"]["expense_ratio"] == 1.32

    # scheme-wise average AUM, in ₹ lakh, two AUM columns added up
    aum = xlsx({"AAUM": [
        ["Average Assets under Management (AAUM) for the quarter July - September 2026 (Rs in Lakhs)"],
        [],
        ["Sr No", "AMFI Code", "Scheme NAV Name",
         "Average AUM for the Quarter - Excluding Fund of Funds - Domestic but including Fund of Funds - Overseas",
         "Average AUM for the Quarter - Fund of Funds - Domestic"],
        [1, 101762, "HDFC Flexi Cap Fund - Regular Plan - Growth Option", 152000, 1000],
        [2, 999999999, "Nothing", 5, 0],
        ["", "", "Grand Total", 152005, 1000],
    ]})
    r = owner.post("/api/research/facts/upload?kind=aum", files={"file": ("aaum.xlsx", aum, "application/octet-stream")})
    assert r.status_code == 201 and r.json()["matched"] == 1 and r.json()["period"] == "Jul - Sep 2026", r.text
    d = investor.get(f"/api/research/schemes/{hdfc}").json()
    assert d["fact_sheet"]["aum_cr"] == 1530.0 and d["fact_sources"]["aum_cr"]["as_of"] == "Jul - Sep 2026"

    # the office types its own figures: they win for this firm only
    bad = partner.patch(f"/api/research/schemes/{hdfc}/facts", json={"expense_ratio": 9})
    assert bad.status_code == 400 and "between" in bad.json()["detail"]
    assert partner.patch(f"/api/research/schemes/{hdfc}/facts", json={"riskometer": "Scary"}).status_code == 400
    own = partner.patch(f"/api/research/schemes/{hdfc}/facts",
                        json={"expense_ratio": 1.25, "benchmark": "NIFTY 500 TRI", "riskometer": "Very High", "min_sip": 100})
    assert own.status_code == 200, own.text
    assert own.json()["fact_sheet"]["expense_ratio"] == 1.25 and own.json()["fact_sources"]["expense_ratio"]["source"] == "manual"
    assert own.json()["fact_sheet"]["aum_cr"] == 1530.0  # not entered, so the loaded figure stays
    assert owner.get(f"/api/research/schemes/{hdfc}").json()["fact_sheet"]["expense_ratio"] == 1.39  # other viewers: AMFI's
    assert investor.get(f"/api/research/schemes/{hdfc}").json()["fact_sheet"]["benchmark"] == "NIFTY 500 TRI"  # same firm
    cleared = partner.patch(f"/api/research/schemes/{hdfc}/facts", json={"expense_ratio": None}).json()
    assert cleared["fact_sheet"]["expense_ratio"] == 1.39 and cleared["fact_sheet"]["benchmark"] == "NIFTY 500 TRI"
    assert partner.delete(f"/api/research/schemes/{hdfc}/facts").status_code == 204
    assert partner.get(f"/api/research/schemes/{hdfc}").json()["fact_sheet"]["benchmark"] is None

    # an office's own TER upload is its own
    r = partner.post("/api/research/facts/upload?kind=ter", files={"file": ("ter.csv", TER_CSV.replace("1.39", "1.41").encode(), "text/csv")})
    assert r.status_code == 201 and not r.json()["shared"]
    assert partner.get(f"/api/research/schemes/{hdfc}").json()["fact_sources"]["expense_ratio"]["source"] == "upload"
    assert owner.get(f"/api/research/schemes/{hdfc}").json()["fact_sheet"]["expense_ratio"] == 1.39
    loads = partner.get("/api/research/facts/loads").json()["rows"]
    assert {x["kind"] for x in loads} >= {"ter", "aum"}
    assert investor.post("/api/research/facts/upload?kind=ter", files={"file": ("t.csv", TER_CSV.encode(), "text/csv")}).status_code == 403
    no_table = partner.post("/api/research/facts/upload?kind=ter", files={"file": ("t.csv", b"a,b\n1,2", "text/csv")})
    assert no_table.status_code == 400 and "Total TER" in no_table.json()["detail"]
    assert partner.post("/api/research/facts/upload?kind=nav", files={"file": ("t.csv", b"a", "text/csv")}).status_code == 400


def test_the_latest_ter_row_wins_whatever_the_file_order():
    with SessionLocal() as db:
        hdfc = db.scalar(select(Scheme.id).where(Scheme.amfi_code == 101762))
        if hdfc is None:
            pytest.skip(NEEDS_REAL_DATA)
        rows = [fs.FactRow(None, 101762, "Regular", 1.30, date(2026, 11, 20)),  # the latest change, listed first
                fs.FactRow(None, 101762, "Regular", 1.39, date(2026, 11, 1)),
                fs.FactRow(None, 101762, "Regular", 1.50, None)]  # no date: the oldest
        matched, _ = fs.match_rows(db, rows)
        assert matched[hdfc].value == 1.30 and matched[hdfc].as_of == date(2026, 11, 20)
        # the same date under a code and a name: the code is exact, so it wins
        same = [fs.FactRow(None, 101762, "Regular", 1.20, date(2026, 11, 1)),
                fs.FactRow("HDFC Flexi Cap Fund", None, "Regular", 1.10, date(2026, 11, 1))]
        matched, _ = fs.match_rows(db, same)
        assert matched[hdfc].value == 1.20
        assert any(r.value == 1.10 for sid, r in matched.items() if sid != hdfc)  # the name still reaches the other options


def _rezip(raw: bytes, extra: dict[str, bytes]) -> bytes:
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            dst.writestr(info, src.read(info.filename))
        for name, data in extra.items():
            dst.writestr(name, data)
    return out.getvalue()


def test_spreadsheet_limits_are_kept(monkeypatch):
    import openpyxl

    # a tiny workbook that declares A1:XFD3000: rows are not padded out to the declared size
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "Big"
    ws["A1"] = "Scheme Name"
    ws["XFD3000"] = "far away"
    for r in range(2, 2002):
        ws.cell(row=r, column=16384, value=1)  # a cell at XFD on 2,000 rows
    buf = io.BytesIO()
    book.save(buf)
    raw = buf.getvalue()
    sheets = fs.read_sheets("big.xlsx", raw)
    assert sheets == [("Big", [["Scheme Name"]])]  # cells past column 64 are ignored, empty rows left out

    # trailing empty cells are trimmed and blank rows skipped; a short row stays short
    small = xlsx({"S": [["a", None, None], [None, None], [], ["b", "c", ""]]})
    assert fs.read_sheets("s.xlsx", small) == [("S", [["a"], ["b", "c"]])]

    # a part packed far tighter than any real workbook (a zip bomb) is refused before it is opened
    bomb = _rezip(small, {"xl/media/padding.bin": b"\0" * 3_000_000})
    with pytest.raises(fs.FileError, match="packed too tightly"):
        fs.read_sheets("bomb.xlsx", bomb)
    monkeypatch.setattr(fs, "MAX_UNZIPPED", 1000)
    with pytest.raises(fs.FileError, match="unpacks to more than"):
        fs.read_sheets("s.xlsx", small)
    monkeypatch.setattr(fs, "MAX_UNZIPPED", 100_000_000)
    monkeypatch.setattr(fs, "MAX_SHEETS", 2)
    with pytest.raises(fs.FileError, match="more than 2 sheets"):
        fs.read_sheets("many.xlsx", xlsx({"A": [["x"]], "B": [["y"]], "C": [["z"]]}))
    monkeypatch.setattr(fs, "MAX_SHEETS", 300)
    monkeypatch.setattr(fs, "MAX_CELLS", 3)
    with pytest.raises(fs.FileError, match="too many filled cells"):
        fs.read_sheets("s.xlsx", xlsx({"A": [["a", "b"], ["c", "d"]]}))


# ---------------------------------------------------------------- holdings: CSV and AMC portfolio files, overlap

def test_holdings_csv(partner, investor):
    sid = partner.get("/api/research/returns").json()[0]["id"]
    url = f"/api/research/schemes/{sid}/holdings"

    def put(client, text):
        return client.put(url, files={"file": ("holdings.csv", text.encode(), "text/csv")})

    assert investor.put(url, files={"file": ("h.csv", b"A,B,1", "text/csv")}).status_code == 403
    assert put(partner, "name,sector,weight\nA Ltd,Banks,abc").status_code == 400
    assert "more than 100" in put(partner, "A Ltd,Banks,60\nB Ltd,IT,41").json()["detail"]
    assert put(partner, "A Ltd,Banks,-1").status_code == 400
    assert put(partner, "A Ltd,Banks").status_code == 400
    assert put(partner, "name,sector,weight").status_code == 400
    assert "ISIN" in put(partner, "A Ltd,Banks,5,NOTANISIN").json()["detail"]
    try:
        ok = put(partner, "Name,Sector,Weight %\nA Ltd,Banks,6.5%,INE040A01034\n=cmd Ltd,,3.25\n")
        assert ok.status_code == 200 and ok.json()["total_weight"] == 9.75 and ok.json()["kind"] == "csv"
        assert ok.json()["holdings"][0]["isin"] == "INE040A01034"
        assert put(partner, "B Ltd,IT,4").status_code == 200  # replaces, does not add
        d = partner.get(f"/api/research/schemes/{sid}").json()
        assert [(h["name"], h["sector"], h["weight"]) for h in d["holdings"]] == [("B Ltd", "IT", 4.0)]
        assert d["holdings_source"]["kind"] == "csv"
    finally:
        assert partner.delete(url).status_code == 204
    d = partner.get(f"/api/research/schemes/{sid}").json()
    assert d["holdings"] == [] and d["holdings_source"] is None


def amc_sheet(title: str, rows: list[tuple[str, str | None, str, float]]) -> list[list]:
    """The common layout of an AMC's monthly portfolio: title rows, a header, a heading row,
    holdings, cash and totals."""
    out: list[list] = [[title], ["Monthly Portfolio Statement as on October 31, 2026"], [],
                       ["Name of the Instrument", "ISIN", "Industry / Rating", "Quantity", "Market/Fair Value (Rs. in Lacs)",
                        "% to Net Assets"],
                       ["Equity & Equity related", None, None, None, None, None]]
    for name, isin, industry, pct in rows:
        out.append([name, isin, industry, 1000, 12345.6, pct])
    out += [["TREPS", None, None, None, 500, 0.02], ["Net Receivables / (Payables)", None, None, None, -20, -0.001],
            ["Grand Total", None, None, None, 99999, 1.0]]
    return out


def test_amc_portfolio_files_and_overlap(partner, investor, owner):
    hdfc_id = partner.get("/api/research/schemes?q=HDFC Flexi Cap Regular Growth&plan=Regular").json()["rows"][0]["id"]
    ppfas_id = partner.get("/api/research/schemes?q=Parag Parikh Flexi Cap&plan=Regular&option=Growth").json()["rows"][0]["id"]
    third_id = partner.get("/api/research/schemes?q=SBI Large Cap&plan=Regular&option=Growth").json()["rows"][0]["id"]
    # weights as fractions, as some AMCs publish them; the same ISIN twice is added up
    book = xlsx({
        "HDFCFLEXI": amc_sheet("HDFC Flexi Cap Fund (An open ended dynamic equity scheme)", [
            ("Infosys Limited", "INE009A01021", "IT - Software", 0.30), ("HDFC Bank Limited", "INE040A01034", "Banks", 0.25),
            ("HDFC Bank Limited", "INE040A01034", "Banks", 0.05), ("ITC Limited", "INE154A01025", "Diversified FMCG", 0.20)]),
        "HDFCMID": amc_sheet("HDFC Mid Cap Fund", [("Max Healthcare Institute Limited", "INE027H01010", "Healthcare", 0.5)]),
    })
    url = f"/api/research/schemes/{hdfc_id}/holdings"
    prev = partner.post(f"{url}/preview", files={"file": ("hdfc.xlsx", book, "application/octet-stream")}).json()
    assert prev["picked"] == "HDFCFLEXI" and {s["sheet"] for s in prev["sheets"]} == {"HDFCFLEXI", "HDFCMID"}
    try:
        r = partner.put(url, files={"file": ("hdfc.xlsx", book, "application/octet-stream")})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["kind"] == "amc_file" and body["sheet"] == "HDFCFLEXI" and body["as_of"] == "2026-10-31"
        assert {(h["name"], h["weight"], h["isin"]) for h in body["holdings"]} == {
            ("Infosys Limited", 30.0, "INE009A01021"), ("HDFC Bank Limited", 30.0, "INE040A01034"),
            ("ITC Limited", 20.0, "INE154A01025")}  # TREPS, receivables and totals have no ISIN, so they are left out
        # a workbook whose sheets do not name this scheme needs the sheet picked
        unclear = partner.put(f"/api/research/schemes/{third_id}/holdings", files={"file": ("x.xlsx", book, "application/octet-stream")})
        assert unclear.status_code == 400 and "Pick the sheet" in unclear.json()["detail"]
        assert partner.put(f"/api/research/schemes/{third_id}/holdings?sheet=HDFCMID",
                           files={"file": ("x.xlsx", book, "application/octet-stream")}).status_code == 200
        # a CSV export of the other fund's portfolio, with named columns in another order
        ppfas_csv = ("Parag Parikh Flexi Cap Fund\nISIN,Name of the Instrument,Industry,% to Net Assets\n"
                     "INE040A01034,HDFC Bank Ltd.,Banks,8.0\n,Infosys Ltd,IT - Software,5.5\nINE002A01018,Reliance Industries,Energy,6\n")
        r = partner.put(f"/api/research/schemes/{ppfas_id}/holdings", files={"file": ("ppfas.csv", ppfas_csv.encode(), "text/csv")})
        assert r.status_code == 200 and r.json()["kind"] == "amc_file" and len(r.json()["holdings"]) == 2, r.text

        o = partner.get(f"/api/research/overlap?ids={hdfc_id},{ppfas_id},{third_id}").json()
        pairs = {(p["a"], p["b"]): p["overlap_pct"] for p in o["result"]["pairs"]}
        assert pairs[(hdfc_id, ppfas_id)] == 8.0  # HDFC Bank min(30, 8); Infosys had no ISIN in that file, so it was not read
        assert pairs[(hdfc_id, third_id)] == 0.0 and o["missing"] == []
        assert partner.get(f"/api/research/overlap?ids={hdfc_id}").status_code == 400
        assert partner.get("/api/research/overlap?ids=" + ",".join(str(i) for i in range(1, 12))).status_code == 400
        # one firm's holdings are never another viewer's: the owner (no firm) sees none
        assert owner.get(f"/api/research/schemes/{hdfc_id}").json()["holdings"] == []
        broken = partner.put(url, files={"file": ("x.xlsx", b"PK\x03\x04broken", "application/octet-stream")})
        assert broken.status_code == 400 and "could not be opened" in broken.json()["detail"]
    finally:
        for sid in (hdfc_id, ppfas_id, third_id):
            partner.delete(f"/api/research/schemes/{sid}/holdings")
    o = partner.get(f"/api/research/overlap?ids={hdfc_id},{ppfas_id}").json()
    assert o["result"] is None and set(o["missing"]) == {hdfc_id, ppfas_id}


# ---------------------------------------------------------------- news

def test_news_has_no_sample_placeholders(partner):
    news = partner.get("/api/research/news").json()
    assert news["feed_connected"] is False and "has_samples" not in news
    assert not any(r["title"].startswith("Sample:") for r in news["rows"])
    for bad in ("javascript:alert(1)", "ftp://example.test/x", "example.test", "//example.test"):
        r = partner.post("/api/research/news", json={"title": "A real title", "url": bad})
        assert r.status_code == 400 and "http" in r.json()["detail"], bad
    assert partner.post("/api/research/news", json={"title": " "}).status_code == 400
    assert partner.post("/api/research/news", json={"title": "A title", "category": "gossip"}).status_code == 400
    item = partner.post("/api/research/news", json={"title": "<b>Our note</b>", "summary": "Text", "url": "https://example.test/a",
                                                    "category": "insight"}).json()
    try:
        assert item["title"] == "<b>Our note</b>" and item["own"] and item["category"] == "insight"
        assert partner.patch(f"/api/research/news/{item['id']}", json={"url": "data:text/html,x"}).status_code == 400
        assert partner.patch(f"/api/research/news/{item['id']}", json={"source": "Desk", "url": ""}).json()["url"] is None
        assert all(r["category"] == "insight" for r in partner.get("/api/research/news?category=insight").json()["rows"])
    finally:
        assert partner.delete(f"/api/research/news/{item['id']}").status_code == 204
    assert len(partner.get("/api/research/news").json()["rows"]) == len(news["rows"])
    with SessionLocal() as db:
        from app.models import News

        sample = db.scalar(select(News.id).where(News.firm_id.is_(None), News.title.like("Sample:%")).limit(1))
    if sample:
        assert partner.patch(f"/api/research/news/{sample}", json={"title": "Changed"}).status_code == 404


# ---------------------------------------------------------------- compare: category name vs figures

def test_compare_keeps_the_category_name_beside_the_category_figures(partner, untracked):
    """Compare sends the category as its name and the averages and ranks as category_stats,
    or null when a scheme has no NAV history (the page once showed "[object Object] · Flexi Cap Fund")."""
    held = max(partner.get("/api/research/returns").json(), key=lambda r: r["points"])
    c = partner.get(f"/api/research/compare?ids={held['id']},{untracked['id']}").json()
    by_id = {s["id"]: s for s in c["schemes"]}
    assert by_id[held["id"]]["category"] == held["category"]
    assert isinstance(by_id[held["id"]]["category_stats"], dict) and "returns" in by_id[held["id"]]["category_stats"]
    assert by_id[untracked["id"]]["category"] == untracked["category"]
    assert by_id[untracked["id"]]["category_stats"] is None


# ---------------------------------------------------------------- GST credit note refusal: Indian grouping

def test_credit_note_refusal_prints_the_amount_left_in_indian_grouping(monkeypatch):
    """The refusal names what is left as 12,34,567.00, like the emails and PDFs, not 1,234,567.00."""
    from types import SimpleNamespace

    from app.services.billing import gst

    original = SimpleNamespace(id=1, kind="invoice", taxable_paise=104_624_322, cgst_paise=9_416_189,
                               sgst_paise=9_416_189, igst_paise=0, total_paise=123_456_700)
    fake_db = SimpleNamespace(execute=lambda *_a, **_k: SimpleNamespace(scalar_one_or_none=lambda: original))
    monkeypatch.setattr(gst, "_credited_parts", lambda _db, _id: gst.Tax(0, 0, 0, 0))
    with pytest.raises(gst.InvoiceError) as refused:
        gst.create_credit_note(fake_db, 1, 123_456_701, "Too much")
    assert "Only Rs. 12,34,567.00 of this invoice is left to credit" in str(refused.value)
