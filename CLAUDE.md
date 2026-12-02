# MFD Office

A white-label investment-tracking platform. It does not sell or transact mutual funds.
- The platform owner (role `owner`, no firm, `/admin`) creates agents.
- An agent (a mutual fund distributor's firm; roles partner/staff; the "office" pages) loads its
  clients' data from registrar (RTA) files and gets clients, reports, business dashboards, goals,
  engagement and research, plus its own branded sign-in link `/p/<slug>`.
- An investor (role `client`, `/my` pages) sees everything they own: funds bought through the agent
  (`Folio.held_via = "agent"`), funds held elsewhere (`"external"`, added by hand or from a CAS PDF),
  and other assets and loans, split by asset class and by platform.
The office's business numbers (AUM, brokerage, reports) count only `held_via = "agent"`;
`Scope.held` ("agent" | "all" | "external") controls it and an investor defaults to "all".

## Layout
- `api/` Python 3.13, FastAPI, SQLAlchemy 2 (sync), PostgreSQL, Alembic. Port 8020.
- `web/` Next.js 16 (App Router), React 19, Tailwind 4, TanStack Query, Recharts. Port 3020.
- `docker-compose.yml` Postgres on 5443.

## Run
- DB: `docker compose up -d` · migrate: `cd api && .venv/bin/alembic upgrade head`
- Seed demo firm: `cd api && .venv/bin/python -m app.seed --reset` (logins in `api/.env`)
- Servers: preview_start `api`, `web` and `worker` (.claude/launch.json). Never start a second `next dev`.
  The worker (`python -m app.jobs.worker`) reads uploaded registrar files and CAS PDFs and sends email;
  without it uploads stay "queued".
- Tests: `cd api && .venv/bin/pytest -q` (they read the seeded dev database) · `cd web && npx tsc --noEmit`.
  `TEST_EPHEMERAL_DB=1 .venv/bin/pytest -q` runs on a fresh migrated database instead;
  `python -m app.seed --offline` seeds without the network (and refuses ENV=prod).
- Production: deploy/README.md (docker-compose.prod.yml, AWS Mumbai) and `python -m app.cli`.

## API conventions
- A router is any `api/app/routers/<name>.py` exposing `router`; it is mounted under `/api` automatically.
- Auth and tenancy come from `app/deps.py`: `Db`, `CurrentUser`, `Partner` (office only), `ClientScope`
  (reads `client_id` / `family_id` / `arn_id` query params and checks them), `get_client(db, user, id)`.
  Never filter by a client id taken straight from the request; every query is limited to `user.firm_id`.
- Portfolio maths lives in `app/services/portfolio.py` (`build_book` → holdings, FIFO lots, realised
  gains, XIRR) and `app/services/rows.py` (JSON rows, `aum_history`). Reuse them; do not recompute.
- Money leaves the API as plain numbers (rupees, 2 decimals), dates as ISO strings.
- Schema changes: edit `app/models.py` (or a feature's `app/model_parts/<name>.py`, imported automatically),
  then `alembic revision --autogenerate -m "..."`. Encrypted columns render as `app.crypto.EncryptedString()`:
  write `sa.Text()` in the migration. Name every constraint you drop.
- Email goes through `app/integrations/mail.py` (smtp | resend | postmark | ses | mock) via the outbox and
  the worker. Registrar files are uploaded, kept in stored_files and read by the `rta.ingest_file` job;
  zip passwords are kept per firm, encrypted; a firm needs an ARN before registrar files import.
  Anything simulated must say so on screen.
- ENV=prod refuses unsafe settings at start (`app/settings_guard.py`); add new production must-haves there.
- Request gates in `app/middleware/` (installed in name order): consent (DPDP notice and Terms), csrf,
  firm_closing (423 while a firm closes), plan_state (unpaid firms, and firms left over their plan's limits once the grace ends, read-only), request_context.
  Webhooks without an Origin go in csrf.ALWAYS_EXEMPT. Tests run with CONSENT_ENFORCE=0 and BILLING_AUTO_TRIAL=false.
- Registrar data arrives three ways: upload (/rta), the firm's inbound address or IMAP (/rta/inbox, simulated
  unless INBOUND_PROVIDER / INBOUND_IMAP_LIVE are set), and scheduled mailback (/rta/automation, MAILBACK_MODE;
  the live CAMS/KFintech adapters stay stubs until the registrars give written permission).
- Nobody types a password for someone else: logins are created by invite (`app/services/auth_tokens.py`).
- Tax classes, terms and rates come only from `app/services/tax_rules.py`.
- PANs (clients.pan, folio_details.pan/guardian_pan, folio_joint_holders.pan) and bank account numbers are
  encrypted (`app/crypto_fields.py`): match a PAN only whole (`==` / `in_`); LIKE on it raises. Keys: PII_SIV_KEYS;
  rotate with `python -m app.scripts.encrypt_pii rotate`. Support sessions see them masked.
- An erased investor must not come back: check `data_erasure.suppressed(...)` before creating a client from imported data.
- There is no order placing. The `orders` / `mandates` tables and the clients' `bse_*` / `nse_*`
  columns are left over from an earlier direction and are unused.

## Web conventions
- Every page is a client component (`"use client"`) that reads the API through `@/lib/api`
  (`api.get/post/patch/del`, same-origin `/api` proxy) with TanStack Query.
- Office pages live in `src/app/(office)/…`, investor pages in `src/app/my/…`, the platform owner's in
  `src/app/admin`; the layouts supply the shell (sidebar on a computer; top bar, bottom tabs, More and
  Account sheets and ⌘K search on a phone, below 1024px).
- Use the shared kit, never hand-rolled equivalents: `@/components/ui` (PageHeader, Card, Stat, StatGrid,
  AnimatedValue, Button, Field, Input, Select, Textarea, Badge, Modal, SubNav, Tabs, Empty, Loading,
  Skeleton, ErrorNote, Notice, useIsPhone), `@/components/data-table` (DataTable: a table on a computer,
  tappable cards on a phone; steer the card with a column's `mobile` field), `@/components/charts`
  (Donut, Trend, Bars, Lines, Sparkline, SplitBar — d3 scales/shapes + motion), `@/components/hero`
  (Hero, HeroFigures, QuickActions), `@/components/pickers`, `@/lib/format`.
- Design tokens live in `src/lib/tokens.ts` (plain values, meant to be shared with the coming React Native
  app) and are mirrored as CSS variables in `globals.css`. Use theme colours (`bg-surface`, `text-muted`,
  `border-line`, `text-gain`, `bg-brand`, `bg-brand-deep` for big white-text areas). For tints use
  opacity forms such as `bg-amber-500/10 … dark:text-amber-200`, never `bg-amber-50` or `text-slate-600`:
  the app has a dark mode (`data-theme="dark"` on <html>, chosen in the Account sheet or sidebar).
- `Modal` is a centred dialog on a computer and a drag-to-close bottom sheet on a phone; it portals to <body>.
- Success toasts: put `meta: { toast: "Saved" }` on a mutation. Errors stay inline with `ErrorNote`.
- Keep motion short (≤ 0.4 s, `tokens.motion`) and let `MotionConfig reducedMotion="user"` turn it off.
- Firm-wide reads pass `arn_id` from `useArn()` (and put it in the query key) so the ARN switch works.
- Next 16 differs from older versions: check `web/node_modules/next/dist/docs/` before using an unfamiliar API.

## Product rules
- Own name and look. Do not copy another product's branding.
- Scheme names and NAVs are real (AMFI); demo people and transactions are invented.
