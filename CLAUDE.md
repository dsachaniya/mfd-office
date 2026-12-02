# MFD Office

Back office for a mutual fund distributor (MFD): clients, portfolios, reports, online
transactions, goals, RTA upload, client engagement, research, multi-ARN. Two audiences:
the firm's team ("office", roles partner/staff) and investors ("client" role, /my pages).

## Layout
- `api/` Python 3.13, FastAPI, SQLAlchemy 2 (sync), PostgreSQL, Alembic. Port 8020.
- `web/` Next.js 16 (App Router), React 19, Tailwind 4, TanStack Query, Recharts. Port 3020.
- `docker-compose.yml` Postgres on 5443.

## Run
- DB: `docker compose up -d` · migrate: `cd api && .venv/bin/alembic upgrade head`
- Seed demo firm: `cd api && .venv/bin/python -m app.seed --reset` (logins in `api/.env`)
- Servers: preview_start `api` and `web` (.claude/launch.json). Never start a second `next dev`.
- Tests: `cd api && .venv/bin/pytest -q` (they read the seeded dev database) · `cd web && npx tsc --noEmit`

## API conventions
- A router is any `api/app/routers/<name>.py` exposing `router`; it is mounted under `/api` automatically.
- Auth and tenancy come from `app/deps.py`: `Db`, `CurrentUser`, `Partner` (office only), `ClientScope`
  (reads `client_id` / `family_id` / `arn_id` query params and checks them), `get_client(db, user, id)`.
  Never filter by a client id taken straight from the request; every query is limited to `user.firm_id`.
- Portfolio maths lives in `app/services/portfolio.py` (`build_book` → holdings, FIFO lots, realised
  gains, XIRR) and `app/services/rows.py` (JSON rows, `aum_history`). Reuse them; do not recompute.
- Money leaves the API as plain numbers (rupees, 2 decimals), dates as ISO strings.
- Schema changes: edit `app/models.py`, then `alembic revision --autogenerate -m "..."`.
- Outside systems (BSE StAR MF, NSE NMF II, RTA mailback, email) sit behind adapters in
  `app/integrations/`; only the mock adapters exist. Anything simulated must say so on screen.

## Web conventions
- Every page is a client component (`"use client"`) that reads the API through `@/lib/api`
  (`api.get/post/patch/del`, same-origin `/api` proxy) with TanStack Query.
- Office pages live in `src/app/(office)/…`, investor pages in `src/app/my/…`; the layouts supply the shell.
- Use the shared kit: `@/components/ui` (PageHeader, Card, Stat, StatGrid, Button, Field, Input, Select,
  Textarea, Badge, Modal, SubNav, Tabs, Empty, Loading, ErrorNote, Notice), `@/components/data-table`
  (DataTable: sort, filter, totals, CSV export, print), `@/components/charts` (Donut, Trend, Bars, Lines),
  `@/components/pickers` (ClientPicker, SchemePicker), `@/lib/format` (inr, inrShort, pct, fmtDate, tone).
- Firm-wide reads pass `arn_id` from `useArn()` (and put it in the query key) so the ARN switch works.
- Next 16 differs from older versions: check `web/node_modules/next/dist/docs/` before using an unfamiliar API.

## Product rules
- Own name and look. Do not copy another product's branding.
- Scheme names and NAVs are real (AMFI); demo people and transactions are invented.
