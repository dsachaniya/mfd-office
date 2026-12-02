from fastapi.testclient import TestClient

from app.main import app


def test_needs_sign_in():
    assert TestClient(app).get("/api/dashboard").status_code == 401
    from app.security import COOKIE

    forged = TestClient(app)
    forged.cookies.set(COOKIE, "not-a-token")
    assert forged.get("/api/dashboard").status_code == 401


def test_me_says_whether_two_step_is_on(partner):
    me = partner.get("/api/auth/me").json()
    assert set(me["two_step"]) == {"on", "required"}


def test_dashboard_and_clients(partner):
    d = partner.get("/api/dashboard").json()
    assert d["aum"] > 0 and d["clients"] > 0 and len(d["history"]) == 13
    clients = partner.get("/api/clients").json()
    assert sum(c["value"] for c in clients) == __import__("pytest").approx(d["aum"], rel=1e-6)
    detail = partner.get(f"/api/clients/{clients[0]['id']}").json()
    assert all("•" in b["account_no"] for b in detail["bank_accounts"])


def test_portfolio_adds_up(partner):
    s = partner.get("/api/portfolio/summary").json()
    rows = partner.get("/api/portfolio/holdings").json()
    assert abs(sum(r["value"] for r in rows) - s["value"]) < 1
    assert partner.get("/api/portfolio/transactions?limit=5").json()[0]["scheme"]
    assert partner.get("/api/schemes/search?q=flexi cap").json()


def test_client_login_sees_only_its_family(partner, investor):
    me = investor.get("/api/auth/me").json()
    assert me["role"] == "client"
    assert investor.get("/api/dashboard").status_code == 403
    assert investor.get("/api/clients").status_code == 403
    mine = {r["client_id"] for r in investor.get("/api/portfolio/holdings").json()}
    family = {m["id"] for m in investor.get(f"/api/clients/{me['client_id']}").json()["family_members"]}
    assert mine and mine <= family
    stranger = next(c["id"] for c in partner.get("/api/clients").json() if c["id"] not in family)
    assert investor.get(f"/api/portfolio/holdings?client_id={stranger}").status_code == 404
    assert investor.get(f"/api/clients/{stranger}").status_code == 404
