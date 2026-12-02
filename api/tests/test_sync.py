"""Fetch a statement with an OTP (mock provider), then import it."""

import pytest


@pytest.fixture
def new_client(partner):
    r = partner.post("/api/clients", json={"name": "Pytest Otp Fetch", "pan": "PYTSY1234Q", "mobile": "9876543210"})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    yield cid
    partner.delete(f"/api/clients/{cid}")


def test_fetch_with_otp_imports_and_repeats_add_nothing(partner, new_client):
    info = partner.get(f"/api/wealth/sync?client_id={new_client}").json()
    assert info["simulated"] and info["has_pan"] and info["suggested"] == ["••••••3210"]

    assert partner.post("/api/wealth/sync", json={"client_id": new_client, "contact": "12345"}).status_code == 400
    s = partner.post("/api/wealth/sync", json={"client_id": new_client, "contact": "+91 98765 43210"}).json()
    assert s["status"] == "otp_sent" and s["sent_to"] == "••••••3210"

    wrong = partner.post(f"/api/wealth/sync/{s['id']}/verify", json={"otp": "000000"})
    assert wrong.status_code == 400
    ok = partner.post(f"/api/wealth/sync/{s['id']}/verify", json={"otp": s["practice_otp"]}).json()
    assert ok["status"] == "done" and ok["result"]["transactions_added"] > 0 and ok["attempts"] == 2
    assert partner.post(f"/api/wealth/sync/{s['id']}/verify", json={"otp": s["practice_otp"]}).status_code == 409

    value = partner.get(f"/api/portfolio/summary?client_id={new_client}&held=all").json()["value"]
    assert value > 0

    again = partner.post("/api/wealth/sync", json={"client_id": new_client, "contact": "9876543210"}).json()
    done = partner.post(f"/api/wealth/sync/{again['id']}/verify", json={"otp": again["practice_otp"]}).json()
    assert done["result"]["transactions_added"] == 0 and done["result"]["duplicates"] > 0
    assert partner.get(f"/api/wealth/sync?client_id={new_client}").json()["last_synced_at"]


def test_fetch_needs_a_pan(partner):
    r = partner.post("/api/clients", json={"name": "Pytest No Pan"})
    cid = r.json()["id"]
    try:
        assert partner.post("/api/wealth/sync", json={"client_id": cid, "contact": "9876543210"}).status_code == 400
    finally:
        partner.delete(f"/api/clients/{cid}")


# ---------------------------------------------------------------- honest fetch (P08)

def test_practice_mode_is_said_before_the_otp_is_sent(partner, new_client):
    info = partner.get(f"/api/wealth/sync?client_id={new_client}").json()
    assert info["practice"] is True
    assert partner.get(f"/api/wealth?client_id={new_client}").json()["otp_fetch"] == "practice"


def test_a_practice_provider_is_switched_off_in_production(partner, investor, new_client, monkeypatch):
    monkeypatch.setenv("ENV", "prod")
    assert partner.get(f"/api/wealth/sync?client_id={new_client}").status_code == 404
    assert partner.post("/api/wealth/sync", json={"client_id": new_client, "contact": "9876543210"}).status_code == 404
    assert partner.post("/api/wealth/sync/1/verify", json={"otp": "123456"}).status_code == 404
    assert partner.get(f"/api/wealth?client_id={new_client}").json()["otp_fetch"] == "off"
    assert investor.get("/api/wealth").json()["otp_fetch"] == "off"
    monkeypatch.setenv("ENV", "staging")
    assert partner.get(f"/api/wealth/sync?client_id={new_client}").status_code == 200


def test_firm_credentials_route_is_a_stub_that_never_pretends(partner, new_client, monkeypatch):
    from app.config import settings
    from app.integrations.portfolio_fetch import FetchNotLive, MfCentralFirmCredentials, fetch_status

    stub = MfCentralFirmCredentials(db=None)
    assert stub.live is False and stub.simulated is False
    with pytest.raises(FetchNotLive):
        stub.start("ABCDE1234F", "9876543210")
    with pytest.raises(FetchNotLive):
        stub.verify("ref", "ABCDE1234F", "123456")
    monkeypatch.setattr(settings, "fetch_mode", "mfcentral_firm")
    assert fetch_status() == "off"
    assert partner.get(f"/api/wealth/sync?client_id={new_client}").status_code == 404
