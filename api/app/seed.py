"""Demo firm for local development.

  python -m app.seed            # refuses if a firm already exists
  python -m app.seed --reset    # wipes every firm first

Scheme names and NAVs are real (AMFI, mfapi.in). People, folios, transactions,
brokerage, articles and news are invented. If the NAV history cannot be fetched
the seed draws a made-up history and says so.
"""

from __future__ import annotations

import bisect
import math
import random
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from .config import settings
from .db import SessionLocal
from .models import (
    Amc, Arn, Article, BankAccount, Brokerage, Campaign, Client, Family, Firm, Folio, Goal, GoalMapping,
    Mandate, Message, MessageTemplate, NavHistory, News, Order, OtherAsset, RtaUpload, Scheme, Sip,
    Transaction, User,
)
from .security import hash_password
from .services.amfi import load_history, sync_schemes

rng = random.Random(7)
TODAY = date.today()
D = Decimal

PICKS = [
    "Parag Parikh Flexi Cap Fund", "HDFC Flexi Cap Fund", "SBI Large Cap Fund", "Nippon India Small Cap Fund",
    "Kotak Midcap Fund", "ICICI Prudential Large Cap Fund", "Mirae Asset Large Cap Fund", "Axis Midcap Fund",
    "HDFC Mid Cap Fund", "UTI Nifty 50 Index Fund", "SBI Small Cap Fund", "DSP Midcap Fund",
    "Axis ELSS Tax Saver Fund", "Mirae Asset ELSS Tax Saver Fund", "DSP ELSS Tax Saver Fund",
    "HDFC Balanced Advantage Fund", "ICICI Prudential Equity & Debt Fund", "SBI Equity Hybrid Fund",
    "HDFC Liquid Fund", "ICICI Prudential Corporate Bond Fund", "SBI Gilt Fund", "Kotak Low Duration Fund",
    "Aditya Birla Sun Life Savings Fund", "Franklin India Flexi Cap Fund",
]
FIRST = ["Aarav", "Meera", "Rohan", "Kavita", "Sanjay", "Priya", "Vikram", "Anjali", "Nikhil", "Sunita", "Harsh",
         "Deepa", "Manish", "Pooja", "Rajesh", "Neha", "Amit", "Shreya", "Kiran", "Tanvi", "Yash", "Ishita"]
LAST = ["Mehta", "Iyer", "Patel", "Sharma", "Reddy", "Kulkarni", "Banerjee", "Nair", "Agarwal", "Joshi", "Shah",
        "Verma", "Desai", "Chopra"]
CITIES = ["Mumbai", "Pune", "Ahmedabad", "Bengaluru", "Hyderabad", "Kolkata", "Jaipur", "Surat", "Chennai", "Indore"]
BANKS = [("HDFC Bank", "HDFC0000123"), ("State Bank of India", "SBIN0000456"), ("ICICI Bank", "ICIC0000789"),
         ("Axis Bank", "UTIB0000321"), ("Kotak Mahindra Bank", "KKBK0000654")]


def pick_schemes(db) -> list[Scheme]:
    out = []
    for term in PICKS:
        rows = db.scalars(
            select(Scheme).where(
                Scheme.name.ilike(f"{term}%"), Scheme.plan == "Regular", Scheme.option == "Growth",
                Scheme.is_closed_ended.is_(False), Scheme.nav > 0,
            )
        ).all()
        if rows:
            out.append(min(rows, key=lambda s: len(s.name)))
    return out


def made_up_history(scheme: Scheme, since: date) -> list[tuple[date, Decimal]]:
    days = [since + timedelta(n) for n in range((TODAY - since).days + 1) if (since + timedelta(n)).weekday() < 5]
    drift, vol = (0.13, 0.011) if scheme.category == "Equity" else (0.10, 0.007) if scheme.category == "Hybrid" else (0.068, 0.0006)
    level, path = 1.0, []
    for _ in days:
        level *= math.exp(drift / 252 + rng.gauss(0, vol))
        path.append(level)
    scale = float(scheme.nav) / path[-1]
    return [(d, D(str(round(p * scale, 4)))) for d, p in zip(days, path)]


class Navs:
    def __init__(self, rows):
        self.dates = [d for d, _ in rows]
        self.navs = [n for _, n in rows]

    def on(self, d: date) -> tuple[date, Decimal] | None:
        """First trading day on or after d."""
        i = bisect.bisect_left(self.dates, d)
        return (self.dates[i], self.navs[i]) if i < len(self.dates) else None

    def at_or_before(self, d: date) -> Decimal | None:
        i = bisect.bisect_right(self.dates, d)
        return self.navs[i - 1] if i else None


def months_ago(n: int, day: int = 1) -> date:
    y, m = TODAY.year, TODAY.month - n
    while m <= 0:
        y, m = y - 1, m + 12
    return date(y, m, min(day, 28))


def month_starts(start: date, end: date):
    y, m = start.year, start.month
    while date(y, m, 1) <= end:
        yield date(y, m, 1)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def main(reset: bool) -> None:
    if not settings.seed_password:
        sys.exit("Set SEED_PASSWORD in api/.env first (see .env.example).")
    with SessionLocal() as db:
        if db.scalar(select(Firm.id).limit(1)):
            if not reset:
                sys.exit("A firm already exists. Run with --reset to wipe and seed again.")
            for model in (Firm, Article, News):
                db.execute(delete(model))
            db.commit()

        print("Schemes from AMFI …")
        try:
            print(f"  {sync_schemes(db)} schemes")
        except Exception as exc:  # noqa: BLE001
            if not db.scalar(select(Scheme.id).limit(1)):
                sys.exit(f"Could not reach AMFI and no schemes are loaded yet: {exc}")
            print(f"  AMFI not reachable ({exc}); keeping the schemes already loaded")

        schemes = pick_schemes(db)
        since = TODAY - timedelta(days=365 * 7)
        navs: dict[int, Navs] = {}
        print(f"NAV history for {len(schemes)} schemes …")
        failed = []
        for s in schemes:
            try:
                rows = load_history(db, s, since)
                if len(rows) < 200:
                    raise ValueError("too little history")
                navs[s.id] = Navs(rows)
            except Exception as exc:  # noqa: BLE001
                failed.append((s, exc))
        # A few misses: leave those schemes out. Most missing (no network): fall back to made-up history.
        need_debt = not any(s.category == "Debt" for s in schemes if s.id in navs)
        for s, exc in failed:
            if len(navs) >= 10 and not (need_debt and s.category == "Debt"):
                print(f"  - {s.name}: no history ({exc}); left out of the demo")
                continue
            print(f"  ! {s.name}: history not fetched ({exc}); using a MADE-UP history")
            rows = made_up_history(s, since)
            db.execute(insert(NavHistory).values(
                [{"scheme_id": s.id, "date": d, "nav": n} for d, n in rows]).on_conflict_do_nothing())
            db.commit()
            navs[s.id] = Navs(rows)
        schemes = [s for s in schemes if s.id in navs]
        liquid = [s for s in schemes if s.category == "Debt"]
        growth = [s for s in schemes if s.category != "Debt"]

        firm = Firm(name="Demo Wealth Partners", tagline="Your family's money, looked after",
                    contact_email="hello@demo.test", phone="+91 00000 00000", address="Demo address, Mumbai")
        db.add(firm)
        db.flush()
        arns = [Arn(firm_id=firm.id, code="ARN-000001", holder_name="Demo Wealth Partners", euin="E000001",
                    valid_till=TODAY + timedelta(days=700), is_primary=True),
                Arn(firm_id=firm.id, code="ARN-000002", holder_name="Demo Family Office LLP", euin="E000002",
                    valid_till=TODAY + timedelta(days=45))]
        db.add_all(arns)
        db.flush()
        pw = hash_password(settings.seed_password)
        db.add(User(firm_id=firm.id, email=settings.seed_partner_email, name="Demo Partner", password_hash=pw, role="partner"))

        txns: list[dict] = []
        ref = iter(range(1, 10**9))
        clients: list[Client] = []
        holdings: list[tuple[Client, Folio, Scheme]] = []
        pan_no = iter(range(1000, 9999))

        for fi, last in enumerate(LAST):
            family = Family(firm_id=firm.id, name=f"{last} family")
            db.add(family)
            db.flush()
            arn = arns[1] if fi % 5 == 4 else arns[0]
            for mi in range(rng.choice([2, 2, 3, 3, 4])):
                first = FIRST[(fi * 3 + mi * 5) % len(FIRST)]
                # a few birthdays land in the next fortnight so the dashboard has something to show
                near = TODAY + timedelta(days=rng.randint(0, 13))
                dob = date(rng.randint(1958, 1998), near.month, min(near.day, 28)) if rng.random() < 0.25 else \
                    date(rng.randint(1958, 2000), rng.randint(1, 12), rng.randint(1, 28))
                onboarded = rng.random() < 0.6
                c = Client(
                    firm_id=firm.id, family_id=family.id, arn_id=arn.id, name=f"{first} {last}",
                    pan=f"AAAP{last[0]}{next(pan_no)}Z", email=f"{first}.{last}{mi}@demo.test".lower(),
                    mobile=f"90000{rng.randint(10000, 99999)}", dob=dob,
                    anniversary=date(rng.randint(1985, 2020), rng.randint(1, 12), rng.randint(1, 28)) if mi < 2 else None,
                    city=CITIES[fi % len(CITIES)], occupation=rng.choice(["Salaried", "Business", "Professional", "Retired", "Homemaker"]),
                    risk_profile=rng.choice(["Conservative", "Moderate", "Moderate", "Growth", "Aggressive"]),
                    kyc_status="verified" if rng.random() < 0.9 else "pending", is_family_head=mi == 0,
                    bse_status="active" if onboarded else rng.choice(["none", "none", "submitted"]),
                    nse_status="active" if onboarded and rng.random() < 0.4 else "none",
                )
                db.add(c)
                db.flush()
                if c.bse_status == "active":
                    c.bse_client_code = f"DW{c.id:05d}"
                if c.nse_status == "active":
                    c.nse_iin = f"50{c.id:08d}"
                clients.append(c)
                bank_name, ifsc = rng.choice(BANKS)
                bank = BankAccount(client_id=c.id, bank_name=bank_name, account_no=f"{rng.randint(10**10, 10**11 - 1)}",
                                   ifsc=ifsc, is_default=True)
                db.add(bank)
                db.flush()
                mandate = None
                if onboarded:
                    mandate = Mandate(client_id=c.id, bank_account_id=bank.id, platform="BSE", amount_limit=D(100000),
                                      status=rng.choice(["approved", "approved", "approved", "submitted"]),
                                      umrn=f"UMRN{rng.randint(10**9, 10**10 - 1)}", registered_on=months_ago(rng.randint(2, 30)),
                                      valid_till=TODAY + timedelta(days=365 * 20))
                    db.add(mandate)
                    db.flush()

                folio_by_amc: dict[int, Folio] = {}
                for s in rng.sample(growth, rng.randint(2, 5)) + rng.sample(liquid, rng.choice([0, 1, 1])):
                    folio = folio_by_amc.get(s.amc_id)
                    if not folio:
                        folio = Folio(client_id=c.id, amc_id=s.amc_id, arn_id=arn.id, folio_no=str(rng.randint(10**7, 10**9)))
                        db.add(folio)
                        db.flush()
                        folio_by_amc[s.amc_id] = folio
                    holdings.append((c, folio, s))
                    nv = navs[s.id]

                    def add(d, kind, amount=None, units=None, s=s, folio=folio, source="rta"):
                        hit = navs[s.id].on(d)
                        if not hit:
                            return None
                        day, nav = hit
                        if units is None:
                            units = (D(amount) / nav).quantize(D("0.0001"))
                        amount = (units * nav).quantize(D("0.01")) if amount is None else D(amount)
                        txns.append(dict(firm_id=firm.id, client_id=c.id, folio_id=folio.id, scheme_id=s.id, date=day,
                                         type=kind, amount=amount, units=units, nav=nav, source=source,
                                         rta_ref=f"SEED{next(ref):08d}"))
                        return units

                    held = D(0)
                    if s.category == "Debt" or rng.random() < 0.45:
                        for _ in range(rng.randint(1, 3)):
                            held += add(months_ago(rng.randint(2, 70), rng.randint(1, 28)), "purchase",
                                        rng.choice([25000, 50000, 100000, 200000, 500000])) or D(0)
                    if s.category != "Debt" and rng.random() < 0.7:
                        amount = rng.choice([2000, 3000, 5000, 5000, 10000, 15000, 25000])
                        start = months_ago(rng.randint(6, 66), rng.choice([1, 5, 10, 15, 20]))
                        ended = rng.random() < 0.2
                        stop = months_ago(rng.randint(1, 5)) if ended else TODAY
                        for first_of in month_starts(start, stop):
                            d = first_of.replace(day=start.day)
                            if start <= d <= stop:
                                held += add(d, "sip", amount) or D(0)
                        horizon = rng.choice([None, None, TODAY + timedelta(days=rng.randint(10, 80)), TODAY + timedelta(days=900)])
                        db.add(Sip(firm_id=firm.id, client_id=c.id, folio_id=folio.id, scheme_id=s.id, kind="SIP",
                                   amount=D(amount), day=start.day, start_date=start,
                                   end_date=stop if ended else horizon, status="ceased" if ended else "active",
                                   mandate_id=mandate.id if mandate else None, platform="BSE" if mandate else None))
                    if held > 0 and not s.is_elss and rng.random() < 0.22:
                        add(months_ago(rng.randint(1, 16), rng.randint(1, 28)), "redemption",
                            units=(held * D(str(rng.choice([0.2, 0.35, 0.5])))).quantize(D("0.0001")))

                if mi == 0:
                    db.add_all([
                        OtherAsset(client_id=c.id, kind="asset", category="Fixed deposit", name=f"{bank_name} FD",
                                   value=D(rng.choice([200000, 500000, 1000000])), as_on=TODAY),
                        OtherAsset(client_id=c.id, kind="asset", category="PPF / EPF", name="PPF account",
                                   value=D(rng.choice([300000, 800000, 1500000])), as_on=TODAY),
                        OtherAsset(client_id=c.id, kind="asset", category="Property", name="Residential flat",
                                   value=D(rng.choice([6000000, 9000000, 15000000])), as_on=TODAY),
                        OtherAsset(client_id=c.id, kind="liability", category="Home loan", name="Home loan",
                                   value=D(rng.choice([1500000, 3000000, 4500000])), as_on=TODAY),
                    ])
        db.flush()

        # an STP and an SWP so those reports are not empty
        for c, folio, s in [h for h in holdings if h[2].category == "Debt"][:4]:
            target = rng.choice(growth)
            db.add(Sip(firm_id=firm.id, client_id=c.id, folio_id=folio.id, scheme_id=s.id, target_scheme_id=target.id,
                       kind="STP", amount=D(10000), day=7, start_date=months_ago(4, 7),
                       end_date=TODAY + timedelta(days=240), status="active"))
        for c, folio, s in [h for h in holdings if h[2].category == "Hybrid"][:2]:
            db.add(Sip(firm_id=firm.id, client_id=c.id, folio_id=folio.id, scheme_id=s.id, kind="SWP",
                       amount=D(15000), day=1, start_date=months_ago(8), status="active"))

        txns.sort(key=lambda t: t["date"])
        for i in range(0, len(txns), 2000):
            db.execute(insert(Transaction).values(txns[i : i + 2000]))
        print(f"{len(clients)} clients, {len(txns)} transactions")

        # trail brokerage: month-end AUM x 0.8% a year (0.1% for debt)
        by_holding: dict[tuple[int, int, int], list[dict]] = {}
        for t in txns:
            by_holding.setdefault((t["client_id"], t["folio_id"], t["scheme_id"]), []).append(t)
        scheme_by_id = {s.id: s for s in schemes}
        arn_of = {c.id: c.arn_id for c in clients}
        brokerage = []
        for month in month_starts(months_ago(24), months_ago(1)):
            month_end = (month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            for (cid, _fid, sid), rows in by_holding.items():
                units = sum((r["units"] if r["type"] in ("purchase", "sip") else -r["units"]) for r in rows if r["date"] <= month_end)
                nav = navs[sid].at_or_before(month_end)
                if units <= 0 or nav is None:
                    continue
                aum = (units * nav).quantize(D("0.01"))
                rate = D("0.001") if scheme_by_id[sid].category == "Debt" else D("0.008")
                brokerage.append(dict(firm_id=firm.id, arn_id=arn_of[cid], amc_id=scheme_by_id[sid].amc_id, scheme_id=sid,
                                      client_id=cid, month=month, kind="trail", aum=aum,
                                      amount=(aum * rate / 12).quantize(D("0.01"))))
        for i in range(0, len(brokerage), 3000):
            db.execute(insert(Brokerage).values(brokerage[i : i + 3000]))

        # goals for family heads, mapped to their first holdings
        heads = [c for c in clients if c.is_family_head]
        goal_kinds = [("retirement", "Retirement", 30000000, 18), ("education", "Child's higher education", 2500000, 9),
                      ("house", "Second home", 8000000, 6), ("marriage", "Daughter's wedding", 3000000, 12),
                      ("car", "New car", 1500000, 3), ("travel", "Europe trip", 600000, 2)]
        for i, head in enumerate(heads):
            mine = [h for h in holdings if h[0].id == head.id]
            for j, (kind, name, cost, years) in enumerate(rng.sample(goal_kinds, 2)):
                goal = Goal(client_id=head.id, kind=kind, name=name, present_cost=D(cost),
                            target_date=date(TODAY.year + years, 3, 31), inflation=D(8 if kind == "education" else 6),
                            expected_return=D(12 if years > 5 else 9), priority=["High", "Medium"][j])
                db.add(goal)
                db.flush()
                if j < len(mine):
                    db.add(GoalMapping(goal_id=goal.id, folio_id=mine[j][1].id, scheme_id=mine[j][2].id, allocation_pct=D(100)))

        # login for the first family head
        db.add(User(firm_id=firm.id, email=settings.seed_client_email, name=heads[0].name, password_hash=pw,
                    role="client", client_id=heads[0].id))

        # online orders
        active = [c for c in clients if c.bse_status == "active"]
        for n in range(26):
            c = rng.choice(active)
            s = rng.choice(growth)
            kind = rng.choice(["purchase", "purchase", "sip", "redemption", "switch"])
            status = rng.choice(["allotted", "allotted", "allotted", "payment_pending", "placed", "rejected"])
            db.add(Order(firm_id=firm.id, client_id=c.id, scheme_id=s.id,
                         target_scheme_id=rng.choice(growth).id if kind == "switch" else None, kind=kind,
                         amount=D(rng.choice([5000, 10000, 25000, 50000, 100000])), platform="BSE", status=status,
                         exchange_order_id=f"MOCK{100000 + n}", payment_mode="Mandate" if kind == "sip" else "Netbanking",
                         placed_at=datetime.now(UTC) - timedelta(days=rng.randint(0, 40), hours=rng.randint(0, 9)),
                         remark="Insufficient balance in bank account" if status == "rejected" else None,
                         sip_day=5 if kind == "sip" else None))

        for n, (rta, name, rows_) in enumerate([("CAMS", "WBR2_demo.csv", 812), ("KFINTECH", "MFSD201_demo.csv", 344),
                                                ("CAMS", "WBR2_demo_2.csv", 96), ("KFINTECH", "MFSD201_demo_2.csv", 58)]):
            dup = rng.randint(0, 12)
            db.add(RtaUpload(firm_id=firm.id, rta=rta, filename=name, source="mailback" if n % 2 else "manual",
                             uploaded_at=datetime.now(UTC) - timedelta(days=30 - n * 9), total_rows=rows_,
                             imported=rows_ - dup, duplicates=dup, errors=0, status="processed"))

        for category, title, summary in ARTICLES:
            db.add(Article(category=category, title=title, summary=summary, body=summary + "\n\n" + ARTICLE_BODY))
        db.add_all([
            MessageTemplate(firm_id=firm.id, occasion="birthday", name="Birthday wishes", subject="Happy birthday, {{client_name}}!",
                            body="Dear {{client_name}},\n\nWishing you a very happy birthday and a healthy, prosperous year ahead.\n\n{{firm_name}}", auto_send=True),
            MessageTemplate(firm_id=firm.id, occasion="anniversary", name="Anniversary wishes", subject="Happy anniversary!",
                            body="Dear {{client_name}},\n\nWarm wishes on your anniversary.\n\n{{firm_name}}", auto_send=True),
            MessageTemplate(firm_id=firm.id, occasion="festival", name="Diwali greetings", subject="Happy Diwali from {{firm_name}}",
                            body="Dear {{client_name}},\n\nMay this Diwali bring light and prosperity to you and your family.\n\n{{firm_name}}",
                            festival_date=date(TODAY.year + 1, 10, 29)),
            MessageTemplate(firm_id=firm.id, occasion="sip_due", name="SIP due reminder", subject="Your SIP is due in {{days}} days",
                            body="Dear {{client_name}},\n\nYour SIP of {{amount}} in {{scheme}} is due on {{date}}. Please keep your account funded.\n\n{{firm_name}}",
                            auto_send=True, days_before=3),
            MessageTemplate(firm_id=firm.id, occasion="maturity", name="ELSS lock-in ending", subject="Your tax-saver units are unlocking",
                            body="Dear {{client_name}},\n\nUnits in {{scheme}} complete their three-year lock-in on {{date}}.\n\n{{firm_name}}", days_before=15),
        ])
        campaign = Campaign(firm_id=firm.id, name="Year-end tax planning", subject="Have you finished your 80C investments?",
                            body="Dear {{client_name}},\n\nThe financial year is closing. Let us review your tax-saving investments together.\n\n{{firm_name}}",
                            audience={"all": True}, status="sent", sent_at=datetime.now(UTC) - timedelta(days=6))
        db.add(campaign)
        db.flush()
        for c in clients:
            status = rng.choices(["opened", "delivered", "bounced", "failed"], [45, 45, 6, 4])[0]
            db.add(Message(firm_id=firm.id, campaign_id=campaign.id, client_id=c.id, kind="campaign", to_address=c.email,
                           subject=campaign.subject, status=status, sent_at=campaign.sent_at,
                           error="Mailbox not found" if status == "bounced" else None))
        for n, (title, summary) in enumerate(NEWS):
            db.add(News(title=title, summary=summary, source="Sample item", category="insight" if n % 3 == 2 else "market",
                        published_at=datetime.now(UTC) - timedelta(days=n)))
        db.commit()
        print("Done. Logins are SEED_PARTNER_EMAIL / SEED_CLIENT_EMAIL with SEED_PASSWORD from api/.env")


ARTICLE_BODY = (
    "This is a starter article that ships with the library. Edit it to suit your clients, add your own view, "
    "and send it as an email campaign from the Engage section.\n\n"
    "Mutual fund investments are subject to market risks. Read all scheme related documents carefully."
)
ARTICLES = [
    ("Basics", "What a SIP really does for you", "A fixed amount every month buys more units when prices fall and fewer when they rise, which evens out your cost over time."),
    ("Basics", "Growth or IDCW: which option suits you", "Growth keeps your gains invested; IDCW pays some of them out. The right one depends on whether you need income now."),
    ("Basics", "Understanding NAV in two minutes", "NAV is the price of one unit of a fund. A higher NAV does not make a fund expensive, and a lower one does not make it cheap."),
    ("Tax", "ELSS and the three-year lock-in", "Tax-saver funds lock each instalment for three years from its own date, so SIP units unlock month by month."),
    ("Tax", "How capital gains on mutual funds are taxed", "The tax depends on the kind of fund and how long you held the units. Here is the short version."),
    ("Planning", "Start with goals, not with funds", "Deciding what the money is for, and when you need it, makes choosing where to invest much simpler."),
    ("Planning", "Why your child's education needs its own plan", "Education costs have risen faster than general prices. A separate, early plan keeps the target within reach."),
    ("Planning", "Retirement: how much is enough", "A rough rule, the effect of inflation, and why starting ten years earlier roughly halves the monthly effort."),
    ("Markets", "What to do when the market falls", "Falls are normal and frequent. Continuing your SIPs through them has historically been rewarded."),
    ("Markets", "Asset allocation in plain words", "How much sits in equity, debt and gold drives most of your result, more than which fund you pick."),
    ("Service", "How to read your portfolio statement", "A short guide to cost, current value, absolute return and XIRR on the statement we send you."),
    ("Service", "Keeping your KYC and nominee up to date", "Outdated KYC or a missing nominee can delay transactions and claims. Checking takes a few minutes."),
]
NEWS = [
    ("Sample: SIP inflows stay steady through the quarter", "Placeholder headline. Connect a news feed in Settings to replace sample items."),
    ("Sample: Debt funds see interest as rate cycle turns", "Placeholder headline for the market news list."),
    ("Sample: Why rolling returns tell you more than point-to-point", "Placeholder insight for the Insights list."),
    ("Sample: Mid and small caps: a note on valuations", "Placeholder headline for the market news list."),
    ("Sample: New fund offers this month", "Placeholder headline for the market news list."),
    ("Sample: Reviewing portfolios before the financial year ends", "Placeholder insight for the Insights list."),
]

if __name__ == "__main__":
    main("--reset" in sys.argv)
