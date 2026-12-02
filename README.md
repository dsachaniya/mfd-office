# MFD Office

A white-label platform that shows investors where all their money is invested.
The platform owner creates agents (mutual fund distributors). Each agent loads their
clients' data, gets reports, business dashboards, goals and engagement tools, and hands
clients a branded sign-in link. Each investor sees the funds bought through their agent
alongside what they hold elsewhere and their other assets. Nothing is bought or sold here.

- `web/` – Next.js (React) front end, port 3020
- `api/` – Python (FastAPI + SQLAlchemy) API, port 8020
- PostgreSQL in Docker, port 5443

## First run

```bash
docker compose up -d
cd api && cp .env.example .env        # then set JWT_SECRET and SEED_PASSWORD
uv sync && .venv/bin/alembic upgrade head
.venv/bin/python -m app.seed          # demo firm; needs internet for AMFI scheme data
.venv/bin/uvicorn app.main:app --reload --port 8020
```

```bash
cd web && npm install && npx next dev -p 3020
```

Open http://localhost:3020 and sign in with the `SEED_*` values from `api/.env`
(owner, partner and client logins share `SEED_PASSWORD`). An agent's clients use `/p/<link-name>`.

## What is simulated or unproven

With MAIL_MODE=mock email is recorded but not sent; set a real provider (SES, Resend, Postmark or SMTP)
to send. Registrar (CAMS, KFintech) files are uploaded on the RTA files page and read by the job worker
(`python -m app.jobs.worker`). The RTA file column names and the CAS statement import have not been
checked against real files yet. The OTP fetch runs on a practice provider and is switched off in production. Scheme names and NAVs are real (AMFI); the demo people and transactions are invented.

WhatsApp and SMS from campaigns are simulated unless WHATSAPP_MODE / SMS_MODE name a provider; the Meta,
Gupshup, AiSensy and MSG91 adapters are live stubs that fail messages with a plain reason, and the Gupshup and
AiSensy webhook shapes have not been checked against real calls. Firms' own domains are checked in simulated
DNS unless DOMAINS_DNS_MODE=live. The Schedule 112A CSV header text has not been checked against the
income-tax utility's own template.

Refresh NAVs daily with `python -m app.services.amfi`.
