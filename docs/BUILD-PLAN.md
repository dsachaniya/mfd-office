# MFD Office: platform build plan

Written 30 Nov 2026. This plan brings MFD Office to feature parity with distributor back-office platforms (Investwell, REDVision Wealth Elite, Asset Plus and others) and makes it ready to run as a paid product. It is based on research into those platforms, how CAMS and KFintech send data to distributors, what a paid Indian SaaS needs, and an audit of the current code.

## Your decisions

- **No git commits.** A backup copy of the project is taken before and after each wave instead.
- **Hosting:** AWS Mumbai (ap-south-1): managed Postgres with point-in-time backups, S3 for files.
- **Pricing:** by number of clients. Free up to 25 clients, then tiers; billing through Razorpay, built in test mode.
- **RTA level 3** (stored CAMS/KFintech portal passwords plus scheduled requests): built, but the live connection stays off until CAMS/KFintech give written permission.
- **No transactions:** buying and selling funds is out of scope, as decided earlier.

## How the work is done

The work is split into 46 packages, grouped into 5 waves. Packages in one wave run at the same time and never touch the same files. For each package:

1. One agent builds it, with tests.
2. A second agent reviews it and tries to break it.
3. A third fixes what the reviewer found.

After each wave, the shared files (database migrations, navigation, settings) are joined up, the full test suite runs, and a backup is taken.

## Waves at a glance

### Wave 1: Built, reviewed, integrated (303 API tests pass)

- **P01-jobs**: Background job queue and cron scheduler
- **P02-store**: Encrypted secrets and file storage
- **P03-rta-readers**: RTA file readers: zip, DBF, XLS, XLSX, CSV
- **P04-rta-transactions**: RTA transaction normaliser (WBR2 / MFSD201 / MFSD307)
- **P05-rta-master-sips**: Investor master and SIP registration feeds
- **P06-scheme-master**: Scheme master: every ISIN and RTA scheme codes

### Wave 2: Built, reviewed, integrated (460 API tests pass)

- **P07-rta-level1**: RTA level 1: upload real CAMS and KFintech files
- **P08-cas**: CAS import hardening and honest held-away fetch
- **P09-mail-out**: Real email sending, bounces and unsubscribe
- **P10-audit**: Audit log
- **P11-auth-security**: Session security, TOTP 2FA and login rate limits
- **P12-deploy**: Docker, CI and production deploy
- **P13-observability**: Monitoring, health checks and structured logging
- **P14-brokerage-import**: Brokerage file import (CAMS WBR77, KFintech MFSD205-208)
- **P15-public-site**: Public website and legal pages
- **P16-web-polish**: Web routing and UX fixes

### Wave 3: Built, reviewed, integrated (750 API tests pass)

- **P17-rta-level2-inbound**: RTA level 2: per-firm inbound mailbox
- **P18-rta-level3-mailback**: RTA level 3: scheduled mailback requests behind an adapter
- **P19-account-flows**: Email verification, password reset and invites
- **P20-alerts**: Alerts: SIPs, maturities, stale data, renewals
- **P21-billing**: Razorpay subscription billing and plan limits
- **P22-consent**: DPDP notice and consent
- **P23-data-lifecycle**: Tenant export, deletion and data-principal requests
- **P24-valuation**: Valuation correctness and tax rules core
- **P25-business-mis**: Business MIS: SIP mining, flows, targets, change of broker
- **P26-brokerage-recon**: Brokerage reconciliation and rate cards
- **P27-planning**: Goals, planning and calculators parity
- **P28-research-data**: Fund research data: TER, AUM, rolling returns, risk, overlap
- **P29-crm**: CRM: leads, tasks, notes and service requests
- **P30-document-vault**: Client document vault

### Wave 4: Built, reviewed, integrated (1,092 API tests pass)

- **P31-admin-console**: Platform owner console and support access
- **P32-signup**: Self-serve agent signup with ARN and approval
- **P33-gst-invoices**: GST tax invoices for subscriptions
- **P34-tax-reports**: Capital gains with grandfathering, Schedule 112A and tax package
- **P35-white-label-domains**: Custom domains and per-tenant app identity
- **P36-client-management**: Client management: fixes, families, bulk import, segments
- **P37-team-hierarchy**: Branches, RMs, sub-brokers, roles and permissions
- **P38-other-holdings**: Insurance, FDs, small savings and other holdings
- **P39-whatsapp-sms**: WhatsApp sharing and BSP/SMS adapters
- **P40-risk-model**: Risk profiling, model portfolios and drift
- **P41-compliance-reports**: Compliance and data-quality reports
- **P42-corrections**: Portfolio corrections: manual edits, transmission, merge

### Wave 5: Built, reviewed, integrated (1,160 API tests pass)

- **P43-pdf-statements**: Branded PDF statements and scheduled report emails
- **P44-investor-portal**: Investor portal completion
- **P45-payouts-commission-invoices**: Sub-broker payouts, RM incentives and AMC commission invoices
- **P46-pii-encryption**: Field-level encryption of PAN and bank account numbers

## Every package in detail

## Final review (2 December 2026)

After the five waves, four independent reviewers checked security, money and tax, production readiness and
the app in a browser. A second agent tried to disprove each finding. 25 were confirmed (4 high, 11 medium,
10 low) and all are fixed, followed by two rounds of fix-checks. 1,234 API tests pass on the dev data and
1,230 on a freshly migrated database (6 skipped there because they need real AMFI history).

Still to do before launch (none of it is code that can be finished here):
- Real provider accounts: SES (or Resend/Postmark), Razorpay live keys, the inbound mail provider, DNS for custom
  domains, WhatsApp/SMS. Each adapter is built; only the mock has been exercised.
- CAMS and KFintech: check the file layouts against real files, and get written permission before switching on
  level 3 (scheduled mailback).
- Legal pages: a lawyer fills in the placeholders (company, GSTIN, grievance officer) in web/src/lib/legal.ts.
- Schedule 112A: compare the CSV header with the income-tax utility's own template.
- Keys: create DATA_KEYS, LOOKUP_KEY, PII_SIV_KEYS and JWT_SECRET for production and escrow them (deploy/README.md).
- Optional schema change: keep a CAS statement's period end on the folio, so the "older purchase" check uses it.

### Wave 1

#### P01-jobs: Background job queue and cron scheduler (P0)

Run imports, mail, alerts, NAV refresh and purges outside requests, on a schedule, on Postgres alone (no Redis).

**What it includes**

- `jobs` table: kind, firm_id, payload JSON, status (queued/running/succeeded/failed/dead/cancelled), attempts, max_attempts, run_after, locked_by, locked_until, last_error, result JSON, dedupe_key (unique while not finished), created_by.
- `enqueue(db, kind, payload, firm_id=None, run_after=None, dedupe_key=None, max_attempts=5) -> Job`. Workers claim with SELECT … FOR UPDATE SKIP LOCKED, refresh a heartbeat lease, retry with exponential backoff, recover stale locks, and stop a job running too long.
- Handler registry: the `@handler("kind")` decorator. Every module in app/jobs/handlers/ is auto-imported, like model_parts, so each later package adds its own handler file. A `registry.has(kind)` helper.
- `schedules` table: name, cron expression in Asia/Kolkata, kind, payload, per_firm (fan out to active firms), enabled, last_run_at, next_run_at. One scheduler leader holds pg_advisory_lock.
- Worker CLI `python -m app.jobs.worker --concurrency N`, with graceful SIGTERM.
- Built-in handlers and schedules: AMFI NAV refresh at 23:30 IST plus a 07:00 catch-up, calling the existing amfi refresh; greetings for every active firm at 08:00 IST, calling services/engage; purge succeeded jobs older than 30 days.
- API: GET /jobs/{id} (firm-scoped poll for the office). Owner only: GET /admin/jobs with filters, retry, cancel, run a schedule now, and edit schedules.
- Admin page /admin/jobs: queue depth, failures, schedules, retry button.

**Done when**

- Two workers running against one queue never run the same job twice (test with threads).
- A failing handler is retried with growing delay and becomes dead after max_attempts with last_error kept.
- Cron next_run is computed in IST, and a schedule with per_firm=true enqueues one job per active firm with dedupe keys.
- An office user gets 404 for another firm's job id.
- The worker exits cleanly on SIGTERM, and a running job's lease expires and is re-claimed if the worker is killed.
- pytest and tsc pass.

#### P02-store: Encrypted secrets and file storage (P0)

One place to encrypt secrets (RTA passwords, IMAP and TOTP secrets) and to keep raw uploaded files per firm, on local disk or S3-compatible storage.

**What it includes**

- app/crypto.py:
  - MultiFernet keyed from env DATA_KEYS (comma list, newest first)
  - encrypt_str / decrypt_str
  - an `EncryptedString` SQLAlchemy TypeDecorator (randomised)
  - lookup_hash(value) (HMAC-SHA256 with a separate key) for searchable columns
  - a re-encrypt helper for key rotation
- Storage adapter interface put / get / delete / exists / signed_url:
  - LocalDisk under var/files/<firm_id>/<kind>/…
  - S3-compatible (boto3; AWS ap-south-1 or R2) chosen by STORAGE_MODE
  - writes go to a temp key, then an atomic rename
- `stored_files` table: firm_id, kind (rta_raw, cas_pdf, export, logo, document, invoice, inbound_mime), original_name, content_type (sniffed), size, sha256, storage_key, source (upload/inbound/mailback/system), created_by, retention_until, deleted_at.
- Exact duplicates (same sha256) within a firm and kind are reported.
- GET /files/{id}/download: firm check plus short-lived signed token. Size caps by kind. Content-type sniffing that does not trust the extension.
- Retention helper that lists files past retention_until, for the lifecycle package to purge.

**Done when**

- Round-trip encrypt and decrypt still works after rotating to a new first key, and the re-encrypt helper moves values to the new key.
- An EncryptedString column stores no plaintext (checked with raw SQL).
- A file put via LocalDisk can be read back only by its own firm; another firm's download gets 404.
- An S3 adapter test passes against a moto or minio stub (skipped if neither is available).
- Uploading the same bytes twice reports the duplicate.

#### P03-rta-readers: RTA file readers: zip, DBF, XLS, XLSX, CSV (P0)

Turn any real CAMS or KFintech mailback attachment into header-plus-rows tables, and identify which feed each table is.

**What it includes**

- `open_upload(data, filename, passwords) -> list[RawTable]`. RawTable holds source_name, header and rows (list[dict[str,str]]), encoding and sheet.
- Zip handling:
  - ZipCrypto through zipfile, AES through pyzipper
  - tries each stored password and reports which one worked
  - nested zips
  - a zip embedded in a self-extracting .exe, found by scanning for the PK header
  - limits against zip bombs (200 MB in total, ratio cap, 200 entries)
- Formats: DBF through dbfread (cp1252/latin-1, memo ignored); XLS through xlrd; XLSX through openpyxl read-only, every sheet; CSV/TXT with comma, tab, pipe or semicolon, single-quoted headers, utf-8-sig/utf-16/cp1252, and the header anywhere in the first 20 rows.
- `detect_feed(table) -> FeedMatch(kind, confidence, missing_columns)`, using header signatures from openreversefeed and the DSS manual. Kinds: cams_wbr2, cams_wbr2c, cams_wbr9, cams_wbr49, cams_wbr77, kfin_txn_format1, kfin_txn_format2, kfin_txn_english, kfin_txn_detailed, kfin_mfsd307, kfin_master (211/311/221), kfin_sip (243/313/230/227/229/231), kfin_aum (203/310), kfin_brokerage (205/206/207/208), cas_pdf (by magic bytes), unknown.
- Clear typed errors: WrongPassword, Corrupt, Unsupported, TooLarge.
- Synthetic fixtures are built by a script (DBF written with a small writer, password zips with pyzipper). They contain no real data.

**Done when**

- Fixtures in each format (DBF, XLS, XLSX, CSV, pipe TXT, ZipCrypto zip, AES zip, zip inside zip) produce identical rows.
- A wrong password raises WrongPassword without leaking the tried passwords.
- A zip bomb fixture is refused within the limits.
- detect_feed labels every fixture layout correctly and returns unknown with missing_columns for a random CSV.
- No new code path writes temp files outside a per-call temp dir, and the temp dir is always removed.

#### P04-rta-transactions: RTA transaction normaliser (WBR2 / MFSD201 / MFSD307) (P0)

Correctly turn CAMS and KFintech transaction rows into ledger rows, including reversals, rejections, mergers, transfers and change of broker.

**What it includes**

- Column profiles per feed, using openreversefeed names:
  - CAMS: USRTRXNO, FOLIO_NO, PRODCODE, SCHEME_CODE, AMC_CODE, UNITS, AMOUNT, TRADDATE, TRXNMODE, TRXNTYPE, TRXN_NATUR, TRNSERIALNO, NAV/PURPRICE, BROKCODE, SUBBROK, EUIN, PANNO/PAN, INVNAME/INV_NAME, REINVEST_F, STAMP_DUTY, STT
  - KFin: INWARDNUM0/INWARDNO, TD_TRNO, TD_PTRNO, TD_ACNO, FMCODE, SCHPLN, TD_UNITS, TD_AMT, TD_NAV, TD_TRDT, TRNMODE, TD_PURRED, TRFLAG, TD_TRTYPE, PANNO/PAN1, INV_NAME, BROK_CODE, DIVOPT, plus the English and Detailed CSV names
- Classification:
  - CAMS TRXNTYPE by prefix, longest first: P, SI, TI, D, BON, NFO are buys; R, SO, TO, DP are sells; N, J have no effect; TICOB/TOCOB are not units
  - KFin direction from TRFLAG first, then TD_PURRED
  - IDCW reinvest or payout from REINVEST_F / DIVOPT
- Reversals (mode R) and rejections net against the original, found by original transaction number or parent trno. The original is marked reversed, never silently left in place.
- SOM/SIM merger rows become a linked switch pair.
- TICOB/TOCOB rows are kept in a `broker_changes` table (folio, scheme, date, direction, from/to ARN) for business analytics, never as units.
- Dedupe key compatible with openreversefeed: CAMS original trxn + type + trxn no + date; KFin trno + parent trno + folio + date.
- Stamp duty is added to cost.
- Dates: each file's day/month order is decided by sampling all of its dates.
- `norm_folio()` plus a comparison key, shared with CAS import, so '1234567/89' and '1234567' match.
- Opening balances from AUM/closing-balance rows become marked OPEN lots only when earlier history is missing. A per-folio reconciliation result is returned.
- Entry point `apply_transactions(db, firm_id, rta, table, resolve_scheme, firm_arn_codes) -> TxnImportResult`. resolve_scheme is injected; by default it wraps the existing SchemeFinder.
- Writes Transaction rows with the new columns: raw_type, rta_status, reversed_by_id, euin, sub_broker_code, stamp_duty. Clients and folios are created as the current importer does (PAN then folio).

**Done when**

- A purchase followed by its 'Purchase Rejection' (the repo sample, rows 3-4) leaves zero units, with the original marked reversed.
- A reversal of a redemption restores the units.
- TICOB rows create broker_changes and no units, and the units are not doubled.
- An SOM/SIM merger pair moves units and cost to the new scheme.
- A KFin row with TRFLAG=TO and TD_PURRED=P is treated as a transfer out.
- Importing the same file twice adds 0 rows.
- A month-first file is parsed correctly.
- A file whose broker codes are not the firm's ARNs returns those rows as quarantined, not imported.

#### P05-rta-master-sips: Investor master and SIP registration feeds (P0)

Fill client profiles and the SIP book from real RTA feeds instead of the seed.

**What it includes**

- `import_master(db, firm_id, rta, table)` for CAMS WBR9 and KFin MFSD211/311/221. It sets address, DOB, email, mobile, tax status, occupation, guardian, joint holders, nominees (new tables) and bank accounts (last 4 digits plus bank name; the full number is left for the PII package). KYC status is stored too.
- Fields the office has edited are never overwritten. Each client keeps a `locked_fields` list.
- Minors filed under a guardian's PAN become their own client, keyed on (guardian PAN, name, DOB) with a guardian link. Joint holders do not collapse into one client.
- `import_sips(db, firm_id, rta, table)` for CAMS WBR49 and KFin MFSD243/313/230/227/229/231. Sips are upserted on the RTA registration number, covering status (active/paused/ceased/expired/rejected), ceased_on and reason, registered_on, start and end dates, frequency, day, amount, kind (SIP/STP/SWP), target scheme and bank last 4.
- Rejection and bounce rows (MFSD244/218 or WBR rejection layouts) become `sip_events` rows (bounce, rejected, paused), for alerts.
- Both entry points take an injected resolve_scheme and return a structured result: created, updated, unchanged and errors with row numbers.

**Done when**

- A WBR9 fixture fills the profile, and a field the office edited stays unchanged on re-import.
- A minor under a guardian's PAN creates a separate client linked to the guardian.
- MFSD229 (closed) marks the SIP ceased with the date. A second import of the same file changes nothing.
- A bounce row creates a sip_event that is linked to the SIP.

#### P06-scheme-master: Scheme master: every ISIN and RTA scheme codes (P0)

Match registrar scheme codes and names to AMFI schemes reliably, and keep NAV history complete for held schemes.

**What it includes**

- NAVAll parsing keeps both ISIN columns (growth/payout and IDCW reinvest) in `scheme_isins`. A refresh updates ISIN, category and name on conflict, not only the NAV.
- Public `refresh_navs(db) -> dict` stays callable by jobs.
- `rta_scheme_codes` table: rta, amc_code, product_code, plan, option → scheme_id, with source (learned/manual), confidence and first_seen.
- Codes are learned automatically from rows that carry both a product code and an ISIN.
- Name matching that normalises plan and option words, punctuation and 'Regular/Direct'. Ranked candidates are returned, and an ambiguous name never auto-matches.
- `resolve(rta, amc_code, product_code, isin, amfi_code, name) -> Match | Unmatched`.
- Unmatched queue: API GET/POST /scheme-mapping (office) to list unmatched codes, with candidates, and confirm a mapping (firm-shared learnings marked manual). Page /rta/scheme-mapping.
- `backfill_history(db, scheme_ids)`: throttled mfapi download for schemes held in any folio, including NAV on 31-Jan-2018 for grandfathering.

**Done when**

- Both ISINs of a scheme resolve to it.
- A learned (CAMS, AMC_CODE, PRODCODE) resolves without an ISIN on the next file.
- Two equally good name candidates come back Unmatched with both listed.
- A confirmed manual mapping is used by resolve().
- The refresh updates a changed category.
- Backfill skips schemes it already has and respects the throttle (mocked httpx).

### Wave 2

#### P07-rta-level1: RTA level 1: upload real CAMS and KFintech files (P0)

An agent drops any mailback attachment (zip with password, DBF, XLS, XLSX, CSV) and gets transactions, master data and SIPs imported in the background, with a reconciliation report. Closes the cross-tenant mailback leak.

**What it includes**

- POST /rta/upload: several files, up to 50 MB each. Each is saved to stored_files (kind rta_raw) and gets an `rta.ingest_file` job; the response returns job ids.
- The handler runs readers, then detect_feed, and routes each table:
  - transactions go to apply_transactions
  - master goes to import_master
  - SIP goes to import_sips
  - AUM goes to opening balances and reconciliation
  - brokerage goes to a `brokerage.ingest` job if registry.has() it, otherwise is marked 'use Brokerage import'
  - unknown is reported with missing columns
- scheme_match.resolve is wired in. NAV history backfill is queued for newly held schemes.
- Public `ingest_stored_file(db, firm_id, stored_file_id, source)` for the inbound and mailback packages.
- Per-firm RTA zip passwords: encrypted, write-only after save (last 2 characters shown). Add, test against a file, delete.
- ARN guard: rows whose broker code is not one of the firm's ARNs are quarantined and listed, never imported.
- Upload detail page: per-table results, quarantined rows, unmatched schemes (link to scheme mapping), reconciliation per folio. Reprocess a stored file; delete an upload and its rows (ConfirmModal).
- Remove the global var/mailback folder and POST /rta/mailback/run, which is the C2 cross-tenant leak. rta_import.py becomes a thin facade that keeps import_file for the tests.
- /rta/summary: per-RTA last file date, last transaction date and counts, used by the freshness badge.
- Sample files are regenerated in the real header layouts and labelled synthetic.

**Done when**

- A password zip holding a WBR2 DBF imports end to end through the job using a stored password.
- The same file uploaded again imports 0 new rows.
- Firm A cannot see, reprocess or receive firm B's files, and no global folder remains (grep for mailback_dir finds nothing).
- A file with a foreign ARN quarantines those rows.
- Unknown layouts show the missing columns.
- The UI polls job status and shows results on phone and computer.
- pytest and tsc pass.

*Builds on:* P01-jobs, P02-store, P03-rta-readers, P04-rta-transactions, P05-rta-master-sips, P06-scheme-master

#### P08-cas: CAS import hardening and honest held-away fetch (P0)

Repeat CAS uploads never double-count, CAS folios merge with RTA folios, parsing runs safely in a job, and the OTP fetch never pretends to be live.

**What it includes**

- Content-based dedupe key: date, type, amount, units, folio key and ISIN, plus an occurrence counter for identical tuples. This replaces the row position n.
- An OPEN lot is created only when the folio has no earlier transactions.
- Folio keys come from rta/folio.py. CAS rows for a folio the RTA feed owns (held_via agent) are skipped, and the skip is counted.
- POST /wealth/cas saves the PDF (stored_files, cas_pdf, 90-day retention) and enqueues `cas.parse`. Parsing runs in a subprocess with memory and CPU limits; the endpoint returns a job id and the UI polls.
- Supports CAMS/KFin detailed and summary CAS. NSDL/CDSL CAS through casparser if supported, otherwise a clear message.
- Fetch mode: when FETCH_MODE=mock and ENV=prod, the OTP endpoints return 404 and the UI hides OTP fetch. Elsewhere a 'Practice mode' notice shows before Send OTP.
- An `MfCentralFirmCredentials` adapter, a stub clearly marked not live, for the Investwell-style firm-credential route.
- Investor guidance card: how to request a detailed CAS from CAMS/KFin by email, with the password hint. Remove the 'New feature' copy.
- Make upload_cas and the other blocking handlers plain def (audit H7).

**Done when**

- Uploading two overlapping-period CAS PDFs (fixtures built from casparser output) gives the same holdings as one.
- A CAS after an RTA import for the same folio does not double the units.
- A malformed PDF fails the job with a friendly error and the API stays responsive.
- With ENV=prod and FETCH_MODE=mock, /wealth/sync returns 404 and the OTP UI is hidden.

*Builds on:* P01-jobs, P02-store, P04-rta-transactions

#### P09-mail-out: Real email sending, bounces and unsubscribe (P0)

Mail really goes out through SMTP or a provider, statuses are true, campaigns are queued, and marketing mail honours unsubscribes.

**What it includes**

- Adapters behind the existing get_mailer():
  - SMTP (STARTTLS/SSL)
  - Resend, Postmark and Amazon SES over HTTP
  - mock, which stores status 'simulated' and never 'delivered'
- `send_email(db, firm_id, to, subject, html, text, category, reply_to=None, attachments=None)` enqueues `mail.send`, with per-provider throttling and retries.
- From is the platform sending domain with the firm's display name; Reply-To is the firm's email. A branded base template.
- Categories transactional and marketing. Marketing mail carries List-Unsubscribe and one-click unsubscribe (RFC 8058) with a public /unsubscribe/[token] page.
- A per-firm suppression list collects bounces, complaints and unsubscribes.
- Provider webhooks (/mail/events/{provider}) verify signatures, are idempotent, and update Message.status to sent, delivered, bounced, complained or opened.
- Campaign send becomes queued batches; no send loop runs inside a request. The greetings daily job uses the mailer.
- Channel registry (integrations/channels.py): email plus mock SMS and WhatsApp. Later packages register real channels.
- Engage pages show real delivery stats. Sample data and SimulatedNotice appear only when the mail mode is mock.
- Setup notes for SPF, DKIM and DMARC go in the deploy docs (via the integrator).

**Done when**

- The SMTP adapter delivers to a local aiosmtpd test server with correct From, Reply-To and List-Unsubscribe.
- A 5,000-recipient campaign request returns at once and is sent by jobs.
- A bounced webhook flips Message.status and suppresses the address. A forged signature gets 401.
- Unsubscribed addresses receive no marketing mail but still receive transactional mail.
- In mock mode the UI says 'simulated', never 'delivered'.

*Builds on:* P01-jobs

#### P10-audit: Audit log (P0)

An append-only record of who did what, from where, viewable by the owner and by each firm's partners.

**What it includes**

- `audit_events`: at, firm_id, actor_user_id, actor_role, impersonator_user_id, action, route, entity, entity_id, ip, user_agent, request_id, status_code, before JSON, after JSON.
- The migration revokes UPDATE and DELETE for the app role, or a trigger blocks them.
- Request-context middleware sets request.state.request_id (honouring X-Request-ID), the real client IP from trusted proxy headers, and the user from the cookie.
- Every POST/PUT/PATCH/DELETE is recorded automatically with the route template and path params, success or failure.
- Logins, failed logins and logouts are captured by route.
- `audit.record(db, request, action, entity, entity_id, before, after)` helper for explicit diffs in later packages.
- Redaction of password, otp, secret, token, PAN (masked) and account numbers.
- GET /audit (partner: own firm) and GET /admin/audit (owner: all), with filters and CSV export.
- Retention job: keep at least 1 year, configurable (default 3 years).

**Done when**

- Deleting a client produces an event with actor, IP and entity id, and the password body is never stored.
- Partner A cannot read firm B's events; staff cannot read the audit page.
- An UPDATE on audit_events through the app connection fails.
- CSV export matches the filters.

#### P11-auth-security: Session security, TOTP 2FA and login rate limits (P0)

Revocable sessions, 2FA for owners and partners, throttled logins, and branded logins bound to their firm.

**What it includes**

- `user_sessions` (jti, user_id, firm_id, created_at, last_seen_at, ip, user_agent, mfa_at, revoked_at) plus User.token_version. The JWT carries jti and version.
- current_user (deps.py) rejects revoked sessions, inactive users and inactive firms (audit H1). Logout revokes the session.
- A password change revokes the other sessions. Sign out everywhere. Sliding idle timeout. Session list UI.
- Login throttling stored in Postgres, per IP and per email+IP, with exponential backoff.
- Dummy argon2 verify for unknown emails (audit H6), check_needs_rehash, generic errors, password max 200, optional HIBP k-anonymity check.
- TOTP (pyotp):
  - enrol with QR, secret encrypted with crypto
  - verify; 10 recovery codes, hashed
  - required for owner and partner (configurable for staff, optional for investors)
  - a login second step with a short-lived challenge
  - reset by the owner, audited
- `require_recent_mfa(minutes)` dependency for sensitive actions, used later by the RTA credentials, billing and deletion packages.
- CSRF: middleware that checks Origin/Referer against an allowlist for unsafe methods. `__Host-` cookie and Secure in prod.
- Login accepts an optional firm slug and rejects users of another firm on a branded page.
- Sign-in screen: TOTP step, 'Forgot password' link to /forgot, 'Start free trial' link to /signup on the unbranded login, and the ARN/commission disclosure line on branded logins.
- Account pages for /my and /admin (password, 2FA, sessions). The office settings get Security and Password pages.

**Done when**

- After logout or a password change, the old cookie gets 401.
- Switching a firm off ends its users' sessions on the next request.
- The 9th failed login from one IP within 10 minutes is delayed or refused. Response time for unknown and known emails is within noise.
- An owner without TOTP is forced to enrol. A recovery code works once.
- A cross-origin POST without a matching Origin is refused.
- A user of firm A cannot sign in through /p/firm-b.

*Builds on:* P02-store

#### P12-deploy: Docker, CI and production deploy (P0)

Deployable images, CI that runs on a fresh database, a production compose with TLS, backups, and a safe owner bootstrap.

**What it includes**

- Before starting: the owner commits the current untracked code (audit C1).
- api/Dockerfile:
  - multi-stage python:3.13-slim with uv sync --frozen
  - non-root user
  - gunicorn with uvicorn workers and proxy headers
  - the same image runs the API, the worker (`python -m app.jobs.worker`) and a one-off migrate
- web/Dockerfile: Next standalone output on node 22, non-root. API_ORIGIN at runtime is documented.
- next.config.ts: security headers (HSTS, frame-ancestors 'none' except branded embeds, Referrer-Policy, Permissions-Policy, X-Content-Type-Options) and a CSP starting as Report-Only.
- docker-compose.prod.yml: api, worker, web and Caddy (automatic TLS, on-demand TLS 'ask' hook to /api/public/tls-allowed). Postgres is optional, for self-host only; managed Postgres in Mumbai is recommended.
- app/cli.py:
  - create-owner (prompts for the password)
  - rotate-data-keys
  - enqueue a job
  - check-config
- seed.py refuses to run when ENV=prod.
- conftest.py builds an ephemeral database, runs migrations and seeds through a fixture, so CI no longer needs the dev database.
- CI: ruff, pytest with a Postgres 16 service, 'alembic upgrade head on an empty DB then alembic check', tsc, eslint, next build, docker build. A deploy workflow pushes images on tag.
- Nightly pg_dump encrypted with age to S3 with retention; a quarterly restore-check script. A runbook covering RPO/RTO, the deploy order (migrate, then API and worker, then web) and DNS/SPF/DKIM.
- Config guardrails for prod (applied by the integrator in config.py):
  - refuse a weak or default JWT secret
  - refuse cookie_secure=false
  - refuse mock mail in prod
  - disable /docs

**Done when**

- `docker compose -f docker-compose.prod.yml up` serves the app over HTTPS locally (Caddy internal CA), with the worker processing jobs.
- CI is green from a clean checkout with no dev database.
- alembic upgrade on an empty database followed by alembic check shows no diff.
- Starting the API with ENV=prod and JWT_SECRET=change-me exits with a clear error.
- `python -m app.seed` with ENV=prod refuses to run.
- A restore check of last night's dump succeeds.

*Builds on:* P01-jobs

#### P13-observability: Monitoring, health checks and structured logging (P1)

Know when the platform or a tenant's data pipeline is broken before customers do.

**What it includes**

- JSON logs carrying request_id, user_id and firm_id. A slow-query log (over 500 ms) through SQLAlchemy events.
- Sentry for the API (FastAPI integration) and the web (instrumentation files). A PII scrubber removes PAN patterns, account numbers, emails and cookies.
- /api/health/live (process) and /api/health/ready (SELECT 1, alembic head matches, storage writable).
- Owner-only /api/health/deep:
  - NAV freshness
  - queue depth and the oldest queued job
  - dead jobs in the last 24 h
  - mail failure rate
  - firms with no RTA ingest in 7 days
- Public /status page from /api/status, showing component up or down plus an owner-posted incident note.
- Admin /admin/system page with the deep health.

**Done when**

- /ready returns 503 when the database is down.
- A raised exception reaches Sentry (test transport) with the PAN scrubbed.
- Deep health flags a NAV date older than 2 business days.
- The status page renders with no sign-in.

*Builds on:* P01-jobs

#### P14-brokerage-import: Brokerage file import (CAMS WBR77, KFintech MFSD205-208) (P0)

Real commission data in place of seed numbers.

**What it includes**

- Parsers driven by header profiles for WBR77 and MFSD205, 206, 207 and 208. Unknown columns are kept in raw JSON.
- No public column lists exist, so the first file of each layout opens a column-mapping step whose result is saved as a firm layout profile.
- `brokerage_lines`: firm, rta, arn, sub_broker, euin, amc, scheme_id, folio, client_id, txn_no, type (upfront/trail/incentive/clawback), rate, gross, tds, gst, net, period_from, period_to, paid_on, payment_ref, status (paid/unpaid/forfeited), dedupe_key.
- Lines are rolled up into the existing monthly `brokerage` table, replacing the seed rows for that period.
- Upload through stored_files plus a `brokerage.ingest` job (the kind RTA level 1 routes to). List by month and FY. Delete a batch.

**Done when**

- A synthetic WBR77 DBF and an MFSD206 XLSX import, and /business/brokerage totals match the lines.
- Re-import adds nothing.
- A new layout asks for a mapping once and remembers it.
- Clawbacks reduce net.

*Builds on:* P01-jobs, P02-store, P03-rta-readers, P06-scheme-master

#### P15-public-site: Public website and legal pages (P1)

A marketing home, pricing and the legal pages that Razorpay KYC and DPDP require.

**What it includes**

- A landing page at / in the product's own look (no competitor branding). Signed-in users are still sent to their home.
- A pricing page fed from a plan config in lib/legal.ts until billing exposes plans.
- Pages:
  - Terms (B2B; no transactions; accuracy depends on RTA/CAS; liability cap; suspension for non-payment; Indian law)
  - Privacy for agents
  - per-tenant investor privacy notice at /p/[slug]/privacy naming the MFD as Data Fiduciary
  - Data Processing Agreement
  - Refund/Cancellation
  - Grievance Officer
  - Security (hosting region, encryption, backups)
- Disclaimers: 'distributor, not an investment adviser' and the AMFI risk line.
- All legal text is marked DRAFT, with placeholders for entity, address, GSTIN and grievance officer.
- robots.ts and sitemap.ts.

**Done when**

- Every page renders without sign-in on phone and computer, in light and dark.
- /p/<slug>/privacy shows the firm's name and contact.
- Signed-in users at / still reach their home.
- tsc and lint pass.

#### P16-web-polish: Web routing and UX fixes (P1)

Remove dead links and misleading behaviour, and add the shared pieces later packages reuse.

**What it includes**

- not-found.tsx and error.tsx in the app style. loading.tsx for the office and /my.
- ReportScopeProvider reads and writes client_id and family_id in the URL, which fixes the client 'Reports' button.
- Shared ConfirmModal (components/confirm.tsx) to replace window.confirm.
- The /reports and /business index pages use a server redirect().
- /reports/opportunities redirects to /business/opportunities.
- Data freshness badge (components/freshness.tsx) showing the last NAV date and the last RTA import from /rta/summary, for the integrator to place in the shell.

**Done when**

- /clients/X → Reports opens the valuation for client X.
- An unknown URL shows the styled 404.
- ConfirmModal works as a bottom sheet on a phone.
- tsc passes.

### Wave 3

#### P17-rta-level2-inbound: RTA level 2: per-firm inbound mailbox (P0)

RTA mail forwarded by the agent, or fetched from their mailbox, is imported automatically.

**What it includes**

- Each firm gets an inbound address `<slug>-<random>@INBOUND_DOMAIN`, which can be rotated.
- Provider webhooks for Postmark inbound, Mailgun routes, SES through SNS (raw in S3), Resend inbound and generic raw MIME with HMAC. Signatures are verified; raw MIME is stored; processing is idempotent on Message-ID.
- IMAP polling for firms that prefer it: host, port, user and app password (encrypted), folder and sender filter.
- Polling runs every 15 minutes through the scheduler, tracks UID and UIDVALIDITY, and moves or labels processed mail.
- Sender allowlist (camsonline.com, kfintech.com, karvymfs.com plus firm additions), with the provider's SPF/DKIM verdict required.
- Gmail and Outlook forwarding-confirmation mails are shown to the agent with the confirm link. They are never auto-clicked.
- Attachments go to stored_files and then ingest_stored_file. Each attachment gets a status in the inbox log.
- Setup guide: forwarding filter steps, CAMS 'Schedule this job' (WBR2 with Exclude TICOB, WBR9, WBR49, WBR77; DBF; rolling 3 business days) and KFin DSS Subscription Services (MFSD307/311/313/205). A 'send test' that runs a synthetic file through the path.

**Done when**

- A raw MIME fixture with a password zip from camsonline.com posted to the webhook ends up as imported transactions in the right firm only.
- The same Message-ID posted twice is processed once.
- Mail from an unknown sender is held, not imported.
- IMAP polling against a local test IMAP server (or a mocked imaplib) imports new mail and skips mail it has seen.
- IMAP passwords are encrypted at rest and never returned by the API.

*Builds on:* P07-rta-level1, P02-store, P01-jobs

#### P18-rta-level3-mailback: RTA level 3: scheduled mailback requests behind an adapter (P1)

Store each agent's RTA mailback credentials safely and request files on a schedule. A mock adapter works end to end; the live adapters are clearly marked stubs.

**What it includes**

- `rta_credentials` per firm and RTA: registered email, CAMS mailback password, KFin DSS user id and password, self-extraction password.
- Credentials are encrypted, write-only, and editable by a partner only with recent 2FA. A consent tick is recorded with a timestamp.
- Schedules per firm:
  - report sets (CAMS WBR2 with Exclude TICOB, WBR9, WBR49, WBR77; KFin MFSD201/307, 211/311, 243/313, 205)
  - daily or weekly
  - rolling window of the last N business days, IST
  - time of day
- Adapter interface `request(report, period, zip_password, email) -> RequestResult(reference, status)`.
- MockMailback produces a synthetic file and hands it to ingest_stored_file, labelled simulated.
- CamsLive and KfintechLive raise LiveAdapterNotEnabled. Their docstrings say there is no official API, captchas must never be bypassed, and they may be enabled only with written RTA permission.
- The request's zip password is added to the firm's RTA password list.
- Request log: reference, status, expected arrival. Arrival is matched to inbound files by report code and period; no file within 36 h is flagged.
- UI states that live requests are not enabled and points to the RTA-side subscription setup as the supported route.

**Done when**

- A daily schedule in mock mode creates a request, a synthetic file and an imported upload, all labelled simulated.
- MAILBACK_MODE=live raises LiveAdapterNotEnabled and the UI says so.
- Credentials never appear in API responses, logs or audit 'after' payloads.
- Saving credentials without recent 2FA gets 403.
- A missing arrival after 36 h marks the request overdue.

*Builds on:* P07-rta-level1, P02-store, P01-jobs, P11-auth-security

#### P19-account-flows: Email verification, password reset and invites (P0)

Nobody types passwords for anyone else: invites, self-service reset and verified emails.

**What it includes**

- `email_tokens`: hashed token, purpose (verify/reset/invite/change_email), user_id, expires_at, used_at.
- POST /account/forgot always returns 200. A reset token lasts 30 minutes, is single use, and resetting revokes all sessions.
- Email verification lasts 24 hours and applies to new accounts and email changes.
- Invites (7 days) for partners, staff and investors replace typed initial passwords. On the invite page the user sets their own password and can enrol TOTP.
- Team and investor-logins settings get Send invite and Resend. Reset password is partner only; staff cannot reactivate a login a partner switched off.
- `create_invite(db, user, inviter)` is public for the admin and client packages.
- Pages: /forgot, /reset/[token], /verify/[token], /invite/[token].

**Done when**

- Forgot for an unknown email returns 200 and sends nothing.
- A used or expired token gets 400.
- A reset revokes the old sessions.
- An investor invited from settings can set a password and sign in.
- Staff calling the partner-only reset get 403.

*Builds on:* P09-mail-out, P11-auth-security

#### P20-alerts: Alerts: SIPs, maturities, stale data, renewals (P0)

The office learns each morning what needs action: bounces, stops, endings, maturities, expiring ARNs and stale feeds.

**What it includes**

- Alert engine with providers auto-discovered from services/alerts/providers.
- Alert rows: firm, client, kind, severity, dedupe_key, due_on, state (open/snoozed/done), assignee, payload.
- Built-in providers:
  - SIP bounce (sip_events)
  - SIP stopped or ceased
  - SIP ending within N days
  - missed SIP (no instalment in the expected window for its frequency)
  - ELSS lock-in ending
  - closed-ended/FMP maturity
  - ARN/EUIN expiry at 60/30/7 days
  - minor turning 18
  - stale data: no RTA file in N days per RTA, NAV stale, mailback overdue, inbound poll errors
  - KYC or nominee missing (light)
- Platform watchdog provider for the owner: dead jobs, NAV stale, mail failure rate.
- Daily per-firm run through the scheduler. Per-firm rule settings with thresholds and on/off.
- Email digest to partner and staff by preference. Optional investor mail for bounce or maturity, off by default.
- Office /alerts page with filters, snooze, done and assign. A bell component with a count. Investor /my/alerts.

**Done when**

- A bounce event yields exactly one open alert, even after the job runs twice.
- A monthly SIP with no instalment for 45 days raises missed SIP.
- A firm whose last CAMS file is 8 days old (threshold 7) raises a stale alert.
- Snoozed alerts reappear after the snooze date.
- The digest email lists the open alerts. Investors see only their own.

*Builds on:* P01-jobs, P05-rta-master-sips, P07-rta-level1, P09-mail-out

#### P21-billing: Razorpay subscription billing and plan limits (P0)

Agents pay monthly through Razorpay. Plans cap usage; failed or cancelled payment makes a firm read-only, never deleted.

**What it includes**

- Owner-managed `plans`: code, name, monthly price in paise excluding GST, and limits for clients, staff logins, investor logins, ARNs and storage MB, plus feature flags.
- `subscriptions` mirror Razorpay states: created, authenticated, active, pending, halted, cancelled, completed, paused, expired. Also trial_ends_at, current_start, current_end and grace_until.
- Tables `payments`, `webhook_events` (event_id unique, raw body) and `firm_billing_profiles` (legal name, address, state code, GSTIN validated by format and checksum).
- Razorpay adapter: live over httpx, plus mock. Create a subscription and open Checkout; upgrade, downgrade, cancel at period end.
- Webhook:
  - HMAC-SHA256 of the raw body
  - accepts the previous secret too after rotation
  - deduplicated on x-razorpay-event-id
  - `invoice.create` job enqueued for every captured charge, for the GST package
- Hourly reconcile job using the fetch API.
- Trial: 14 days without a card by default (configurable).
- States: trial and active have full access; pending shows a banner; halted, cancelled or expired after grace become read-only. Middleware blocks unsafe methods except auth, billing and export.
- Limits are enforced by `check_limit` plus a before_flush listener on Client, User and Arn inserts, returning 402 with an upgrade message. No router edits are needed.
- Owner plans page and MRR view.
- Monthly prices stay under ₹15k so the e-mandate needs no extra authentication.

**Done when**

- A webhook with a bad signature gets 400; a replayed event id is ignored.
- The halted event makes the firm read-only (POST /clients gets 402 or 423 while GET works). The activated event restores it.
- Adding a client beyond the plan limit gets 402.
- Reconcile fixes a missed webhook (mocked fetch).
- A charged event enqueues invoice.create.
- Everything works with BILLING_MODE=mock.

*Builds on:* P01-jobs, P09-mail-out, P10-audit

#### P22-consent: DPDP notice and consent (P0)

Investors see their MFD's notice and can give or withdraw consent per purpose; agents accept the Terms and DPA.

**What it includes**

- Per-firm notice versions built from a platform template: firm name, grievance contact, and the purposes portfolio display, communications, CAS processing and marketing.
- `consents`: subject (user or client), firm, notice_version, purpose, given_at, withdrawn_at, channel, ip, user_agent.
- An investor consent gate (component) on the first /my visit after each notice change. Withdrawal per purpose is as easy as giving consent.
- Withdrawing marketing consent adds the address to the mail suppression list.
- Office gate: partners accept the current Terms and DPA version, recorded.
- A consent receipt by email. Consent export for the firm.

**Done when**

- A new notice version forces the gate again.
- Withdrawing marketing consent stops campaign mail to that investor.
- Records are immutable apart from withdrawn_at.
- Partners cannot use the office until they accept the Terms.

*Builds on:* P09-mail-out, P11-auth-security

#### P23-data-lifecycle: Tenant export, deletion and data-principal requests (P0)

Firms and investors can take their data out and have it erased, on a documented timeline.

**What it includes**

- Firm export job: a ZIP of CSV and JSON covering clients, families, folios, transactions, sips, goals, other assets, brokerage, uploads metadata and, optionally, raw files.
- The ZIP goes to storage with a 24 h signed link and is emailed to the partner. Starting it requires recent 2FA.
- Investor 'download my data' for their own scope.
- `data_requests`: access, correction, erasure, grievance; status; due_at 90 days ahead. An office queue with notifications.
- Investor erasure anonymises the client (name, PAN, contacts, banks, nominees), deletes the login and keeps anonymised ledger rows only if a retention hold applies (configurable).
- Firm closure: request, then a read-only grace period (30 days by default), then a hard-delete job covering database cascade, storage prefix and sessions. One audit event is kept.
- Retention purge job: raw RTA/CAS files after 90 days (configurable), expired exports, old sessions and jobs.
- Backup expiry is documented.

**Done when**

- The export ZIP opens and its row counts match the database.
- After the grace period the hard delete leaves no rows with that firm_id and no storage objects.
- Investor erasure removes PII and the account can no longer sign in.
- Requests show their due dates, and overdue ones are flagged.

*Builds on:* P01-jobs, P02-store, P09-mail-out, P10-audit, P11-auth-security

#### P24-valuation: Valuation correctness and tax rules core (P0)

Past-date values, AUM history and redemption maths are right for real imported data. Tax classification rules live in one place.

**What it includes**

- build_book(as_on) uses nav_history, taking the nearest prior NAV. aum_history uses history too. Missing history triggers a backfill request, and the report says the value is provisional.
- Redemption proceeds use the actual amount paid, not units × NAV. Stamp duty is added to cost.
- Transactions marked reversed are excluded.
- A redemption larger than held units is counted as a data gap and exposed in /portfolio/summary as data_gaps.
- tax_rules.py:
  - fund tax class from the AMFI category and equity share: equity-oriented, specified MF (debt bought from 1-Apr-2023), other, hybrid by equity %, FoF under the July 2024 rules
  - holding-period thresholds by transfer date (12/24/36 months)
  - rate tables by sale date (STCG 15%→20%, LTCG 10%→12.5%, exemption ₹1L→₹1.25L from 23-Jul-2024)
  - cost inflation index table
- Negative or oversized limit values on /portfolio/transactions get 422.

**Done when**

- Valuation as on 31-Mar-2025 uses that day's NAV from history.
- A redemption with exit load uses the amount from the file.
- tax_rules classifies an aggressive hybrid as equity and a conservative hybrid fund bought in 2024 as specified MF, using the rules for its sale date.
- limit=-1 gets 422.

*Builds on:* P04-rta-transactions, P06-scheme-master

#### P25-business-mis: Business MIS: SIP mining, flows, targets, change of broker (P1)

The MIS an MFD expects in a back office, built on the new real feeds.

**What it includes**

- Dashboard: 30-day flows count agent-held money only and respect the ARN filter. Fix the link /business/breakup → /business/aum-breakup.
- SIP book:
  - running, new this month, forthcoming, ceased early, maturing, expired
  - clients with no SIP
  - the Missing SIP list
  - a SIP book trend
- AUM on any date, split by RTA as well as the existing cuts.
- Change of broker in and out from broker_changes.
- Redemption analysis and cross-sell (clients holding a single category).
- Targets per firm and ARN for each month (AUM, net sales, SIP book) against achievement.
- The statistics page loses the demo notice when the data is real.

**Done when**

- Dashboard flows exclude external and CAS transactions.
- SIP mining counts match fixture SIPs in every state.
- Change of broker lists TICOB-in folios.
- Targets show percent achieved.
- tsc passes.

*Builds on:* P04-rta-transactions, P05-rta-master-sips, P14-brokerage-import

#### P26-brokerage-recon: Brokerage reconciliation and rate cards (P1)

Show the agent what they should have earned against what they were paid, and where brokerage is being lost.

**What it includes**

- Rate cards per AMC, scheme or category, with effective dates, loaded from CSV (AMC rate letters) or edited by hand.
- Expected trail = daily AUM × rate / 365 per folio and scheme for the period. Expected upfront where a rate applies.
- Variance against received brokerage_lines by AMC, scheme and folio, with drill-down.
- Lost brokerage from folios moved away (TOCOB), redemptions and ARN changes.
- Yield (brokerage ÷ AUM), clawbacks, unpaid and forfeited lines. CSV export.
- Existing brokerage page extended with tabs.

**Done when**

- A fixture with a known rate and AUM gives expected trail within 1 rupee.
- A short-paid scheme shows a negative variance.
- A TOCOB folio appears under lost brokerage.

*Builds on:* P14-brokerage-import, P06-scheme-master

#### P27-planning: Goals, planning and calculators parity (P1)

Close the planning gaps found against Investwell, REDVision and IFANOW.

**What it includes**

- Goals use held=all for mapping and the dashboard, so external funds can be earmarked. /goals?client_id= filters.
- More goal kinds: vehicle, vacation, general. Map other assets by percent.
- Show the SIP and lumpsum needed to close a shortfall.
- New calculators: SIP step-up, cost of SIP delay, STP, SWP, lumpsum plus SIP, retirement with inflation and post-retirement withdrawals, insurance need (expense and HLV methods), and an income-tax regime comparison labelled as an estimate.
- Saved retirement cash-flow plan per client (planning.py), with a print view.

**Done when**

- An external fund can be mapped to a goal.
- /goals?client_id=X shows only X's goals.
- Calculator outputs match hand-computed cases in unit tests (SWP depletion, step-up FV).
- tsc passes.

#### P28-research-data: Fund research data: TER, AUM, rolling returns, risk, overlap (P2)

Fill the empty fact sheet and add the research views competitors show.

**What it includes**

- Scheduled loaders for TER and scheme AUM from AMFI's public disclosures. The source format is verified first; if no machine-readable feed exists, fall back to manual entry.
- Rolling returns (1, 3, 5 years). SD, Sharpe, Sortino, max drawdown, beta against the category average. Category quartile ranks. SIP returns.
- Overlap between 2 and 10 schemes from holdings: firm CSV, or an AMC monthly portfolio XLS parser for the largest AMCs.
- Comparison against the category average.
- Investor page views no longer trigger outbound mfapi calls; history fetches go to a throttled job.
- Remove the sample news placeholders.

**Done when**

- Risk ratios match a hand-computed fixture.
- Overlap of two fixture portfolios gives the expected percentage.
- An investor opening a scheme page triggers no synchronous HTTP call.

*Builds on:* P01-jobs, P06-scheme-master

#### P29-crm: CRM: leads, tasks, notes and service requests (P1)

Day-to-day relationship work inside the product.

**What it includes**

- Leads: prospect, source, stage, expected amount, next follow-up, convert to client.
- Tasks: assignee, due date, linked client or lead, status. A daily due-today digest email.
- Meetings and notes on a client timeline. These are internal and never returned on investor routes.
- Service requests from investors on /my: call back, update details, send a statement. They go to an office queue with status and email notices.
- A client timeline component for the integrator or client package to place.

**Done when**

- An investor cannot read notes or tasks (403/404).
- Converting a lead creates a client.
- A request raised on /my appears in the office queue and the investor sees its status change.

*Builds on:* P09-mail-out

#### P30-document-vault: Client document vault (P2)

Store KYC documents, policy copies and statements per client, visible to the office and, if shared, to the investor.

**What it includes**

- `documents`: firm, client, category (KYC, insurance, property, statement, other), title, stored_file_id, expiry, shared_with_investor, uploaded_by.
- Office upload on the client page through a component; investor upload and view on /my/documents.
- Expiry dates feed a reminder list.
- Size and type limits (PDF and images), stored encrypted at rest through storage.

**Done when**

- An investor sees only documents shared with them.
- Another firm gets 404.
- A 30 MB file is refused.

*Builds on:* P02-store

### Wave 4

#### P31-admin-console: Platform owner console and support access (P0)

Run the business: agent detail, suspension, invites, support access and platform metrics.

**What it includes**

- list_agents uses SQL aggregates, not build_book per firm.
- Agent detail: profile, ARNs, plan and subscription, usage against limits, last ingest, failed jobs, audit excerpt.
- Edit name, slug, colour and partner email.
- Suspend with a reason (shown at sign-in) and reactivate. Resend the partner invite. Reset a partner's 2FA (audited).
- Support access: the agent grants time-boxed access (24 h by default). The owner then impersonates in a session flagged with impersonator_id, read-only by default, with a banner, and every request audited.
- Logos move from data URLs to storage; the branding endpoint stores a file and returns its URL.
- Start a firm closure (lifecycle). Platform metrics: firms, trials, MRR, AUM tracked.

**Done when**

- Impersonation without an active grant gets 403. With a grant, write requests get 403 by default, and every request is audited with impersonator_id.
- A suspended firm's users see the reason and cannot sign in.
- The agent list loads 200 firms in under 1 second against the seed-scale data.

*Builds on:* P19-account-flows, P21-billing, P23-data-lifecycle, P11-auth-security, P10-audit, P02-store

#### P32-signup: Self-serve agent signup with ARN and approval (P0)

An MFD signs up alone, verifies their email, submits an ARN, and starts a trial after owner approval.

**What it includes**

- Public /signup collects:
  - firm name, name, email, mobile, state, optional GSTIN
  - ARN (ARN-\d+ format, unique on the platform), ARN valid till, optional EUIN
  - password
  - acceptance of Terms and DPA (recorded through consent)
- Optional Cloudflare Turnstile widget. Rate limited.
- Email verification, then ARN card PDF upload, then the firm sits in pending_review.
- Owner queue /admin/approvals: details, ARN card, a link to the AMFI ARN search for a manual check, approve or reject with a reason (emailed).
- On approval a trial subscription and the partner account are activated.
- Onboarding checklist: branding, ARNs, RTA passwords, inbound mailbox, first upload, invite staff, investor invites.

**Done when**

- The full flow works from signup through verify, upload, approve and first sign-in with an active trial.
- A duplicate ARN is refused.
- A rejected applicant receives an email and cannot sign in.
- Signup is throttled per IP.

*Builds on:* P19-account-flows, P21-billing, P22-consent, P02-store, P09-mail-out

#### P33-gst-invoices: GST tax invoices for subscriptions (P0)

A compliant, numbered GST invoice for every subscription charge.

**What it includes**

- Handler for `invoice.create`, which runs on every captured payment.
- Invoice numbering: consecutive per financial year, at most 16 characters (e.g. MO/26-27/000123), from a locked sequence, never reused.
- Supplier details from config (legal name, address, GSTIN, state code). Recipient from the firm billing profile.
- Place of supply; CGST 9% + SGST 9% within the state, IGST 18% across states. SAC from config.
- Amount in words. A PDF with a signature block.
- Credit notes for refunds.
- Monthly GSTR-1 CSV for the owner (B2B with GSTIN; B2C).
- Invoices are emailed and kept 72 months; they are excluded from tenant deletion.

**Done when**

- Numbers have no gaps or duplicates under concurrent creation.
- A same-state buyer gets CGST+SGST; another state gets IGST.
- The GSTR-1 CSV totals match the invoices.
- Deleting a firm keeps its invoices.

*Builds on:* P21-billing, P09-mail-out, P01-jobs

#### P34-tax-reports: Capital gains with grandfathering, Schedule 112A and tax package (P0)

Capital gains output an investor or CA can file from.

**What it includes**

- Realised gains use tax_rules. Grandfathering for equity bought before 1-Feb-2018 uses the NAV on 31-Jan-2018 from history. Indexation applies where allowed.
- Unrealised gains split ELSS locked or free, and short or long term.
- Schedule 112A export, ISIN-wise, in the ITR layout. A CG schedule summary.
- Tax package: summary plus detailed XLSX and CSV.
- Investor routes use held=all for net-worth and SIPs.
- The 'not tax advice' wording is kept.

**Done when**

- A 2016 equity buy sold in 2025 uses max(cost, min(FMV, sale)) and matches a hand computation.
- The 112A CSV columns match the ITR utility layout.
- The investor net-worth report equals /wealth.

*Builds on:* P24-valuation, P06-scheme-master

#### P35-white-label-domains: Custom domains and per-tenant app identity (P1)

Each agent's clients use the agent's own domain, title and icon, over TLS.

**What it includes**

- `firm_domains`: hostname (unique), TXT verification token, verified_at, tls_status. A DNS verification job (dnspython). Optional `<slug>.PLATFORM_DOMAIN` subdomains.
- /api/public/tls-allowed?domain= for Caddy on-demand TLS. /api/public/brand-by-host.
- web/src/proxy.ts:
  - resolves the host to a firm and serves the branded sign-in at / and /login
  - a server-side cookie gate for /admin, the office and /my (audit M10)
  - passes the slug to login
- manifest.ts with per-tenant title and icons (PWA install). Branded p/[slug] layout with generateMetadata. The brand colour is not left in localStorage between users.
- An allowed-origins helper for CORS built from verified domains.
- Branding settings page with domain setup steps.

**Done when**

- An unverified domain is refused by tls-allowed.
- A verified domain serves the firm's sign-in and manifest name.
- Unauthenticated /admin redirects server-side.
- A user of another firm cannot sign in on that domain.

*Builds on:* P11-auth-security, P12-deploy

#### P36-client-management: Client management: fixes, families, bulk import, segments (P0)

Fix the client-area security bugs and add the management features MFDs expect.

**What it includes**

- Investors never receive internal notes.
- Portal-login set and reset is partner only, with an invite button using create_invite.
- Validation: EmailStr, max lengths, LIKE wildcards escaped. PAN search is exact when q is a full PAN.
- Remove bse_*, nse_* and mandates from responses and types.
- Bank accounts: add, edit, delete (masked). Nominee and joint holder view.
- Families page: create, rename, set head, move members.
- Bulk client import from CSV or XLSX with preview, PAN dedupe and an error report.
- Segments with AND/OR rules (AUM, category, SIP status, city, age, tags), saved segments, bulk tag, bulk family, CSV export.
- The client page embeds the CRM timeline and documents components, and uses ConfirmModal.

**Done when**

- The investor GET /clients/{own id} has no notes field.
- Staff calling POST /clients/{id}/portal-login gets 403.
- A 300-character email gets 422, not 500.
- Importing a CSV with one duplicate PAN shows it in the preview and creates none.
- A segment rule returns the expected clients.

*Builds on:* P19-account-flows, P29-crm, P30-document-vault, P05-rta-master-sips, P16-web-polish

#### P37-team-hierarchy: Branches, RMs, sub-brokers, roles and permissions (P1)

Larger MFD firms can split their book by branch, RM and sub-broker and limit what each login can see and do.

**What it includes**

- Branches and sub-brokers (code from RTA SUBBROK and ARN). RM users. `client_assignments` (client → RM, sub-broker, branch).
- Custom roles with view, edit, delete and export rights per menu.
- access.py:
  - `visible_client_filter(user)`, applied centrally by the integrator in deps.client_scope
  - `require_perm(menu, right)`
- AUM and brokerage by RM, sub-broker and branch.
- Assignment page with bulk assign.

**Done when**

- An RM sees only assigned clients in /clients, reports and the dashboard.
- A role without export gets 403 on CSV endpoints.
- Partners still see everything.

*Builds on:* P11-auth-security, P10-audit

#### P38-other-holdings: Insurance, FDs, small savings and other holdings (P2)

Track insurance and fixed-income holdings properly, with maturity and renewal reminders.

**What it includes**

- Insurance policies (life, health, motor): insurer, policy number, premium, frequency, next due date, sum assured, maturity, money-back schedule.
- FD, RD, bonds and postal schemes with rate and compounding, giving accrued value and maturity.
- PPF, EPF and NPS balance snapshots. Gold and real estate entered by hand. Shares and ETFs with manual prices.
- A daily job writes derived values into OtherAsset snapshot rows, so /wealth and net worth reflect them with no change to wealth.py.
- Alert provider for premium due and maturity.
- Investor /my/assets page and an office book of policies and maturities.

**Done when**

- An FD at 7% compounded quarterly accrues correctly.
- Its value appears in /wealth after the job runs.
- A premium due in 7 days raises an alert.

*Builds on:* P20-alerts, P01-jobs

#### P39-whatsapp-sms: WhatsApp sharing and BSP/SMS adapters (P2)

Agents share reports and greetings on WhatsApp now, with an adapter ready for a business API provider.

**What it includes**

- Click-to-chat share (wa.me with prefilled text and a signed link to a report or statement). Works with no provider.
- WhatsApp BSP adapter (Meta Cloud API, Gupshup or AiSensy): mock plus a clearly marked live stub. Registry of Meta-approved template names. Opt-in records are required. A delivery-status webhook updates Message.status. Registered in the channels registry.
- SMS DLT adapter stub (entity id, template id) with a mock.

**Done when**

- A campaign on the WhatsApp channel in mock mode records 'simulated'.
- A client without opt-in is skipped.
- The share link opens wa.me with the encoded text.

*Builds on:* P09-mail-out

#### P40-risk-model: Risk profiling, model portfolios and drift (P2)

A scored risk questionnaire, category-level model portfolios, and alerts when a client drifts from theirs.

**What it includes**

- Questionnaire builder with a scored default and 5 profiles. The investor completes it on /my or the office fills it in. Review frequency and expiry. Status report: pending, link sent, submitted, expired.
- Model portfolios as category weights per profile, defined by the firm. Variance of actual allocation against the model. Drift alert provider (over X% drift; review due).
- HealthView X-ray extended. Fix detected_sips ignoring arn_id.

**Done when**

- Scores map to the right profile.
- An expired profile raises a review-due alert.
- Variance for a fixture portfolio is correct.

*Builds on:* P20-alerts, P24-valuation

#### P41-compliance-reports: Compliance and data-quality reports (P2)

Lists that keep an MFD's book clean and inspection-ready.

**What it includes**

- Reports:
  - PAN missing
  - KYC not validated
  - nominee missing or opt-out not recorded
  - folio email or mobile mismatched with the client
  - minors near majority
  - transactions without EUIN
  - ARN or EUIN expired
  - duplicate PANs or clients
  - folios without PAN
  - unit mismatch against the RTA AUM feed
- Each report has an export and a link to the client.

**Done when**

- Each report returns the fixture clients that violate it and no others.
- CSV export matches.

*Builds on:* P05-rta-master-sips, P07-rta-level1

#### P42-corrections: Portfolio corrections: manual edits, transmission, merge (P1)

Agents fix what the feeds get wrong without asking support.

**What it includes**

- Add or edit manual transactions with a lock flag that later imports never override.
- Transmission/gifting tool: re-map a switch or redemption-plus-purchase pair as a transfer that keeps the original cost and date (FIFO).
- Merge duplicate clients (move folios, goals, family, logins) and demerge. Move a folio between clients. Flip a folio's held_via between agent and external.
- Every change is journaled with before and after (audit.record) and can be undone.

**Done when**

- A gifted holding keeps its original cost basis in capital gains.
- Merging two clients leaves no orphan rows.
- Undo restores the previous state.
- A locked transaction survives re-import.

*Builds on:* P04-rta-transactions, P10-audit, P24-valuation

### Wave 5

#### P43-pdf-statements: Branded PDF statements and scheduled report emails (P1)

Server-made, branded, optionally PAN-protected PDFs sent on a schedule.

**What it includes**

- A pure-Python PDF renderer (no system libraries, so the Docker image is unchanged).
- Statements: valuation, transactions, capital gains, tax package, goal status, SIP and net worth.
- Branding: logo, colour, firm name, ARN and disclaimer. Optional PDF password set to the PAN.
- Report schedules per client, family or segment: report set, frequency (monthly, quarterly, yearly, FY end), next run. A job renders the PDFs and emails them as attachments.
- A download component, and /my/statements for investors.

**Done when**

- A valuation PDF opens only with the PAN as password and shows the firm's logo.
- A monthly schedule emails the attachment once per period.
- An investor can download only their own statements.

*Builds on:* P34-tax-reports, P27-planning, P09-mail-out, P01-jobs, P02-store

#### P44-investor-portal: Investor portal completion (P1)

Investors get the pages competitor apps have: SIPs, tax, profile and notifications.

**What it includes**

- /my home tidied: no 'Fetch with OTP' when it is mock; adviser card with ARN disclosure; alerts count.
- /my/sips: active, ceased and bounced SIPs.
- /my/tax: capital gains and 112A download.
- /my/profile: KYC status, nominees, masked banks, contact. 'Request a change' raises a CRM service request.
- Transactions page filters by SIP.

**Done when**

- An investor sees only their own (or their family's, if head) data on every new page.
- A profile change request appears in the office queue.
- Pages work on a phone and in dark mode.

*Builds on:* P34-tax-reports, P29-crm, P22-consent, P11-auth-security, P20-alerts

#### P45-payouts-commission-invoices: Sub-broker payouts, RM incentives and AMC commission invoices (P2)

Pay the agent's network correctly, and let GST-registered MFDs invoice AMCs for commission.

**What it includes**

- Payout categories and a rule master with effective dates. Monthly processing from brokerage_lines by sub-broker. GST stripped (×100/118) where applicable. Verify, post, and a payment detail report.
- RM incentive: a percentage per client, with separate rates before and after assignment.
- Commission tax invoices to AMCs per month from brokerage lines and the MFD's GSTIN, with the MFD's own invoice series.

**Done when**

- A fixture month computes the payout per rule, including the GST strip.
- A posted month cannot be reprocessed without a reversal.
- The AMC invoice totals equal the brokerage lines.

*Builds on:* P37-team-hierarchy, P14-brokerage-import, P26-brokerage-recon

#### P46-pii-encryption: Field-level encryption of PAN and bank account numbers (P1)

PAN and account numbers are unreadable in a database dump, and exact-match lookups still work.

**What it includes**

- Deterministic AES-SIV TypeDecorator for PAN (exact-match equality keeps working) and a randomised type for account numbers, holding the full number with last 4 kept in clear.
- Data migration script, batched and resumable. Key-rotation path.
- Masking in every API response that is not the owner's own record.

**Done when**

- Raw SQL shows ciphertext.
- RTA and CAS imports still match clients by PAN.
- Re-running the migration script is a no-op.
- The full suite passes.

*Builds on:* P36-client-management, P02-store, P04-rta-transactions, P05-rta-master-sips, P08-cas

## Left out on purpose

- Online transactions: BSE StAR MF / BSE 2.0, NSE NMF/Invest, MFU, UCC/IIN creation, mandates, carts and order tracking. The owner excluded these. Leftover orders/mandates tables and bse_/nse_ fields are removed from API responses in P36.
- Digital onboarding and KYC execution (video KYC, DigiLocker, eKYC). These exist to transact and need KRA/exchange access. We only store KYC status from RTA feeds.
- Captcha solving or scripted portal logins to CAMS/KFintech (e.g. OCR on the DSS captcha). This is bot-detection circumvention and against the portals' terms. Level 3 live adapters stay stubs until the RTAs give written permission; the supported route is RTA-side scheduled subscriptions plus level 2 inbound mail.
- Live MF Central OTP/QR CAS fetch through a third-party API (suspended since Sept 2025) and Account Aggregator (closed to plain MFDs). Only a stub for the firm's own MF Central credentials is kept, clearly marked.
- Native white-label iOS/Android apps in this plan. A per-tenant PWA (P35) covers install-to-home-screen; native apps are an open question.
- Loan against mutual funds (Volt etc.) and the non-MF product marketplace (MIDASX). These are referral or transaction businesses outside a data visualiser.
- Scheme Buy/Hold/Sell calls, robo-advice and AI tactical allocation. They are advice an MFD (not an RIA) should not publish as a product. Model portfolios are category-level and firm-defined only (P40).
- AI features: support chatbot, meeting transcription, Digi Avatar videos, ML 'at-risk client' scoring. Rule-based missed-SIP/bounce alerts (P20) cover the useful part.
- Imports from other platforms' proprietary books (NJ/Prudent), BLISS insurance, broker contract notes and PMS/AIF provider PDFs. These have low priority and no format specs; they can come back as later packages.
- IP whitelisting, SAML/OIDC SSO and ISO 27001 certification. These are enterprise-tier items and processes, not code. VAPT is listed as an owner decision.
- GST e-invoicing (IRN). Only needed above ₹5 crore turnover.
- Live SMS sending. DLT registration is required first; P39 ships an adapter stub and mock.
- Global investing (US stocks) and printed marketing material and label maker. These are outside the product's scope.

## Questions still open for you

You answered commits, hosting, pricing and level 3. These remain. None of them blocks the build: each one has a safe default until you decide.

- About 75% of the product (routers, services, three of four migrations, web office pages) is untracked in git (audit C1). May we commit it as-is as the baseline before packages start in parallel?
- Hosting: which provider and region? AWS Mumbai (ap-south-1) with managed Postgres plus PITR is recommended for data residency and buyer expectations. What monthly infrastructure budget?
- Pricing: tiers and limits (by client count or by AUM like Investwell)? Monthly only, staying under the ₹15k e-mandate limit, or annual too? Trial length? Card upfront, or no card?
- Legal entity, GST registration and GSTIN, SAC code and supplier address for invoices. Will a CA sign off the invoice format and a lawyer draft or approve the Terms, Privacy, DPA, Refund policy and the Grievance Officer name?
- Email provider (Resend, Postmark, SES or plain SMTP) and the sending and inbound domains. Should level 2 be mainly provider inbound forwarding or IMAP polling? IMAP on Gmail needs app passwords or Google OAuth app verification.
- Level 3: are you willing to store agents' RTA portal passwords at all? Will you seek written permission from CAMS and KFintech before any live request automation is enabled? Without it, L3 stays mock and the product steers agents to RTA-side subscriptions.
- Can you get one real, anonymised file of each type (CAMS WBR2/WBR9/WBR49/WBR77, KFintech MFSD201/307/211/243/205/206, plus a real password zip) from a friendly MFD? Column names are unverified and nothing should go live without them.
- Agent approval: is a manual AMFI ARN check by you acceptable, or do you want any automation? Does the trial clock start at signup or at approval?
- One investor served by two agents on the platform: separate logins per firm (email unique per firm), or one identity with memberships? This changes login and the users table.
- Custom domains: Caddy on-demand TLS on your own server, or Cloudflare for SaaS / Vercel domains? Also offer free `<slug>.yourdomain` subdomains?
- Native white-label mobile apps (an Expo port, like the simplystock-mobile approach) as a paid add-on, or PWA only?
- WhatsApp: which BSP (Meta Cloud API direct, Gupshup, AiSensy)? One platform WABA or one per agent? Who pays conversation fees?
- Market data: will you license index TRI data (NSE Indices) for benchmark comparison and a price feed for shares/ETFs, or stay with category averages and manual prices?
- Retention: how long are a cancelled firm's data and raw RTA files kept? Do MFD record-keeping obligations require keeping anonymised transaction history after an investor's erasure request? Needs a legal view.
- Support access: may platform staff ever see tenant data without an explicit, time-boxed grant from the agent (e.g. for urgent incidents)?
- Is it OK to drop the legacy orders/mandates tables and the bse_/nse_ client columns in a migration?
- Do you want a yearly VAPT by a CERT-In-empanelled auditor before launch? Larger MFDs and AMCs often ask for it.

## Feature comparison

| Feature | Area | Here | Note |
|---|---|---|---|
| AI at-risk client detection | Alerts | Left out | Replaced by rule-based missed-SIP alerts. |
| Alerts: SIP bounce/stopped/ending | Alerts | Missing (planned) | Only a 'SIPs ending' dashboard card. |
| Alerts: FD/bond/FMP maturity, insurance renewal | Alerts | Missing (planned) |  |
| Alerts: stale data (no feed, stale NAV) | Alerts | Missing (planned) |  |
| Alerts: ARN/EUIN renewal, minor turning major, review due | Alerts | Partial | ARN expiry is shown on the ARN page only. |
| AUM dashboard, growth and breakup (AMC, category, scheme, client, family, ARN) | Business | Have | The dashboard's 30-day flows count external money (bug). |
| Opportunities / cross-sell lists | Business | Have | The page appears twice (duplicate route). |
| Sub-broker payouts and RM incentives | Business | Missing (planned) |  |
| Commission GST invoices to AMCs and advisory fee bills | Business | Missing (planned) |  |
| AUM by RM/sub-broker/branch, as on any date | Business | Missing (planned) |  |
| Brokerage reconciliation, expected vs received, per-scheme rate card, lost brokerage | Business | Missing (planned) |  |
| Net sales and targets vs achievement | Business | Missing (planned) |  |
| Change of broker in/out | Business | Missing (planned) |  |
| Brokerage analytics (by AMC/scheme/client/ARN, trail vs upfront, yield) | Business | Partial | Seed data only. |
| SIP mining (running, new, ceased early, maturing, no-SIP clients) and Missing SIP | Business | Partial | There is only a 'SIPs ending' card. |
| AI support chatbot / meeting transcription | CRM | Left out |  |
| CRM: leads, tasks, meetings, follow-ups, client notes timeline | CRM | Missing (planned) |  |
| Service requests from investors (call back, update details) | CRM | Missing (planned) |  |
| Merge/demerge duplicate clients; move a folio between clients | Clients | Missing (planned) |  |
| Client segments (AND/OR rules), custom columns and bulk actions | Clients | Missing (planned) |  |
| Document vault per client | Clients | Missing (planned) |  |
| Wide client master (KYC, FATCA, nominee, guardian, joint holders, bank, tags) | Clients | Partial | Basic profile only. Banks are read-only in the UI. Internal notes leak to investors. |
| Family management with family head | Clients | Partial | Families can be created only from Add client. There is no management page. |
| Self-serve agent signup with ARN and approval | Commercial | Missing (planned) |  |
| Subscription billing, plan limits, trial | Commercial | Missing (planned) |  |
| GST tax invoices to agents | Commercial | Missing (planned) |  |
| Public website and legal pages (terms, privacy, DPA, refunds, grievance) | Commercial | Missing (planned) |  |
| Platform owner console (agent detail, suspend, support access) | Commercial | Partial | A single page with an on/off switch. |
| Compliance reports (PAN/KYC/nominee missing, contact mismatch, EUIN) | Compliance | Missing (planned) |  |
| DPDP notice and consent with withdrawal | Compliance | Missing (planned) |  |
| Tenant data export and deletion; data-principal requests | Compliance | Missing (planned) |  |
| Imports from other platforms (NJ/Prudent books, BLISS insurance, PMS/AIF PDFs, contract notes) | Data in | Left out | Deferred. See excluded. |
| Password-protected zip mailback files (incl. AES) and several stored zip passwords per firm | Data in | Missing (planned) | Zip files are rejected at rta_import.py:184. |
| DBF / XLS / XLSX feed formats | Data in | Missing (planned) | Any file containing NUL bytes, which includes every DBF, is rejected. |
| Automatic ingest from forwarded RTA mail (dedicated inbox per firm) | Data in | Missing (planned) | Today this is a global watched folder, which leaks files between tenants (audit C2). |
| Scheduled mailback requests and subscriptions | Data in | Missing (planned) | The RTAs support scheduled subscriptions on their own portals. There is no official API, and their portals use captchas. |
| Investor master feed (WBR9 / MFSD211/311): address, DOB, bank, nominee, joint holders, guardian | Data in | Missing (planned) |  |
| SIP/STP/SWP registration feed (WBR49 / MFSD243/313/230/227/229/231) | Data in | Missing (planned) | Only seed.py writes to the sips table. |
| Brokerage file import (WBR77, MFSD205/206/207/208) | Data in | Missing (planned) | Brokerage numbers come only from the seed. |
| Demat CAS (NSDL/CDSL) import | Data in | Missing (planned) |  |
| Bulk client import (xls/csv) | Data in | Missing (planned) |  |
| Transmission/gifting correction (switch re-mapped to a transfer that keeps cost) | Data in | Missing (planned) |  |
| Upload of RTA transaction feeds (CAMS WBR2, KFintech MFSD201/307) | Data in | Partial | The upload takes delimited text only. Column aliases were written from memory, and reversals, TICOB rows and SOM/SIM mergers are not handled. |
| Opening balances / AUM feed (MFSD203, closing balance) and unit reconciliation | Data in | Partial | Reconciliation runs only when the file carries a CLOS_BAL column. With no opening balance, redemptions of earlier units are dropped. |
| Mapping RTA scheme codes (AMC+PRODCODE / FMCODE) to AMFI schemes, with all ISINs | Data in | Partial | Only the first ISIN is kept. Name matching is exact, and the product code is ignored. |
| Automatic daily NAV refresh | Data in | Partial | Runs only from a manual CLI. There is no scheduler. |
| CAS PDF import for held-away funds (CAMS/KFin) | Data in | Partial | Works today, but a repeat upload double-counts: the dedupe key uses row position and each period adds a new opening lot. Folios do not merge with RTA folios. |
| CAS fetch via MF Central OTP/QR | Data in | Partial | Mock only. The third-party API has been suspended since Sept 2025, and the UI oversells it. |
| Bulk/manual transactions for MF and other assets; lock against RTA overwrite | Data in | Partial | Only manual external lots can be added. There is no edit and no lock. |
| Article library and branded creatives | Engagement | Have |  |
| Scheduled emailing of reports (valuation, CG, tax package) | Engagement | Missing (planned) |  |
| WhatsApp: share, BSP templates, campaigns | Engagement | Missing (planned) |  |
| SMS | Engagement | Missing (planned) | Needs DLT registration. |
| Birthday/anniversary greetings | Engagement | Partial | The job runs only by hand, and email is mock. |
| Email campaigns with audience | Engagement | Partial | Mock sending that shows a false 'delivered'. |
| Multiple ARNs per firm with EUIN and expiry | Firm | Have |  |
| Hierarchy (branch/RM/sub-broker) with custom roles and per-menu permissions | Firm | Partial | Only partner and staff roles exist. |
| Investor portal: net worth across platforms, family switch | Investor | Have |  |
| Investor tax/CG statement and downloads | Investor | Missing (planned) |  |
| Investor profile/KYC/nominee view and notifications | Investor | Missing (planned) |  |
| Loan against MF | Other assets | Left out |  |
| Insurance policies (premiums, renewals, money-back) | Other assets | Partial | Manual value snapshot only. |
| FD/bond/postal/PPF/EPF/NPS with maturity and accrual | Other assets | Partial | Manual value snapshot only. |
| Stocks/PMS/AIF tracking | Other assets | Partial | Manual value only. There is no price feed. |
| Model portfolios, variance in allocation, rebalancing drift alerts | Planning | Missing (planned) |  |
| Risk profiling questionnaire with status and expiry | Planning | Partial | Only a risk_profile text field. |
| Goal planning with holdings mapped to goals | Planning | Partial | External funds cannot be mapped (agent-only scope). /goals ignores client_id. |
| Financial planning: retirement cash flow, insurance need | Planning | Partial | Calculators only. |
| Calculators: SIP, step-up, delay, STP, SWP, lumpsum+SIP, retirement | Planning | Partial | Step-up, delay, STP and SWP are missing. |
| Background job scheduler | Platform | Missing (planned) |  |
| Real email sending with bounces and unsubscribe | Platform | Missing (planned) |  |
| Docker/CI/deploy, backups | Platform | Missing (planned) |  |
| Monitoring, health checks, status page | Platform | Partial | The health check returns {ok:true} without checking anything. |
| Portfolio valuation with XIRR/CAGR, by category and AMC | Reports | Have |  |
| Family / consolidated portfolio | Reports | Have |  |
| Transaction statement | Reports | Have |  |
| ELSS lock-in and closed-ended maturity report | Reports | Have |  |
| Net worth with other assets and liabilities | Reports | Have | The net-worth report uses agent-only scope, so it disagrees with /wealth. |
| ITR-ready export: Schedule 112A, tax package, export to tax software | Reports | Missing (planned) |  |
| As-on-date valuation and AUM history | Reports | Partial | Past dates are valued at today's NAV or the last transaction NAV. |
| Realised capital gains (ST/LT) | Reports | Partial | No 31-Jan-2018 grandfathering. Every hybrid is treated as equity, and the post-2023 debt and July-2024 rules are not applied. |
| Unrealised / notional gains with ELSS locked or free | Reports | Partial | Notional gains exist. There is no ELSS locked/free split and no grandfathering. |
| SIP/STP/SWP register | Reports | Partial | The report exists, but the table has no write path for real data. |
| Portfolio health / X-ray | Reports | Partial | Market cap figures are estimated. |
| Branded, password-protected PDF statements | Reports | Partial | window.print only. |
| Buy/Hold/Sell scheme calls | Research | Left out | Advice boundary for an MFD. |
| Scheme explorer, NAV chart, compare | Research | Have |  |
| Benchmark comparison per scheme or portfolio | Research | Missing (planned) | Needs index TRI data. See open questions. |
| Scheme overlap (stock level) | Research | Missing (planned) |  |
| Rolling returns and risk ratios | Research | Missing (planned) |  |
| Fact sheet data (TER, AUM, manager, exit load, riskometer) | Research | Partial | The fields exist but are empty. |
| Fund screener / top schemes | Research | Partial | Filters exist. There is no ranking. |
| IP whitelisting and SSO | Security | Left out | Enterprise tier, later. |
| Two-factor authentication | Security | Missing (planned) |  |
| Password reset, email verification, invites | Security | Missing (planned) |  |
| Session revocation, sign out everywhere, firm deactivation ending sessions | Security | Missing (planned) |  |
| Audit trail | Security | Missing (planned) |  |
| Online transactions (BSE StAR MF, NSE NMF, MFU), mandates, order tracking | Transactions | Left out | Excluded by the owner. |
| Digital onboarding/KYC (video KYC, DigiLocker, UCC/IIN creation) | Transactions | Left out | Tied to transacting. |
| White-labelled native iOS/Android apps | White label | Left out | A PWA is planned instead. See open questions. |
| Branded sign-in link, logo and colours | White label | Have |  |
| Custom domain with TLS and per-tenant title/manifest | White label | Missing (planned) |  |
