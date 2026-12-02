from datetime import date
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services.cas_import import platform_for
from app.services.rta.folio import folio_key, norm_folio
from tests.account_helpers import accept_invite


@pytest.fixture(scope="module")
def owner() -> TestClient:
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": settings.seed_owner_email, "password": settings.seed_password})
    assert r.status_code == 200, r.text
    return c


def test_cas_helpers():
    assert norm_folio("1234567 / 89") == "1234567/89"  # kept with its check digits
    assert folio_key("1234567 / 89") == folio_key("1234567") == "1234567"
    assert platform_for("DIRECT") == "Direct with fund house"
    assert platform_for("ARN-12345").startswith("Other distributor")
    assert platform_for("INA000001").startswith("Investment adviser")


def test_office_numbers_leave_out_what_is_held_elsewhere(partner):
    agent = partner.get("/api/portfolio/summary").json()["value"]
    everything = partner.get("/api/portfolio/summary?held=all").json()["value"]
    outside = partner.get("/api/portfolio/summary?held=external").json()["value"]
    assert outside > 0 and abs(agent + outside - everything) < 1
    dash = partner.get("/api/dashboard").json()
    assert abs(dash["aum"] - agent) < 1 and abs(dash["held_elsewhere"] - outside) < 1


def test_investor_sees_everything_split_by_platform(investor):
    w = investor.get("/api/wealth").json()
    mf = w["mutual_funds"]
    assert abs(mf["via_agent"] + mf["elsewhere"] - mf["value"]) < 1
    assert abs(sum(h["value"] for h in w["holdings"]) - mf["value"]) < 1
    assert abs(sum(s["value"] for s in w["by_platform"]) - w["total_assets"]) < 1
    assert abs(sum(s["value"] for s in w["by_asset_class"]) - w["total_assets"]) < 1
    assert abs(w["total_assets"] - w["liabilities"] - w["net_worth"]) < 1
    assert w["firm"] in {s["name"] for s in w["by_platform"]}


def test_add_and_remove_a_fund_held_elsewhere(partner, investor):
    me = investor.get("/api/auth/me").json()["client_id"]
    scheme = investor.get("/api/schemes/search?q=nifty 50 index&plan=any").json()[0]
    before = investor.get("/api/wealth").json()["mutual_funds"]["elsewhere"]
    body = {"client_id": me, "scheme_id": scheme["id"], "platform": "Groww", "folio_no": "PYTEST-1",
            "units": 100, "invested": 5000, "purchase_date": "2024-01-15"}
    r = investor.post("/api/wealth/external-holdings", json=body)
    assert r.status_code == 201, r.text
    folio_id = r.json()["folio_id"]
    try:
        w = investor.get("/api/wealth").json()
        row = next(h for h in w["holdings"] if h["folio_id"] == folio_id)
        assert row["held_via"] == "external" and row["platform"] == "Groww" and row["cost"] == 5000
        assert w["mutual_funds"]["elsewhere"] > before
        stranger = next(c["id"] for c in partner.get("/api/clients").json() if c["family_id"] != partner.get(f"/api/clients/{me}").json()["family_id"])
        assert investor.post("/api/wealth/external-holdings", json={**body, "client_id": stranger}).status_code == 404
        assert investor.post("/api/wealth/external-holdings", json={**body, "purchase_date": "2999-01-01"}).status_code == 400
    finally:
        assert investor.delete(f"/api/wealth/external-folios/{folio_id}").status_code == 204
    assert abs(investor.get("/api/wealth").json()["mutual_funds"]["elsewhere"] - before) < 1


def test_the_firms_own_folio_cannot_be_deleted_as_external(investor):
    own = next(h for h in investor.get("/api/wealth").json()["holdings"] if h["held_via"] == "agent")
    assert investor.delete(f"/api/wealth/external-folios/{own['folio_id']}").status_code == 404


def test_cas_upload_refuses_what_is_not_a_pdf(investor):
    me = investor.get("/api/auth/me").json()["client_id"]
    r = investor.post("/api/wealth/cas", data={"client_id": me, "password": "x"}, files={"file": ("a.pdf", b"hello", "application/pdf")})
    assert r.status_code == 400


AGENT_PASSWORD = "pytest-pass-123"


def _last_mail_id() -> int:
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.model_parts.mail import MailOutbox

    with SessionLocal() as db:
        return db.scalar(select(func.coalesce(func.max(MailOutbox.id), 0)))


def test_owner_manages_agents_and_nobody_else_can(owner, partner, investor):
    assert partner.get("/api/admin/agents").status_code == 403
    assert investor.get("/api/admin/agents").status_code == 403
    assert owner.get("/api/dashboard").status_code == 403
    agents = owner.get("/api/admin/agents").json()
    assert any(a["slug"] == "demo-wealth" and a["aum"] > 0 for a in agents)
    body = {"firm_name": "Pytest Advisors", "slug": "pytest-advisors", "arn_code": "ARN-99999", "partner_name": "Py Test",
            "partner_email": "pytest-partner@demo.test"}
    assert owner.post("/api/admin/agents", json={**body, "slug": "Admin"}).status_code == 400
    since = _last_mail_id()
    created = owner.post("/api/admin/agents", json=body)
    assert created.status_code == 201, created.text
    firm_id = created.json()["id"]
    try:
        assert owner.post("/api/admin/agents", json=body).status_code == 409
        # the partner chooses their own password from the emailed invite
        new = accept_invite(body["partner_email"], AGENT_PASSWORD, since)
        creds = {"email": body["partner_email"], "password": AGENT_PASSWORD}
        assert new.get("/api/clients").json() == []  # a new firm sees none of the demo firm's clients
        assert TestClient(app).get("/api/public/brand/pytest-advisors").json()["name"] == "Pytest Advisors"
        assert owner.patch(f"/api/admin/agents/{firm_id}", json={"is_active": False}).status_code == 200
        assert TestClient(app).post("/api/auth/login", json=creds).status_code == 403
        assert TestClient(app).get("/api/public/brand/pytest-advisors").status_code == 404
    finally:
        from app.db import SessionLocal
        from app.models import Firm
        with SessionLocal() as db:
            db.delete(db.get(Firm, firm_id))
            db.commit()


def test_branding_link_and_logo_rules(partner, investor):
    assert investor.put("/api/branding", json={"slug": "x-y-z"}).status_code == 403
    assert partner.put("/api/branding", json={"logo": "data:image/svg+xml;base64,AAAA"}).status_code == 400
    assert partner.put("/api/branding", json={"slug": "Bad Slug"}).status_code == 400
    assert partner.get("/api/branding").json()["slug"] == "demo-wealth"
    assert TestClient(app).get("/api/public/brand/demo-wealth").status_code == 200


def test_one_agent_cannot_see_or_change_anothers_news_or_holdings(owner, partner):
    body = {"firm_name": "Pytest Second", "slug": "pytest-second", "arn_code": "ARN-88888", "partner_name": "Second",
            "partner_email": "pytest-second@demo.test"}
    since = _last_mail_id()
    firm_id = owner.post("/api/admin/agents", json=body).json()["id"]
    other = accept_invite(body["partner_email"], AGENT_PASSWORD, since)
    sid = partner.get("/api/schemes/search?q=flexi cap").json()[0]["id"]
    item = partner.post("/api/research/news", json={"title": "Demo firm's private note"}).json()
    try:
        r = partner.put(f"/api/research/schemes/{sid}/holdings", files={"file": ("h.csv", b"name,sector,weight\nAlpha Ltd,Banks,9.5\n", "text/csv")})
        assert r.status_code == 200, r.text
        # the other agent sees neither, and cannot touch them
        assert item["id"] not in {n["id"] for n in other.get("/api/research/news").json()["rows"]}
        assert other.patch(f"/api/research/news/{item['id']}", json={"title": "Hijacked"}).status_code == 404
        assert other.delete(f"/api/research/news/{item['id']}").status_code == 404
        assert other.get(f"/api/research/schemes/{sid}").json()["holdings"] == []
        assert other.delete(f"/api/research/schemes/{sid}/holdings").status_code == 204  # clears only its own (none)
        assert len(partner.get(f"/api/research/schemes/{sid}").json()["holdings"]) == 1
        # items shipped with the product (no firm) are readable by both and changeable by neither
        from app.db import SessionLocal
        from app.models import News

        with SessionLocal() as db:
            shipped = News(title=f"Platform note {secrets.token_hex(3)}", summary="For every firm", source="Platform",
                           category="market")
            db.add(shipped)
            db.commit()
            shipped_id = shipped.id
        assert shipped_id in {n["id"] for n in other.get("/api/research/news").json()["rows"] if not n["own"]}
        assert partner.delete(f"/api/research/news/{shipped_id}").status_code == 400
    finally:
        if "shipped_id" in locals():
            from app.db import SessionLocal
            from app.models import News

            with SessionLocal() as db:
                db.query(News).filter(News.id == shipped_id).delete()
                db.commit()
        partner.delete(f"/api/research/news/{item['id']}")
        partner.delete(f"/api/research/schemes/{sid}/holdings")
        from app.db import SessionLocal
        from app.models import Firm
        with SessionLocal() as db:
            db.delete(db.get(Firm, firm_id))
            db.commit()


MFC_SAMPLE = """Consolidated Account Statement
( From Date : 01-Nov-2026 To Date : 30-Nov-2026 )
PAN: ABCDE1234F
TEST INVESTOR
MFCentralDetailCAS_v1.2_1-2_01-Nov-2026_30-Nov-2026 Page 2 of 3
SoA Holdings Demat Holdings
HDFC Mutual Fund
FOLIO NO: 1234567
HDFC Mid Cap Fund - Regular Plan - Growth (Advisor: ARN-123864/Some Adviser) ISIN: INF179K01CR2
KYC : OK
Opening Unit Balance: 1,149.747
06-NOV-2026 SIP Purchase - Instalment 41/60 - via Edge360 4,999.75 24.549 203.66 1,174.296
20-NOV-2026 Redemption 10,000.00 (40.000) 250.00 1,134.296
Closing Unit Balance: 1,134.296 Nav as on 27-NOV-2026: INR 208.970 Valuation on 30-Nov-2026 : INR 2,37,033.83
PPFAS Mutual Fund
FOLIO NO: 999
Parag Parikh Flexi Cap Fund - Regular Plan Growth (formerly Parag Parikh Long Term Value Fund) (Advisor: DIRECT) ISIN: INF879O01019
Opening Unit Balance: 10.000
--- --- No Transaction during this statement period --- --- --- --- ---
Closing Unit Balance: 10.000 Nav as on 27-NOV-2026: INR 87.2154 Valuation on 30-Nov-2026 : INR 872.15
"""


def test_mfcentral_statement_is_read():
    from app.services.cas_import import is_mfcentral, parse_mfcentral

    assert is_mfcentral(MFC_SAMPLE)
    d = parse_mfcentral(MFC_SAMPLE)
    assert d["statement_period"] == {"from": "01-Nov-2026", "to": "30-Nov-2026"}
    assert d["investor_info"]["name"] == "TEST INVESTOR"
    hdfc, ppfas = (f["schemes"][0] for f in d["folios"])
    assert d["folios"][0]["amc"] == "HDFC Mutual Fund" and d["folios"][0]["PAN"] == "ABCDE1234F"
    assert hdfc["isin"] == "INF179K01CR2" and hdfc["advisor"] == "ARN-123864" and hdfc["advisor_name"] == "Some Adviser"
    assert [t["type"] for t in hdfc["transactions"]] == ["PURCHASE_SIP", "REDEMPTION"]
    assert hdfc["transactions"][1]["units"] == D("-40.000")
    assert hdfc["open"] + sum(t["units"] for t in hdfc["transactions"]) == hdfc["close"]
    assert ppfas["scheme"].startswith("Parag Parikh Flexi Cap") and ppfas["advisor"] == "DIRECT" and ppfas["transactions"] == []
    assert platform_for("DIRECT") == "Direct with fund house"
    assert platform_for("ARN-1", "some adviser") == "Some Adviser (ARN-1)"


# ---------------------------------------------------------------- CAS import hardening (P08)

import secrets  # noqa: E402
import time  # noqa: E402
from datetime import UTC, datetime, timedelta  # noqa: E402

from sqlalchemy import delete, select  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.model_parts.files import StoredFile  # noqa: E402
from app.model_parts.jobs import Job  # noqa: E402
from app.models import TXN_IN, TXN_OUT, Client, Folio, Scheme, Transaction  # noqa: E402
from app.services.cas_import import import_cas  # noqa: E402
from app.services.cas_parse import CasReadError, CasSettings, parse_in_subprocess  # noqa: E402


def text_pdf(lines: list[str]) -> bytes:
    """A one-page PDF whose text is `lines`, one per line (Helvetica). Enough for pdfium to read back."""
    def esc(t: str) -> str:
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    body = "BT /F1 8 Tf 10 TL 20 820 Td " + " ".join(f"({esc(ln)}) Tj T*" for ln in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(body)} >>\nstream\n{body}\nendstream", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


def random_pan() -> str:
    letters = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(4))
    return f"Y{letters}{secrets.randbelow(9000) + 1000}Z"


@pytest.fixture
def made(partner):
    """Clients made for a test (with a PAN), and the files and jobs to clear away afterwards."""
    state = {"clients": [], "files": [], "jobs": []}

    def client(name: str = "Pytest Cas") -> tuple[int, str]:
        pan = random_pan()
        r = partner.post("/api/clients", json={"name": name, "pan": pan})
        assert r.status_code == 201, r.text
        state["clients"].append(r.json()["id"])
        return r.json()["id"], pan

    state["client"] = client
    yield state
    from app.integrations.filestore import purge

    with SessionLocal() as db:
        for fid in state["files"]:
            row = db.get(StoredFile, fid)
            if row is not None and row.purged_at is None:
                purge(db, row)
        if state["jobs"]:
            db.execute(delete(Job).where(Job.id.in_(state["jobs"])))
        db.commit()
    for cid in state["clients"]:
        partner.delete(f"/api/clients/{cid}")


@pytest.fixture(scope="module")
def two_schemes() -> list[Scheme]:
    with SessionLocal() as db:
        rows = db.scalars(select(Scheme).where(Scheme.isin.is_not(None), Scheme.nav.is_not(None)).order_by(Scheme.id).limit(200)).all()
        picked = {}
        for s in rows:
            picked.setdefault(s.amc_id, s)
            if len(picked) == 2:
                break
        return list(picked.values())


# A year of monthly SIPs, two identical ones on 5 Apr (the occurrence counter), one redemption in August.
YEAR = [(date(2025, m, 5), "PURCHASE_SIP", D(5000), (D(5000) / D(100 + m)).quantize(D("0.001")), D(100 + m)) for m in range(1, 13)]
YEAR.insert(4, YEAR[3])
YEAR.append((date(2025, 8, 20), "REDEMPTION", D("-2160.00"), D("-20.000"), D("108.00")))
YEAR.sort(key=lambda t: t[0])
OPENING = D("100.000")


def units_before(day: date) -> D:
    return OPENING + sum((u for d, _, _, u, _ in YEAR if d < day), D(0))


def statement(pan: str, folio: str, isin: str, start: date, end: date, *, kind: str = "DETAILED") -> dict:
    rows = [t for t in YEAR if start <= t[0] <= end]
    close = units_before(start) + sum((t[3] for t in rows), D(0))
    return {
        "statement_period": {"from": start.strftime("%d-%b-%Y"), "to": end.strftime("%d-%b-%Y")},
        "investor_info": {"name": "Pytest Cas", "email": "", "address": "", "mobile": ""},
        "cas_type": kind, "file_type": "CAMS",
        "folios": [{"folio": folio, "amc": "", "PAN": pan, "schemes": [{
            "scheme": "Pytest fund", "advisor": "DIRECT", "isin": isin, "amfi": None, "rta_code": "", "rta": "CAMS",
            "open": units_before(start), "close": close, "close_calculated": close,
            "valuation": {"date": end, "nav": D(120), "value": close * 120, "cost": None},
            "transactions": [{"date": d, "description": k, "amount": a, "units": u, "nav": n, "balance": None, "type": k}
                             for d, k, a, u, n in rows],
        }]}],
    }


def load(client_id: int, *statements: dict) -> list[dict]:
    out = []
    with SessionLocal() as db:
        client = db.get(Client, client_id)
        for st in statements:
            out.append(import_cas(db, st, client, [client]).as_dict())
            db.commit()
    return out


def holdings(partner, client_id: int) -> list[tuple]:
    w = partner.get(f"/api/wealth?client_id={client_id}").json()
    return sorted((h["scheme_id"], round(h["units"], 3), round(h["cost"], 0)) for h in w["holdings"])


def test_overlapping_statements_give_the_same_holdings_as_one(partner, made, two_schemes):
    isin = two_schemes[0].isin
    full = date(2025, 1, 1), date(2025, 12, 31)
    early = date(2025, 1, 1), date(2025, 6, 30)
    late = date(2025, 4, 1), date(2025, 12, 31)
    one, pan1 = made["client"]()
    fwd, pan2 = made["client"]()
    back, pan3 = made["client"]()
    load(one, statement(pan1, "9100001", isin, *full))
    a, b = load(fwd, statement(pan2, "9100002 / 11", isin, *early), statement(pan2, "9100002", isin, *late))
    assert a["opening_lots"] == 1 and b["opening_lots"] == 0
    assert b["duplicates"] == sum(1 for t in YEAR if late[0] <= t[0] <= early[1])  # both April SIPs recognised
    c, d = load(back, statement(pan3, "9100003", isin, *late), statement(pan3, "9100003", isin, *early))
    assert d["replaced_lots"] == 1  # the April opening lot gave way to the real January-March rows
    expected = holdings(partner, one)
    assert expected and expected[0][1] == float(units_before(date(2026, 1, 1)))
    assert holdings(partner, fwd) == expected
    assert holdings(partner, back) == expected
    # and once more: nothing new
    again = load(fwd, statement(pan2, "9100002", isin, *full))[0]
    assert again["transactions_added"] == 0 and again["opening_lots"] == 0
    assert holdings(partner, fwd) == expected


def test_adjacent_and_gapped_statements_newest_first_give_the_same_holdings(partner, made, two_schemes):
    isin = two_schemes[0].isin
    one, pan1 = made["client"]()
    load(one, statement(pan1, "9110001", isin, date(2025, 1, 1), date(2025, 12, 31)))
    expected = holdings(partner, one)
    # adjacent halves, the newer first: its opening lot gives way to the older half's history
    adj, pan2 = made["client"]()
    a, b = load(adj, statement(pan2, "9110002", isin, date(2025, 7, 1), date(2025, 12, 31)),
                statement(pan2, "9110002", isin, date(2025, 1, 1), date(2025, 6, 30)))
    assert a["opening_lots"] == 1 and b["opening_lots"] == 1 and b["replaced_lots"] == 1
    assert holdings(partner, adj) == expected
    # a gap (April to June missing), the newer first: the July lot keeps only the missing units
    gap, pan3 = made["client"]()
    _, c = load(gap, statement(pan3, "9110003", isin, date(2025, 7, 1), date(2025, 12, 31)),
                statement(pan3, "9110003", isin, date(2025, 1, 1), date(2025, 3, 31)))
    assert c["adjusted_lots"] == 1 and any("more than the history here gives" in w for w in c["warnings"])
    assert [h[:2] for h in holdings(partner, gap)] == [h[:2] for h in expected]
    # the missing quarter arrives: the estimate goes and the holding is the full statement's
    d = load(gap, statement(pan3, "9110003", isin, date(2025, 4, 1), date(2025, 6, 30)))[0]
    assert d["replaced_lots"] == 1 and d["opening_lots"] == 0
    assert holdings(partner, gap) == expected


def test_a_summary_before_an_older_detailed_statement_does_not_double(partner, made, two_schemes):
    isin = two_schemes[1].isin
    one, pan1 = made["client"]()
    load(one, statement(pan1, "9120001", isin, date(2025, 1, 1), date(2025, 12, 31)))
    expected = holdings(partner, one)
    cid, pan = made["client"]()
    summary = statement(pan, "9120002", isin, date(2025, 1, 1), date(2025, 12, 31), kind="SUMMARY")
    summary["folios"][0]["schemes"][0]["transactions"] = []
    a, b = load(cid, summary, statement(pan, "9120002", isin, date(2025, 1, 1), date(2025, 6, 30)))
    assert a["transactions_added"] == 1 and b["adjusted_lots"] == 1
    assert [h[:2] for h in holdings(partner, cid)] == [h[:2] for h in expected]
    c = load(cid, statement(pan, "9120002", isin, date(2025, 7, 1), date(2025, 12, 31)))[0]
    assert c["replaced_lots"] == 1  # the summary lot: the history now explains all of it
    assert holdings(partner, cid) == expected
    # the summary again, after the full history: nothing changes
    d = load(cid, summary)[0]
    assert d["transactions_added"] == 0 and d["duplicates"] == 1
    assert holdings(partner, cid) == expected


def custom(pan: str, folio: str, isin: str, start: date, end: date, opening: D, rows: list[tuple], close: D) -> dict:
    st = statement(pan, folio, isin, start, end)
    sch = st["folios"][0]["schemes"][0]
    sch["open"], sch["close"], sch["close_calculated"] = opening, close, close
    sch["transactions"] = [{"date": d, "description": k, "amount": a, "units": u, "nav": n, "balance": None, "type": k}
                           for d, k, a, u, n in rows]
    return st


def test_reversals_segregation_and_the_closing_balance(partner, made, two_schemes):
    cid, pan = made["client"]()
    isin, other = two_schemes[0].isin, two_schemes[1].isin
    sips = [(date(2025, m, 5), "PURCHASE_SIP", D(5000), D("50.000"), D(100)) for m in (1, 2, 3)]
    bounced = (date(2025, 3, 9), "REVERSAL", D("-5000.00"), D("-50.000"), D(100))
    a = load(cid, custom(pan, "9130001", isin, date(2025, 1, 1), date(2025, 3, 31), D(0), [*sips, bounced], D("100.000")))[0]
    assert a["reversals"] == 1 and not any("closes with" in w for w in a["warnings"])
    assert holdings(partner, cid)[0][1] == 100.0
    # an older statement with the bounced SIP but not its reversal adds nothing
    b = load(cid, custom(pan, "9130001", isin, date(2025, 1, 1), date(2025, 3, 6), D(0), sips, D("150.000")))[0]
    assert b["transactions_added"] == 0 and b["duplicates"] == 3
    assert holdings(partner, cid)[0][1] == 100.0
    # a reversal whose purchase is inside the opening balance still takes the units out
    c = load(cid, custom(pan, "9130009", isin, date(2025, 4, 1), date(2025, 4, 30), D("80.000"),
                         [(date(2025, 4, 2), "REVERSAL", D("-1000.00"), D("-10.000"), D(100))], D("70.000")))[0]
    assert c["reversals"] == 1 and not any("closes with" in w for w in c["warnings"])
    # units moved to a segregated portfolio come in at no cost
    seg = (date(2025, 2, 1), "SEGREGATION", None, D("50.000"), None)
    load(cid, custom(pan, "9130002", other, date(2025, 1, 1), date(2025, 3, 31), D(0), [seg], D("50.000")))
    by_scheme = {h[0]: h for h in holdings(partner, cid)}
    assert by_scheme[two_schemes[1].id][1:] == (50.0, 0)
    # a closing balance the rows do not reach is reported
    d = load(cid, custom(pan, "9130003", isin, date(2025, 1, 1), date(2025, 3, 31), D(0), sips[:1], D("75.000")))[0]
    assert any("closes with 75.000 units" in w for w in d["warnings"])


def registrar_folio(db, investor):
    me = investor.get("/api/auth/me").json()["client_id"]
    family = db.get(Client, me)
    members = [family] if not family.family_id else list(db.scalars(select(Client).where(Client.family_id == family.family_id)))
    folio, scheme_id = db.execute(
        select(Folio, Transaction.scheme_id).join(Transaction, Transaction.folio_id == Folio.id)
        .where(Folio.client_id.in_([m.id for m in members]), Folio.held_via == "agent", Transaction.source == "rta").limit(1)
    ).first()
    held = set(db.scalars(select(Transaction.scheme_id).where(Transaction.folio_id == folio.id)))
    direct = db.scalar(select(Scheme).where(Scheme.amc_id == folio.amc_id, Scheme.isin.is_not(None), Scheme.id.not_in(held)).limit(1))
    return members, folio, db.get(Scheme, scheme_id), direct


def test_a_cas_after_the_registrar_feed_does_not_double_the_units(investor):
    me = investor.get("/api/auth/me").json()["client_id"]
    with SessionLocal() as db:
        family = db.get(Client, me)
        members = [family] if not family.family_id else list(db.scalars(select(Client).where(Client.family_id == family.family_id)))
        folio, scheme_id = db.execute(
            select(Folio, Transaction.scheme_id).join(Transaction, Transaction.folio_id == Folio.id)
            .where(Folio.client_id.in_([m.id for m in members]), Folio.held_via == "agent", Transaction.source == "rta").limit(1)
        ).first()
        owner = db.get(Client, folio.client_id)
        scheme = db.get(Scheme, scheme_id)

        def units() -> D:
            rows = db.scalars(select(Transaction).where(Transaction.folio_id == folio.id, Transaction.scheme_id == scheme_id)).all()
            return sum((t.units if t.type in TXN_IN else -t.units if t.type in TXN_OUT else D(0) for t in rows), D(0))

        before = units()
        st = statement(owner.pan or random_pan(), f" {folio.folio_no.split('/')[0]} / 77 ", scheme.isin or "", date(2025, 1, 1), date(2025, 12, 31))
        if not scheme.isin:
            st["folios"][0]["schemes"][0]["amfi"] = str(scheme.amfi_code)
        try:
            r = import_cas(db, st, owner, members)
            assert r.already_with_agent == 1 and r.agent_rows_skipped == len(YEAR) and r.transactions_added == 0
            assert units() == before
        finally:
            db.rollback()


def test_a_direct_plan_in_a_registrar_folio_is_imported_beside_it(investor):
    from app.models import Arn

    with SessionLocal() as db:
        members, folio, _, direct = registrar_folio(db, investor)
        owner = db.get(Client, folio.client_id)
        units = lambda f: sum((t.units if t.type in TXN_IN else -t.units if t.type in TXN_OUT else D(0)  # noqa: E731
                               for t in db.scalars(select(Transaction).where(Transaction.folio_id == f.id))), D(0))
        before = units(folio)
        st = statement(owner.pan or random_pan(), f" {folio.folio_no.split('/')[0]} / 77 ", direct.isin, date(2025, 1, 1), date(2025, 12, 31))
        try:
            r = import_cas(db, st, owner, members)
            assert r.already_with_agent == 0 and r.folios_added == 1 and r.transactions_added == len(YEAR) + 1
            beside = db.scalars(select(Folio).where(Folio.client_id == owner.id, Folio.amc_id == folio.amc_id, Folio.id != folio.id)).all()
            new = next(f for f in beside if f.folio_no.endswith("elsewhere"))
            assert new.held_via == "external" and folio_key(new.folio_no) == folio_key(folio.folio_no)
            assert units(folio) == before and units(new) == units_before(date(2026, 1, 1))
            assert import_cas(db, st, owner, members).transactions_added == 0  # found again by its folio key
            # the same fund bought under the firm's own ARN is left to the registrar feed
            arn = db.scalar(select(Arn).where(Arn.firm_id == owner.firm_id).limit(1))
            assert arn is not None
            if arn:
                held = set(db.scalars(select(Transaction.scheme_id).where(Transaction.folio_id == folio.id))) | {direct.id}
                other = db.scalar(select(Scheme).where(Scheme.amc_id == folio.amc_id, Scheme.isin.is_not(None), Scheme.id.not_in(held)).limit(1))
                st["folios"][0]["schemes"][0].update(advisor=arn.code, isin=other.isin)
                r = import_cas(db, st, owner, members)
                assert r.already_with_agent == 1 and r.transactions_added == 0
        finally:
            db.rollback()


def test_a_hand_entry_matches_folios_by_their_key(investor):
    me = investor.get("/api/auth/me").json()["client_id"]
    with SessionLocal() as db:
        _, folio, held, direct = registrar_folio(db, investor)
        number = folio.folio_no.split("/")[0]
    body = {"client_id": me, "platform": "Direct with fund house", "units": 10, "invested": 1000, "purchase_date": "2024-01-15"}
    # the firm keeps this fund in that folio: a hand entry would count it twice
    r = investor.post("/api/wealth/external-holdings", json={**body, "scheme_id": held.id, "folio_no": f" {number} / 12"})
    assert r.status_code == 409, r.text
    # a Direct plan in the same folio goes beside it, and a second entry finds that folio again
    r = investor.post("/api/wealth/external-holdings", json={**body, "scheme_id": direct.id, "folio_no": f"{number} / 12"})
    assert r.status_code == 201, r.text
    folio_id = r.json()["folio_id"]
    try:
        again = investor.post("/api/wealth/external-holdings", json={**body, "scheme_id": direct.id, "folio_no": number})
        assert again.status_code == 201 and again.json()["folio_id"] == folio_id
        with SessionLocal() as db:
            made_folio = db.get(Folio, folio_id)
            assert made_folio.held_via == "external" and folio_key(made_folio.folio_no) == folio_key(number)
    finally:
        assert investor.delete(f"/api/wealth/external-folios/{folio_id}").status_code == 204


def test_repeat_summary_statements_move_one_lot(partner, made, two_schemes):
    cid, pan = made["client"]()
    isin = two_schemes[1].isin
    first = statement(pan, "9200001", isin, date(2025, 1, 1), date(2025, 6, 30), kind="SUMMARY")
    second = statement(pan, "9200001", isin, date(2025, 1, 1), date(2025, 12, 31), kind="SUMMARY")
    for st in (first, second):
        st["folios"][0]["schemes"][0]["transactions"] = []
    a, b, c = load(cid, first, second, first)
    assert a["transactions_added"] == 1 and b["balances_updated"] == 1 and c["duplicates"] == 1
    assert holdings(partner, cid)[0][1] == float(units_before(date(2026, 1, 1)))
    # a detailed statement covering the summary's date replaces the summary lot with the real history
    d = load(cid, statement(pan, "9200001", isin, date(2025, 1, 1), date(2025, 12, 31)))[0]
    assert d["replaced_lots"] == 1 and d["transactions_added"] == len(YEAR) + 1
    assert holdings(partner, cid)[0][1] == float(units_before(date(2026, 1, 1)))


def mfc_pdf(pan: str, folio: str, isin: str, start: str, end: str, opening: str, rows: list[str], close: str) -> bytes:
    return text_pdf([
        "Consolidated Account Statement", f"( From Date : {start} To Date : {end} )", f"PAN: {pan}", "PYTEST CAS",
        "MFCentralDetailCAS_v1.2", "SoA Holdings Demat Holdings", "Pytest Mutual Fund", f"FOLIO NO: {folio}",
        f"Pytest Fund - Growth (Advisor: DIRECT) ISIN: {isin}", f"Opening Unit Balance: {opening}", *rows,
        f"Closing Unit Balance: {close} Nav as on 27-NOV-2026: INR 200.000 Valuation on {end} : INR 1,000.00",
    ])


def wait_job(client, job_id: int, timeout: float = 30) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        j = client.get(f"/api/wealth/cas/jobs/{job_id}").json()
        if j["done"]:
            return j
        time.sleep(0.2)
    raise AssertionError("the cas.parse job did not finish")


def upload(client, made, client_id: int, pdf: bytes, password: str = "") -> dict:
    r = client.post("/api/wealth/cas", data={"client_id": client_id, "password": password}, files={"file": ("cas.pdf", pdf, "application/pdf")})
    assert r.status_code == 202, r.text
    made["files"].append(r.json()["file_id"])
    made["jobs"].append(r.json()["job_id"])
    return r.json()


def test_uploaded_statements_are_parsed_in_a_job_and_overlap_safely(partner, investor, made, two_schemes):
    cid, pan = made["client"]()
    isin = two_schemes[0].isin
    oct_nov = mfc_pdf(pan, "9300001", isin, "01-Oct-2026", "15-Nov-2026", "100.000", [
        "06-OCT-2026 SIP Purchase - Instalment 1/60 5,000.00 25.000 200.00 125.000",
        "06-NOV-2026 SIP Purchase - Instalment 2/60 5,000.00 24.000 208.33 149.000"], "149.000")
    nov = mfc_pdf(pan, "9300001", isin, "01-Nov-2026", "30-Nov-2026", "125.000", [
        "06-NOV-2026 SIP Purchase - Instalment 2/60 5,000.00 24.000 208.33 149.000",
        "20-NOV-2026 Redemption 2,000.00 (10.000) 200.00 139.000"], "139.000")
    first = upload(partner, made, cid, oct_nov, password="not-needed")
    j1 = wait_job(partner, first["job_id"])
    assert j1["status"] == "succeeded", j1
    assert j1["result"]["statement"] == "MFCENTRAL" and j1["result"]["transactions_added"] == 3  # opening lot + 2 SIPs
    j2 = wait_job(partner, upload(partner, made, cid, nov)["job_id"])
    assert j2["result"]["transactions_added"] == 1 and j2["result"]["duplicates"] == 1 and j2["result"]["opening_lots"] == 0
    again = upload(partner, made, cid, nov)
    assert again["same_file_as_before"]
    assert wait_job(partner, again["job_id"])["result"]["transactions_added"] == 0
    assert holdings(partner, cid)[0][1] == 139.0
    with SessionLocal() as db:
        job = db.get(Job, first["job_id"])
        assert "password" not in job.payload  # wiped once the job ended
        kept = db.get(StoredFile, first["file_id"])
        assert kept.kind == "cas_pdf" and kept.client_id == cid
        assert timedelta(days=89) < kept.retention_until - kept.created_at < timedelta(days=91)
    # another family's investor cannot see the job
    assert investor.get(f"/api/wealth/cas/jobs/{first['job_id']}").status_code == 404


def test_a_malformed_pdf_fails_the_job_kindly_and_the_api_keeps_answering(partner, made):
    cid, _ = made["client"]()
    started = time.monotonic()
    r = upload(partner, made, cid, b"%PDF-1.7\n" + bytes(range(256)) * 64, password="secret")
    j = wait_job(partner, r["job_id"])
    assert j["status"] == "dead" and j["done"] and "could not be opened as a PDF" in j["error"]
    assert "Traceback" not in j["error"]
    assert partner.get("/api/health/live").status_code == 200
    assert time.monotonic() - started < 30
    with SessionLocal() as db:
        assert "password" not in db.get(Job, r["job_id"]).payload


def test_an_inline_job_is_retried_and_a_stranded_one_restarted(partner, made, two_schemes, monkeypatch):
    from app.jobs import enqueue, queue
    from app.jobs.handlers import cas as cas_handler

    monkeypatch.setattr(queue, "backoff_seconds", lambda attempt: 0.1)
    real, calls = cas_handler.import_cas, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the database went away")
        return real(*args, **kwargs)

    monkeypatch.setattr(cas_handler, "import_cas", flaky)
    cid, pan = made["client"]()
    pdf = mfc_pdf(pan, "9400001", two_schemes[0].isin, "01-Oct-2026", "15-Nov-2026", "0.000", [
        "06-OCT-2026 SIP Purchase - Instalment 1/60 5,000.00 25.000 200.00 25.000"], "25.000")
    j = wait_job(partner, upload(partner, made, cid, pdf)["job_id"])
    assert j["status"] == "succeeded" and len(calls) == 2
    # a job whose runner went away (the API restarted) is started again by the next poll
    monkeypatch.setattr(cas_handler, "import_cas", real)
    with SessionLocal() as db:
        file_id = db.get(Job, j["id"]).payload["file_id"]
        job = enqueue(db, cas_handler.KIND, {"file_id": file_id, "client_id": cid, "user_id": None, "password": ""},
                      firm_id=db.get(Client, cid).firm_id, run_after=datetime.now(UTC) - timedelta(minutes=1))
        db.commit()
        made["jobs"].append(job.id)
    again = wait_job(partner, job.id)
    assert again["status"] == "succeeded" and again["result"]["transactions_added"] == 0


def test_the_child_process_is_time_limited():
    with pytest.raises(CasReadError, match="took too long"):
        parse_in_subprocess(text_pdf(["hello"]), "", CasSettings(cas_parse_timeout_seconds=0.001))
    with pytest.raises(CasReadError, match="could not be read as a consolidated account statement"):
        parse_in_subprocess(text_pdf(["Not a statement at all"]), "")


# ---------------------------------------------------------------- hand entries and statements are not counted twice


def hand_entry(client, cid: int, scheme_id: int, day: str, units: int = 15, folio_no: str | None = None):
    return client.post("/api/wealth/external-holdings", json={
        "client_id": cid, "scheme_id": scheme_id, "platform": "Groww", "folio_no": folio_no, "units": units,
        "invested": units * 100, "purchase_date": day})


def test_a_statement_replaces_or_takes_in_what_was_entered_by_hand(partner, made, two_schemes):
    scheme = two_schemes[0]
    full = statement  # the year of SIPs: 100 units held on 1 Jan 2025
    expected = float(units_before(date(2026, 1, 1)))
    # entered without a folio number, dated inside the statement's year: the statement's rows replace it
    inside, pan1 = made["client"]()
    assert hand_entry(partner, inside, scheme.id, "2025-03-01").status_code == 201
    (r,) = load(inside, full(pan1, "9500001", scheme.isin, date(2025, 1, 1), date(2025, 12, 31)))
    assert r["hand_entries_replaced"] == 1 and r["hand_entries_moved"] == 0
    assert any("entered by hand" in w and "replaced" in w for w in r["warnings"])
    assert [h[:2] for h in holdings(partner, inside)] == [(scheme.id, expected)]
    # dated before the statement, which opens with units already held: it moves into the statement's folio
    # and stands in for part of the opening balance
    before, pan2 = made["client"]()
    assert hand_entry(partner, before, scheme.id, "2024-01-15").status_code == 201
    (r,) = load(before, full(pan2, "9500002", scheme.isin, date(2025, 1, 1), date(2025, 12, 31)))
    assert r["hand_entries_moved"] == 1 and r["hand_entries_replaced"] == 0
    assert [h[:2] for h in holdings(partner, before)] == [(scheme.id, expected)]
    with SessionLocal() as db:
        moved = db.scalar(select(Transaction).where(Transaction.client_id == before, Transaction.source == "manual"))
        assert db.get(Folio, moved.folio_id).folio_no == "9500002" and moved.rta_status is None
    # the same with the real folio number: the hand entry sits in the statement's folio and is replaced
    same, pan3 = made["client"]()
    assert hand_entry(partner, same, scheme.id, "2025-02-01", folio_no="9500003").status_code == 201
    (r,) = load(same, full(pan3, "9500003", scheme.isin, date(2025, 1, 1), date(2025, 12, 31)))
    assert r["hand_entries_replaced"] == 1 and not any("closes with" in w for w in r["warnings"])
    assert [h[:2] for h in holdings(partner, same)] == [(scheme.id, expected)]


def test_a_hand_entry_after_a_statement_is_refused_where_it_would_count_twice(partner, made, two_schemes):
    scheme = two_schemes[0]
    cid, pan = made["client"]()
    load(cid, statement(pan, "9510001", scheme.isin, date(2025, 1, 1), date(2025, 12, 31)))
    r = hand_entry(partner, cid, scheme.id, "2025-03-01")
    assert r.status_code == 409 and "9510001" in r.json()["detail"]
    r = hand_entry(partner, cid, scheme.id, "2025-03-01", folio_no="9510001")
    assert r.status_code == 409 and "statement that covers this date" in r.json()["detail"]
    assert "newer" not in r.json()["detail"]  # an older purchase needs an older statement, not a newer one
    # a purchase after the statement's last day is new, and goes in the statement's folio
    r = hand_entry(partner, cid, scheme.id, "2026-01-20", folio_no="9510001")
    assert r.status_code == 201, r.text
    assert [h[:2] for h in holdings(partner, cid)] == [(scheme.id, float(units_before(date(2026, 1, 1))) + 15)]


def test_a_statement_naming_the_firms_arn_is_held_elsewhere_when_the_uploader_is_not_trusted(made, two_schemes):
    from app.models import Arn

    cid, pan = made["client"]()
    with SessionLocal() as db:
        client = db.get(Client, cid)
        arn = db.scalar(select(Arn).where(Arn.firm_id == client.firm_id).limit(1))
        st = statement(pan, "9520001", two_schemes[1].isin, date(2025, 1, 1), date(2025, 12, 31))
        st["folios"][0]["schemes"][0]["advisor"] = arn.code
        try:
            r = import_cas(db, st, client, [client], trust_firm_arn=False)  # an investor's own upload
            folio = db.scalar(select(Folio).where(Folio.client_id == cid))
            assert (folio.held_via, folio.arn_id, folio.broker_code) == ("external", None, arn.code.upper())
            assert any(arn.code in w and "held elsewhere" in w for w in r.warnings)
        finally:
            db.rollback()
        try:
            import_cas(db, st, client, [client])  # an office upload, or the MF Central fetch
            folio = db.scalar(select(Folio).where(Folio.client_id == cid))
            assert (folio.held_via, folio.arn_id) == ("agent", arn.id)
        finally:
            db.rollback()


def test_an_uploaded_statement_naming_the_firms_arn_is_trusted_only_from_the_office(partner, investor, made, two_schemes):
    """POST /wealth/cas: an investor's own upload naming the firm's ARN is filed as held elsewhere, with a warning
    (a PDF proves nothing about who sold the fund); the same statement uploaded by the office is the firm's."""
    from app.models import Arn
    from app.services.cas_import import FIRM_ARN_PLATFORM

    me = investor.get("/api/auth/me").json()["client_id"]
    isin = two_schemes[1].isin
    with SessionLocal() as db:
        mine = db.get(Client, me)
        arn = db.scalar(select(Arn).where(Arn.firm_id == mine.firm_id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))
        my_pan = mine.pan or random_pan()

    def pdf(pan: str, folio: str) -> bytes:
        return mfc_pdf(pan, folio, isin, "01-Oct-2026", "15-Nov-2026", "0.000", [
            "06-OCT-2026 SIP Purchase - Instalment 1/60 5,000.00 25.000 200.00 25.000"], "25.000",
        ).replace(b"Advisor: DIRECT", f"Advisor: {arn.code}".encode())

    def folio_of(client_id: int, number: str) -> Folio:
        with SessionLocal() as db:
            return db.scalar(select(Folio).where(Folio.client_id == client_id, Folio.folio_no == number))

    try:
        j = wait_job(investor, upload(investor, made, me, pdf(my_pan, "9530001"))["job_id"])
        assert j["status"] == "succeeded", j
        held = folio_of(me, "9530001")
        assert (held.held_via, held.arn_id, held.platform) == ("external", None, FIRM_ARN_PLATFORM)
        assert any(arn.code in w and "held elsewhere" in w for w in j["result"]["warnings"])
    finally:  # the demo investor's data is left as it was
        with SessionLocal() as db:
            ids = list(db.scalars(select(Folio.id).where(Folio.client_id == me, Folio.folio_no == "9530001")))
            if ids:
                db.execute(delete(Transaction).where(Transaction.folio_id.in_(ids)))
                db.execute(delete(Folio).where(Folio.id.in_(ids)))
                db.commit()
    cid, pan = made["client"]()
    j = wait_job(partner, upload(partner, made, cid, pdf(pan, "9530002"))["job_id"])
    assert j["status"] == "succeeded", j
    office = folio_of(cid, "9530002")
    assert (office.held_via, office.arn_id, office.platform) == ("agent", arn.id, None)
