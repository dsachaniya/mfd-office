"""Compliance and data-quality reports (app/services/compliance.py, /api/compliance).

A made-up firm of its own is built inside one database transaction that is rolled back at the end,
so nothing made here is committed and the demo firm's data cannot leak into the expected lists.
Each client is built to break exactly the rules its name says (and no others); each report must
return exactly those clients, the CSV export must carry the same rows, and the demo firm must see
none of them."""

from __future__ import annotations

import csv
import io
import secrets
import string
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import deps
from app.config import settings
from app.db import engine, get_db
from app.main import app
from app.model_parts.compliance import FolioDetail, RegistrarBalance
from app.model_parts.hierarchy import AccessRole, TeamProfile
from app.model_parts.investor_master import FolioNominee
from app.model_parts.rta_intake import RtaUploadFile
from app.models import Amc, Arn, Client, Firm, Folio, RtaUpload, Scheme, Transaction, User
from app.services import compliance as svc

TODAY = date.today()


def years_ago(n: int, plus_days: int = 0) -> date:
    return svc.add_years(TODAY, -n) + timedelta(days=plus_days)


class World:
    def __init__(self, db: Session):
        self.db = db
        self.tag = tag = secrets.token_hex(3)
        self.firm = Firm(name=f"Compliance Test {tag}")
        db.add(self.firm)
        db.flush()
        fid = self.firm.id
        # ARN 1 expired, its EUIN runs out in 10 days; ARN 2 valid with no EUIN; ARN 3 valid, EUIN valid
        self.arn1 = Arn(firm_id=fid, code=f"ARN-C{tag}1", holder_name="Old Code", euin=f"E{tag}1",
                        valid_till=TODAY - timedelta(days=5), euin_valid_till=TODAY + timedelta(days=10), is_primary=True)
        self.arn2 = Arn(firm_id=fid, code=f"ARN-C{tag}2", holder_name="Good Code", valid_till=TODAY + timedelta(days=400))
        self.arn3 = Arn(firm_id=fid, code=f"ARN-C{tag}3", holder_name="Good Euin", euin=f"E{tag}3",
                        valid_till=TODAY + timedelta(days=400), euin_valid_till=TODAY + timedelta(days=400))
        db.add_all([self.arn1, self.arn2, self.arn3])
        self.partner = User(firm_id=fid, email=f"compliance-{tag}@test.invalid", name="Partner", password_hash="x",
                            role="partner")
        db.add(self.partner)
        self.amc = Amc(name=f"Compliance Test Mutual Fund {tag}")
        # a fund house whose registrar investor master was never loaded: nominees there are not known
        self.amc_unloaded = Amc(name=f"Compliance Test Unloaded Fund {tag}")
        db.add_all([self.amc, self.amc_unloaded])
        db.flush()
        self.scheme = Scheme(amfi_code=980_000_000 + secrets.randbelow(9_000_000), amc_id=self.amc.id,
                             name=f"Compliance Test {tag} Equity - Regular Growth", category="Equity", nav=Decimal(10),
                             nav_date=TODAY)
        db.add(self.scheme)
        db.flush()
        self.n = 0
        self.c: dict[str, Client] = {}
        self.f: dict[str, Folio] = {}

    def client(self, key: str, *, name: str | None = None, pan: str | None = "auto", kyc: str = "verified",
               dob: date | None = date(1980, 1, 1), tax: str = "Individual", arn: Arn | None = None, **kw) -> Client:
        self.n += 1
        if pan == "auto":
            letters = [secrets.choice(string.ascii_uppercase) for _ in range(5)]
            letters[3] = "P"  # a person's PAN
            pan = "".join(letters) + f"{self.n:04d}Z"
        c = Client(firm_id=self.firm.id, name=name or f"{key.replace('_', ' ').title()} {self.tag}", pan=pan, kyc_status=kyc,
                   dob=dob, tax_status=tax, arn_id=(arn or self.arn3).id, email=kw.pop("email", f"{key}-{self.tag}@test.invalid"),
                   mobile=kw.pop("mobile", f"98{self.n:08d}"), **kw)
        self.db.add(c)
        self.db.flush()
        self.c[key] = c
        return c

    def folio(self, key: str, client: Client, *, nominee: bool = True, held_via: str = "agent", arn: Arn | None = None,
              amc: Amc | None = None, **detail) -> Folio:
        f = Folio(client_id=client.id, amc_id=(amc or self.amc).id, arn_id=(arn or self.arn3).id,
                  folio_no=f"{self.tag}{len(self.f)}/1", held_via=held_via)
        self.db.add(f)
        self.db.flush()
        if nominee:
            self.db.add(FolioNominee(firm_id=self.firm.id, client_id=client.id, folio_id=f.id, folio_no=f.folio_no, position=1,
                                     name="Nominee", source="rta"))
        if detail:
            svc.record_folio_details(self.db, self.firm.id, client.id, f.folio_no, folio_id=f.id, **detail)
        self.f[key] = f
        return f

    def txn(self, folio: Folio, kind: str = "purchase", units: str = "100", euin: str | None = "E1", **kw) -> Transaction:
        self.n += 1
        t = Transaction(firm_id=self.firm.id, client_id=folio.client_id, folio_id=folio.id, scheme_id=self.scheme.id,
                        date=kw.pop("when", TODAY - timedelta(days=60)), type=kind, amount=Decimal(units) * 10,
                        units=Decimal(units), nav=Decimal(10), source=kw.pop("source", "rta"), rta_ref=f"CT-{self.tag}-{self.n}", euin=euin,
                        rta_status=kw.pop("status", "ok"), **kw)
        self.db.add(t)
        self.db.flush()
        return t

    def balances(self, rows: list[tuple[Folio, float, date]], *, recorded: bool = False, padding: int = 0) -> int:
        """An unit-balance (AUM) upload whose reconciliation names these holdings. `recorded`: the
        pipeline also wrote them to registrar_balances (as it does once wired); `padding` adds rows
        with no folio, to make a list as long as the pipeline's cap."""
        up = RtaUpload(firm_id=self.firm.id, rta="CAMS", file_type="aum", filename=f"aum-{self.tag}.xls")
        self.db.add(up)
        self.db.flush()
        recon = [{"client_id": f.client_id, "folio_id": f.id, "folio_no": f.folio_no, "scheme_id": self.scheme.id,
                  "as_on": day.isoformat(), "file_units": units, "our_units": None, "difference": None, "status": "mismatch"}
                 for f, units, day in rows]
        recon += [{"folio_id": None, "scheme_id": None, "file_units": 1.0, "status": "match"}] * padding
        self.db.add(RtaUploadFile(upload_id=up.id, firm_id=self.firm.id, feed_kind="cams_aum", result={"reconciliation": recon}))
        self.db.flush()
        if recorded:
            svc.record_registrar_balances(self.db, self.firm.id, up.id, recon)
        return up.id


@pytest.fixture
def world():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    w = World(session)

    def override_db():
        yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[deps.current_user] = lambda: w.partner
    build(w)
    w.http = TestClient(app)
    yield w
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(deps.current_user, None)
    session.close()
    outer.rollback()
    connection.close()


def build(w: World) -> None:
    db = w.db
    clean = w.client("clean")
    f_clean = w.folio("clean", clean, pan=clean.pan, email=clean.email.upper(), mobile=f"+91 {clean.mobile}", as_on=TODAY)
    w.txn(f_clean, euin="E123456")
    w.txn(f_clean, "sip", "10", euin="E123456")

    w.client("no_pan", pan=None)
    w.folio("no_pan", w.c["no_pan"], nominee=False, nomination="registered")  # registered on the registrar's record
    w.client("bad_pan", pan="ABC123")

    kyc = w.client("kyc_pending", kyc="pending")
    w.folio("kyc_pending", kyc, nominee=False, nomination="opted_out", pan=kyc.pan, email=f"other-{w.tag}@test.invalid",
            mobile=f"0{kyc.mobile}")  # mobile the same number written another way; email differs

    guardian = clean
    w.client("minor_soon", pan=None, kyc="pending", dob=years_ago(18, 30), tax="Minor", guardian_client_id=guardian.id)
    w.folio("minor_soon", w.c["minor_soon"], nominee=False)  # minors cannot nominate; guardian's PAN covers the folio
    w.client("minor_past", dob=years_ago(19), tax="Minor")
    w.client("minor_young", pan=None, kyc="pending", dob=years_ago(10), tax="Minor", guardian_client_id=guardian.id)
    w.client("minor_no_dob", dob=None, tax="Minor")

    nn = w.client("no_nominee")
    f_nn = w.folio("no_nominee", nn, nominee=False)
    w.f["no_euin_txn"] = f_nn
    w.no_euin = [w.txn(f_nn, euin=None, when=TODAY - timedelta(days=10)), w.txn(f_nn, "sip", "5", euin=" ", when=TODAY - timedelta(days=400))]
    w.txn(f_nn, "purchase", "50", euin=None, raw_type="OPEN")  # an opening balance
    w.txn(f_nn, "redemption", "5", euin=None)  # not a purchase
    w.txn(f_nn, "purchase", "7", euin=None, status="reversed")  # reversed

    huf = w.client("huf", tax="HUF")
    w.folio("huf", huf, nominee=False)
    # tax statuses investor_master keeps verbatim: none of them can nominate
    for key, tax in (("bank", "Bank"), ("tax_code_06", "06"), ("aop_boi", "Aop/Boi"), ("non_individual", "Non Individual")):
        w.folio(key, w.client(key, tax=tax), nominee=False)
    w.folio("company_pan", w.client("company_pan", pan="ABCCD1234E"), nominee=False)  # 'Individual' by default, a company's PAN
    nri = w.client("nri", tax="NRI")
    w.folio("nri", nri, nominee=False, amc=w.amc_unloaded)  # an NRI can nominate, but this registrar's master is not loaded
    # stand-in rows that never carry an EUIN: a CAS import, a CAS balance lot, a hand entry, a registrar BAL row
    w.txn(f_nn, euin=None, source="cas")
    w.txn(f_nn, euin=None, source="cas", raw_type="BAL")
    w.txn(f_nn, euin=None, source="manual")
    w.txn(f_nn, euin=None, raw_type="BAL")
    ext = w.client("external_only")
    w.folio("external_only", ext, nominee=False, held_via="external")
    w.txn(w.f["external_only"], euin=None)  # bought elsewhere: no EUIN expected

    w.client("dup_name_a", name=f"Rahul Mehta {w.tag}", dob=date(1985, 5, 5))
    w.client("dup_name_b", name=f"Mr. Rahul  MEHTA {w.tag}", dob=date(1985, 5, 5), pan=None)
    w.client("dup_pan_a", pan="PQRPT1234K")
    w.client("dup_pan_b", pan="pqrpt1234k")
    w.client("same_name_a", name=f"Priya Shah {w.tag}", dob=date(1990, 2, 2))
    w.client("same_name_b", name=f"Priya Shah {w.tag}", dob=date(1990, 2, 2))  # its own PAN: a different person

    fp = w.client("folio_no_pan")
    w.folio("folio_no_pan", fp, email=fp.email, as_on=TODAY)  # registrar sent the folio without a PAN
    # minors' folios as the registrar files them: no first-holder PAN, the guardian's PAN in its own field
    kid = w.client("minor_folio", pan=None, kyc="pending", dob=years_ago(8), tax="Minor")
    w.folio("minor_folio", kid, nominee=False, guardian_pan=guardian.pan, as_on=TODAY)
    kid2 = w.client("minor_folio_linked", pan=None, kyc="pending", dob=years_ago(9), tax="Minor", guardian_client_id=guardian.id)
    w.folio("minor_folio_linked", kid2, nominee=False, mobile=kid2.mobile, as_on=TODAY)

    units = w.client("units")
    f_units = w.folio("units", units)
    w.txn(f_units, "purchase", "100", euin="E1", when=TODAY - timedelta(days=90))
    w.txn(f_clean, "purchase", "0.0005", euin="E1", when=TODAY - timedelta(days=2))  # within tolerance of the file
    w.units_upload = w.balances([(f_units, 90.0, TODAY - timedelta(days=30)), (f_clean, 50.0, TODAY - timedelta(days=30))])
    w.balances([(f_clean, 110.0, TODAY - timedelta(days=1))])  # later report: clean matches (100 + 10 units)

    # holdings the pipeline wrote to registrar_balances (uncapped)
    big = w.client("units_recorded")
    f_big = w.folio("units_recorded", big)
    w.txn(f_big, "purchase", "100", euin="E1", when=TODAY - timedelta(days=90))
    w.txn(f_big, "redemption", "20", euin="E1", when=TODAY - timedelta(days=10))
    fixed = w.client("units_fixed")
    f_fixed = w.folio("units_fixed", fixed)
    w.txn(f_fixed, "purchase", "40", euin="E1", when=TODAY - timedelta(days=90))
    w.recorded_upload = w.balances([(f_big, 75.0, TODAY - timedelta(days=5)), (f_fixed, 30.0, TODAY - timedelta(days=60))],
                                   recorded=True)
    w.balances([(f_fixed, 40.0, TODAY - timedelta(days=3))], recorded=True)  # a newer file matched: nothing to fix
    w.balances([(f_fixed, 10.0, TODAY - timedelta(days=80))], recorded=True)  # an older file read later changes nothing
    w.balances([(f_fixed, 999.0, TODAY)])  # an old capped list never overrides a recorded balance

    old = w.client("old_arn_client", arn=w.arn1, kyc="pending")
    w.folio("old_arn", old, arn=w.arn1)

    erased = w.client("erased", pan=None, kyc="pending")
    erased.name = f"Erased investor {erased.id}"
    w.folio("erased", erased, nominee=False)
    db.flush()


EXPECTED = {
    "pan_missing": {"no_pan", "bad_pan", "dup_name_b"},
    "kyc_not_validated": {"kyc_pending", "old_arn_client"},  # minors' KYC is the guardian's  # minors under 18 and the erased record left out
    # not the minors, the HUF, bank, '06', AOP, non-individual, company PAN, the external folio, the registered or opted-out
    # ones, nor the NRI at a fund house whose investor master was never loaded
    "nominee_missing": {"no_nominee"},
    "contact_mismatch": {"kyc_pending"},
    "minors_near_majority": {"minor_soon", "minor_past", "minor_no_dob"},
    "txn_without_euin": {"no_nominee"},
    "duplicates": {"dup_name_a", "dup_name_b", "dup_pan_a", "dup_pan_b"},
    "folios_without_pan": {"no_pan", "folio_no_pan"},
    "unit_mismatch": {"units", "units_recorded"},
}


def keys_of(w: World, rows: list[dict]) -> set[str]:
    names = {c.id: k for k, c in w.c.items()}
    return {names[r["client_id"]] for r in rows}


def ctx(w: World, **kw) -> svc.Ctx:
    return svc.Ctx(w.firm.id, today=TODAY, **kw)


@pytest.mark.parametrize("key", sorted(EXPECTED))
def test_each_report_lists_exactly_the_clients_that_break_it(world, key):
    rows = svc.run(world.db, key, ctx(world))
    assert keys_of(world, rows) == EXPECTED[key]


def test_transactions_without_euin_are_the_live_purchases_only(world):
    rows = svc.run(world.db, "txn_without_euin", ctx(world))
    assert {r["transaction_id"] for r in rows} == {t.id for t in world.no_euin}
    assert [r["date"] for r in rows] == sorted((r["date"] for r in rows), reverse=True)
    since = svc.run(world.db, "txn_without_euin", ctx(world, since=TODAY - timedelta(days=30)))
    assert {r["transaction_id"] for r in since} == {world.no_euin[0].id}


def test_contact_mismatch_names_the_email_only(world):
    rows = svc.run(world.db, "contact_mismatch", ctx(world))
    assert [(r["field"], r["on_client"]) for r in rows] == [("Email", world.c["kyc_pending"].email)]


def test_minor_statuses(world):
    rows = {r["client_id"]: r for r in svc.run(world.db, "minors_near_majority", ctx(world))}
    soon = rows[world.c["minor_soon"].id]
    left = (svc.add_years(world.c["minor_soon"].dob, 18) - TODAY).days
    assert soon["status"] == f"Turns 18 in {left} days" and soon["days_left"] == left
    assert rows[world.c["minor_soon"].id]["guardian"] == world.c["clean"].name
    assert rows[world.c["minor_past"].id]["status"] == "Turned 18; still recorded as a minor"
    assert rows[world.c["minor_no_dob"].id]["turns_18"] is None
    shorter = svc.run(world.db, "minors_near_majority", ctx(world, days=20))
    assert world.c["minor_soon"].id not in {r["client_id"] for r in shorter}


def test_arn_and_euin_expiry(world):
    rows = svc.run(world.db, "arn_expired", ctx(world))
    got = {(r["arn"], r["what"]): r["status"] for r in rows}
    assert got == {(world.arn1.code, "ARN"): "Expired 5 days ago", (world.arn1.code, "EUIN"): "Expires in 10 days"}
    assert {(r["arn"], r["what"]) for r in svc.run(world.db, "arn_expired", ctx(world, days=5))} == {(world.arn1.code, "ARN")}
    assert next(r for r in rows if r["what"] == "ARN")["clients"] == 1


def test_duplicate_groups(world):
    rows = svc.run(world.db, "duplicates", ctx(world))
    groups: dict[int, set[str]] = {}
    for r in rows:
        groups.setdefault(r["group"], set()).add(r["client_id"])
    c = world.c
    assert sorted(groups.values(), key=min) == sorted([{c["dup_name_a"].id, c["dup_name_b"].id},
                                                      {c["dup_pan_a"].id, c["dup_pan_b"].id}], key=min)
    assert {r["match"] for r in rows} == {"Same name and date of birth", "Same PAN"}


def test_unit_mismatch_uses_the_latest_registrar_balance(world):
    rows = {r["client_id"]: r for r in svc.run(world.db, "unit_mismatch", ctx(world))}
    legacy = rows[world.c["units"].id]
    assert (legacy["file_units"], legacy["our_units"], legacy["difference"]) == (90.0, 100.0, 10.0)
    assert legacy["upload_id"] == world.units_upload
    recorded = rows[world.c["units_recorded"].id]
    assert (recorded["file_units"], recorded["our_units"], recorded["difference"]) == (75.0, 80.0, 5.0)
    assert recorded["upload_id"] == world.recorded_upload
    assert svc.count(world.db, "unit_mismatch", ctx(world)) == 2


def test_registrar_balances_keep_the_latest_per_holding(world):
    row = world.db.scalar(select(RegistrarBalance).where(RegistrarBalance.folio_id == world.f["units_fixed"].id))
    assert (row.units, row.as_on) == (Decimal(40), TODAY - timedelta(days=3))


def test_every_holding_of_a_long_file_is_checked(world):
    """More holdings than the pipeline's capped list holds: every one is checked from registrar_balances."""
    from app.services.rta.pipeline import RECON_CAP

    folios = []
    for i in range(RECON_CAP + 5):
        f = Folio(client_id=world.c["units_recorded"].id, amc_id=world.amc.id, arn_id=world.arn3.id,
                  folio_no=f"{world.tag}L{i}", held_via="agent")
        folios.append(f)
    world.db.add_all(folios)
    world.db.flush()
    world.balances([(f, 1.0, TODAY) for f in folios], recorded=True)  # none of them has a transaction: all differ
    got = svc.run(world.db, "unit_mismatch", ctx(world, client_ids=[world.c["units_recorded"].id]))
    assert len(got) == RECON_CAP + 5 + 1


def test_a_capped_old_upload_is_said_on_the_page(world):
    from app.services.rta.pipeline import RECON_CAP

    assert svc.notes(world.db, "unit_mismatch", ctx(world)) == []
    world.balances([], padding=RECON_CAP)
    (note,) = svc.notes(world.db, "unit_mismatch", ctx(world))
    assert "1 registrar file stopped at 1,000 holdings" in note
    world.balances([], padding=RECON_CAP, recorded=True)  # written in full: not said
    assert len(svc.notes(world.db, "unit_mismatch", ctx(world))) == 1
    body = world.http.get("/api/compliance/unit_mismatch").json()
    assert body["notes"] == [note]


def test_nominee_folios_not_checked_are_counted_and_can_be_listed(world):
    (unchecked, left_out) = svc.notes(world.db, "nominee_missing", ctx(world))
    assert unchecked.startswith("1 folio not checked")
    assert left_out.startswith("6 folios left out")  # HUF, bank, 06, AOP, non-individual, company PAN
    wider = svc.run(world.db, "nominee_missing", ctx(world, include_unchecked=True))
    assert keys_of(world, wider) == {"no_nominee", "nri"}
    assert next(r for r in wider if r["client_id"] == world.c["nri"].id)["registrar_checked"] == "No investor master loaded"
    exported = world.http.get("/api/compliance/nominee_missing/export.csv", params={"include_unchecked": "true"})
    assert len(parse_csv(exported.text)) - 1 == 2
    assert len(parse_csv(world.http.get("/api/compliance/nominee_missing/export.csv").text)) - 1 == 1


def test_who_can_nominate():
    def c(tax, pan=None):
        return Client(tax_status=tax, pan=pan)
    assert all(svc.can_nominate(c(t)) for t in ("Individual", "NRI", "Sole proprietor", "Resident Individual", "Nri - Repatriable"))
    assert not any(svc.can_nominate(c(t)) for t in ("HUF", "Company", "Trust", "Bank", "Fii", "06", "Government Body",
                                                   "Aop/Boi", "Non Individual", "Minor", "Partnership"))
    assert svc.can_nominate(c(None, "ABCPD1234E")) and svc.can_nominate(c(None)) and svc.can_nominate(c("NRI", "ABCPD1234E"))
    assert not svc.can_nominate(c(None, "ABCHD1234E"))
    assert not svc.can_nominate(c("Individual", "ABCCD1234E"))  # the PAN says a company, whatever the tax status


def test_euin_report_reads_registrar_rows_only(world):
    rows = svc.run(world.db, "txn_without_euin", ctx(world))
    assert {r["source"] for r in rows} == {"rta"}
    assert svc.count(world.db, "txn_without_euin", ctx(world)) == len(rows) == 2
    limited = svc.run(world.db, "txn_without_euin", ctx(world, limit=1))
    assert len(limited) == 1


def test_a_role_without_reports_rights_is_refused(world):
    role = AccessRole(firm_id=world.firm.id, name=f"Viewer {world.tag}", perms={"reports": ["view"]})
    world.db.add(role)
    staff = User(firm_id=world.firm.id, email=f"compliance-staff-{world.tag}@test.invalid", name="Staff", password_hash="x",
                 role="staff")
    world.db.add(staff)
    world.db.flush()
    world.db.add(TeamProfile(user_id=staff.id, firm_id=world.firm.id, access_role_id=role.id))
    world.db.flush()
    app.dependency_overrides[deps.current_user] = lambda: staff
    try:
        assert world.http.get("/api/compliance/pan_missing").status_code == 200
        assert world.http.get("/api/compliance/pan_missing/export.csv").status_code == 403
        folio = world.f["no_nominee"]
        assert world.http.put(f"/api/compliance/folios/{folio.id}/nomination", json={"status": "opted_out"}).status_code == 403
        role.perms = {}
        world.db.flush()
        assert world.http.get("/api/compliance").status_code == 403
    finally:
        app.dependency_overrides[deps.current_user] = lambda: world.partner


def test_scope_by_client_and_arn(world):
    only = svc.run(world.db, "kyc_not_validated", ctx(world, client_ids=[world.c["kyc_pending"].id]))
    assert keys_of(world, only) == {"kyc_pending"}
    on_old = svc.run(world.db, "kyc_not_validated", ctx(world, arn_id=world.arn1.id))
    assert keys_of(world, on_old) == {"old_arn_client"}
    assert svc.run(world.db, "arn_expired", ctx(world, arn_id=world.arn2.id)) == []


def test_another_firm_sees_none_of_it(world):
    demo = world.db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))
    ours = {c.id for c in world.c.values()}
    for key in svc.REPORTS:
        assert not ours & {r.get("client_id") for r in svc.run(world.db, key, svc.Ctx(demo, today=TODAY))}, key


def parse_csv(text: str) -> list[list[str]]:
    assert text.startswith("﻿")
    return list(csv.reader(io.StringIO(text[1:])))


@pytest.mark.parametrize("key", sorted(svc.REPORTS))
def test_api_rows_and_csv_export_match(world, key):
    got = world.http.get(f"/api/compliance/{key}")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["total"] == len(body["rows"]) and not body["truncated"]
    if key in EXPECTED:
        assert keys_of(world, body["rows"]) == EXPECTED[key]
    exported = world.http.get(f"/api/compliance/{key}/export.csv")
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("text/csv")
    table = parse_csv(exported.text)
    report = svc.REPORTS[key]
    labels = [label for _, label in report.columns]
    assert table[0][:len(labels)] == labels
    assert len(table) - 1 == len(body["rows"])
    for line, row in zip(table[1:], body["rows"]):
        assert line[:len(labels)] == [svc._cell(row.get(k)) for k, _ in report.columns]
        if report.target == "client":
            assert line[-1] == str(row["client_id"])


def test_api_summary_counts(world):
    body = world.http.get("/api/compliance").json()
    counts = {r["key"]: r["count"] for r in body["reports"]}
    assert set(counts) == set(svc.REPORTS)
    for key in EXPECTED:
        assert counts[key] == len(svc.run(world.db, key, ctx(world))), key
    assert counts["pan_missing"] == 3 and counts["arn_expired"] == 2
    scoped = world.http.get("/api/compliance", params={"client_id": world.c["no_pan"].id}).json()
    assert {r["key"]: r["count"] for r in scoped["reports"]}["pan_missing"] == 1


def test_api_refuses_unknown_report_and_other_firms_clients(world):
    assert world.http.get("/api/compliance/nope").status_code == 404
    other = world.db.scalar(select(Client.id).where(Client.firm_id != world.firm.id).limit(1))
    if other is not None:
        assert world.http.get("/api/compliance/pan_missing", params={"client_id": other}).status_code == 404


def test_recording_an_opt_out_clears_the_nominee_row(world):
    folio = world.f["no_nominee"]
    done = world.http.put(f"/api/compliance/folios/{folio.id}/nomination", json={"status": "opted_out", "note": "Form on file"})
    assert done.status_code == 200, done.text
    assert done.json()["nomination"] == "opted_out"
    assert keys_of(world, svc.run(world.db, "nominee_missing", ctx(world))) == set()
    cleared = world.http.put(f"/api/compliance/folios/{folio.id}/nomination", json={"status": None})
    assert cleared.status_code == 200
    assert keys_of(world, svc.run(world.db, "nominee_missing", ctx(world))) == {"no_nominee"}
    assert world.http.put(f"/api/compliance/folios/{folio.id}/nomination", json={"status": "maybe"}).status_code == 422


def test_cannot_record_on_another_firms_folio(world):
    other = world.db.scalar(select(Folio.id).join(Client, Client.id == Folio.client_id)
                            .where(Client.firm_id != world.firm.id).limit(1))
    if other is not None:
        assert world.http.put(f"/api/compliance/folios/{other}/nomination", json={"status": "opted_out"}).status_code == 404


def test_registrar_details_never_blank_a_stored_value(world):
    folio, client = world.f["clean"], world.c["clean"]
    svc.record_folio_details(world.db, world.firm.id, client.id, folio.folio_no, email="", mobile=None, pan=" ")
    row = world.db.scalar(select(FolioDetail).where(FolioDetail.folio_id == folio.id))
    assert (row.pan, row.email) == (client.pan, client.email.upper())
    with pytest.raises(ValueError):
        svc.record_folio_details(world.db, world.firm.id, client.id, folio.folio_no, nomination="unknown")


def test_csv_guards_against_formulas():
    assert svc._cell("=SUM(A1)") == "'=SUM(A1)"
    assert svc._cell(-5.5) == "-5.5"
    assert svc._cell(None) == ""
