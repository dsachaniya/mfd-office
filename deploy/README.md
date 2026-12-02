# Running MFD Office in production

Hosting decision: AWS Mumbai (ap-south-1). Investor data stays in India.

| Part | Simple path (one EC2 host) | Grown-up path (ECS Fargate) |
| --- | --- | --- |
| Database | RDS Postgres 16, Multi-AZ, point-in-time recovery | same |
| Files (statements, RTA files) | S3, `STORAGE_MODE=s3`, versioning on | same |
| API, worker, web | `docker-compose.prod.yml` on one EC2 instance | three ECS services from the same images |
| TLS | Caddy in the compose file (Let's Encrypt, on-demand for firm subdomains) | ALB + ACM certificate (wildcard for firm subdomains) |
| Secrets | `deploy/.env.prod`, mode 600, on the instance | SSM Parameter Store / Secrets Manager, injected into the task |
| Images | built on the host, or pulled from ECR | ECR, pushed by `.github/workflows/deploy.yml` on a `v*` tag |

Self-hosting Postgres in the compose file (`--profile selfhost`) works, but then backups, failover and
upgrades are yours. Prefer RDS.

## The images

- **API** (`api/Dockerfile`): Python 3.13, non-root user `app` (uid 10001). One image, chosen by its command:
  - `api` (default): gunicorn with uvicorn workers on :8000. `WEB_CONCURRENCY` processes (default 2 per CPU, at most 8).
    It trusts `X-Forwarded-For/-Proto` only from `FORWARDED_ALLOW_IPS` (compose sets `*`, because only Caddy can
    reach it; on ECS set the VPC range).
  - `worker`: `python -m app.jobs.worker --concurrency $WORKER_CONCURRENCY` (default 4). SIGTERM lets running jobs
    finish for `JOBS_GRACE_SECONDS`; exit code 75 means "restart me" (a job would not stop), which the
    restart policy does. Run at least one; two or more is fine (jobs are claimed with row locks, schedules
    run on one leader).
  - `migrate`: `alembic upgrade head`, then `check-config` confirms the database is at head. Exits.
  - `cli <command>`: `python -m app.cli …` (below).
  Every command except `cli` first runs `python -m app.cli check-config --no-db` and stops with exit 78 and
  a list of problems when the settings are unsafe for `ENV`.
- **Web** (`web/Dockerfile`): Next standalone server on node 22, non-root user `web`, :3000.
  `API_ORIGIN` (default `http://api:8000`) is needed **both at build time and at run time**:
  - build: Next fixes the `/api/*` rewrite into the build. Behind Caddy or the ALB, `/api/*` goes straight
    to the API, so the rewrite matters only when web is reached directly;
  - run time: the web server calls the API itself to find the firm behind a white-label host (firm
    subdomains and verified custom domains), and for the `/p/<slug>` sign-in branding and the app
    manifest (`web/src/tenant.ts`). Without it those calls go to localhost inside the container, fail, and
    every firm host shows the platform's pages. The image keeps the build value as its default and
    compose sets it on the `web` service; on ECS put the API's **internal** address (service discovery
    or an internal ALB) in the web task definition's environment.

  `PLATFORM_HOSTS` (comma list of the platform's own host names besides `NEXT_PUBLIC_SITE_URL`'s, never
  treated as a firm's) is read at run time too; compose takes it from the shell or the `.env` beside the
  compose file. `EMBED_FRAME_ANCESTORS`, `CSP_REPORT_URI` and `CSP_CONNECT_EXTRA` are build arguments
  only (see `web/next.config.ts`).
  Next inlines every `NEXT_PUBLIC_*` value into the browser bundle when it builds, so these are build
  arguments as well, and the image must be rebuilt to change them:

  | Build argument | Compose takes it from | Release workflow takes it from | Used for |
  | --- | --- | --- | --- |
  | `NEXT_PUBLIC_SITE_URL` | `NEXT_PUBLIC_SITE_URL`, else `https://$SITE_ADDRESS` | `vars.WEB_SITE_URL` (required) | robots.txt and sitemap.xml |
  | `NEXT_PUBLIC_SENTRY_DSN` | `NEXT_PUBLIC_SENTRY_DSN` (empty: off) | `vars.WEB_SENTRY_DSN` | browser error reporting; its host is added to the CSP's connect-src |
  | `NEXT_PUBLIC_SENTRY_ENVIRONMENT` | same name, default `production` | `vars.WEB_SENTRY_ENVIRONMENT` | |
  | `NEXT_PUBLIC_SENTRY_RELEASE` | `APP_VERSION` | the tag | matching errors to a release |
  | `NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE` | same name, default `0` | `vars.WEB_SENTRY_TRACES_SAMPLE_RATE` | |

  Compose reads these, like `SITE_ADDRESS`, from the shell or the `.env` file beside
  `docker-compose.prod.yml`, not from `ENV_FILE` (that file is the containers' environment).
- **Backup** (`deploy/backup/Dockerfile`): pg_dump 16, age and the AWS CLI.

## Settings

`deploy/env.prod.example` lists what production must decide; `api/.env.example` documents everything.
With `ENV=prod` the API, worker and migrate refuse to start (exit 78, every problem listed) on unsafe
settings. **The source of truth is `cli check-config`**: run it after filling in `deploy/.env.prod` and
before the first start, and after any settings change:

```
docker compose -f docker-compose.prod.yml run --rm --no-deps api cli check-config --no-db   # before the first start
docker compose -f docker-compose.prod.yml run --rm --no-deps api cli check-config           # once running: also the database
```

`--no-deps` matters: `api` depends on `migrate`, and without it `compose run` first runs
`alembic upgrade head` against the database (before the keys are escrowed, and with bad settings it
stops at migrate's exit 78 instead of listing the problems).

The rules live in `api/app/settings_guard.py` (and each feature's own settings). Among them:

- `JWT_SECRET` is a default or example value, shorter than 32 characters or not random; `COOKIE_SECURE` is not true;
- `DATA_KEYS`, `LOOKUP_KEY` or `PII_SIV_KEYS` is unset, or `ALLOW_DEV_KEYS=1`;
- `MAIL_MODE=mock`, or `MAIL_FROM_DOMAIN` unset or an example/reserved domain (`mail.example.in`, `*.test`, …);
- `STORAGE_MODE=s3` without `S3_BUCKET`, or `STORAGE_MODE=local` without `STORAGE_LOCAL_IN_PROD=1`
  (the `files` volume is in no backup);
- `WEB_ORIGIN` or `MAIL_PUBLIC_URL` is not https, or `DATABASE_URL` uses the development password;
- `BILLING_MODE=mock`, or Razorpay keys and webhook secret missing (`live` also needs the
  `INVOICE_SUPPLIER_*` GST details); `DOMAINS_DNS_MODE` not `live`, or no
  `DOMAINS_CNAME_TARGET` / `DOMAINS_SERVER_IPS`; `MAILBACK_MODE=mock`; consent, retention and reset-link limits.

`ENV=staging` applies the secret, cookie, key, MFA-role and proxy checks and also the billing (and invoice),
domain and PII-key checks; the mail, storage, https-address, database-password and other feature checks are
prod only. `cli check-config` lists whatever it refuses. In prod the API also serves no `/docs`,
`/redoc` or `/openapi.json`.

## First deploy (one EC2 host)

1. **AWS** (ap-south-1): a VPC with private subnets for RDS; RDS Postgres 16 (Multi-AZ, encrypted, backup
   retention 14 days or more, deletion protection); an S3 bucket for files (versioning, default encryption,
   public access blocked) and one for backups (Object Lock or versioning, lifecycle below); an EC2 instance
   (t3.large or larger, 30 GB gp3) with an instance role allowed to use those two buckets and SES; security
   groups: the internet reaches the instance on 80/443 only, and only the instance reaches RDS on 5432.
2. **Host**: install Docker Engine and the compose plugin; clone the repository (or copy
   `docker-compose.prod.yml` and `deploy/`, and pull images from ECR).
3. **Settings**: `cp deploy/env.prod.example deploy/.env.prod`, fill it in, `chmod 600 deploy/.env.prod`,
   then `docker compose -f docker-compose.prod.yml run --rm --no-deps api cli check-config --no-db` until it says
   `Settings: fine for ENV=prod`. Put `SITE_ADDRESS=app.example.in`, `SITE_TLS=ops@example.in` (Let's
   Encrypt; the default `internal` is Caddy's local CA, for rehearsals), `ACME_EMAIL=ops@example.in` and,
   if needed, `PLATFORM_HOSTS` in a `.env` beside the compose file.
4. **Escrow the keys** (before any data exists): copy `DATA_KEYS`, `LOOKUP_KEY`, `PII_SIV_KEYS` and
   `JWT_SECRET` from `deploy/.env.prod` into the key escrow (Backups and recovery, Keys, below). A dump
   restored without them is unreadable.
5. **DNS** (below) must point at the instance before Caddy can get a certificate.
6. **Start**: `docker compose -f docker-compose.prod.yml up -d --build` (or set `API_IMAGE`/`WEB_IMAGE` to ECR
   tags and `pull` first). `migrate` runs and exits, then api and worker, then web, then Caddy.
7. **Owner login**: `docker compose -f docker-compose.prod.yml run --rm api cli create-owner --email you@example.in --name "Your Name"`.
   It asks for the password twice (at least 12 characters). Sign in, turn on two-step verification, then
   create the first agent from `/admin`. Never run `python -m app.seed` here: it refuses when `ENV=prod`.
8. **Backups**: set up the nightly job and run the first restore check, with the escrowed keys (below).

## Deploy (every release)

Releases are tags: `git tag v1.4.0 && git push --tags` builds and pushes the three images to ECR
(`.github/workflows/deploy.yml`, gated by the `production` environment). Then, always in this order:

1. **Migrate**: `docker compose -f docker-compose.prod.yml run --rm migrate` (ECS: run the API task
   definition once with command `migrate`). Wait for exit 0. Migrations must keep the previous release
   working (add columns nullable, backfill, tighten in a later release), because the old API is still serving.
2. **API and worker**: `docker compose -f docker-compose.prod.yml up -d --no-deps api worker`. The worker
   gets SIGTERM and up to 150 s to hand back running jobs.
3. **Web**: `docker compose -f docker-compose.prod.yml up -d --no-deps web`.
4. Check `/api/health/ready` (database answers and is at head, file storage takes a write; the container healthcheck
   only asks `/api/health/live`), sign in, and look at `/admin` for failed jobs.

On ECS the same order: one-off migrate task, then update the API and worker services, then web.

**Roll back**: deploy the previous tag's images in the same order (skip migrate). A migration is rolled back
only by hand (`alembic downgrade -1` from the image) and only if the new release never wrote data that
needs the new schema; usually a forward fix is safer.

**Rotate data keys**: put a new key first in `DATA_KEYS`, **copy the new list into the key escrow**, deploy,
run `cli rotate-data-keys`; when it reports nothing unreadable, remove the old key and deploy again. Keep the
old key in the escrow until every dump made before the rotation has expired (`BACKUP_RETENTION_DAYS`, and
the bucket lifecycle): those dumps can only be read with it. The same holds for `PII_SIV_KEYS`
(`python -m app.scripts.encrypt_pii rotate`). `LOOKUP_KEY` is never rotated.

**Queue a job by hand**: `cli enqueue nav.refresh` (`cli enqueue --list` shows the kinds).

## TLS

- The main host (`SITE_ADDRESS`) gets a Let's Encrypt certificate at start when `SITE_TLS` is the ACME
  contact email. `SITE_TLS=internal` (the default) uses Caddy's own local CA instead, for a rehearsal on a laptop (`curl --cacert` with
  `docker compose -f docker-compose.prod.yml cp caddy:/data/caddy/pki/authorities/local/root.crt .`).
- Any other host gets a certificate on demand, only if `GET /api/public/tls-allowed?domain=<host>` says
  yes: a host in `TLS_ALLOWED_HOSTS`, `<link-name>.<TLS_FIRM_DOMAIN>` for an active firm, or a firm's own
  domain once it is verified. A firm adds it under Settings, Branding: a TXT record `_mfd-office.<host>`
  and a CNAME to `DOMAINS_CNAME_TARGET` (or an A record to `DOMAINS_SERVER_IPS` for a bare domain). Set
  `DOMAINS_DNS_MODE=live`; the job worker needs outbound DNS (UDP/TCP 53), as it does for DKIM checks.
  The web server needs `API_ORIGIN` at run time to find the firm behind a host (compose sets it; on ECS
  set it in the web task definition), and Caddy must pass Host / X-Forwarded-Host and X-Forwarded-Proto to
  web and api (it does by default).
- Caddy refuses request bodies over 51 MiB with 413 (uploads are capped at 50 MiB by the API) and adds HSTS.
- ECS path: an ALB with an ACM certificate for `app.example.in` and `*.example.in`, path rule
  `/api/*` to the API target group, everything else to web; no Caddy.

## DNS and email (SPF, DKIM, DMARC)

For `example.in` (replace with the real domain), at the DNS provider:

| Record | Name | Value |
| --- | --- | --- |
| A (or ALIAS to the ALB) | `app` | the instance's Elastic IP |
| A | `*` | the same, for firm subdomains (on-demand certificates) |
| CAA | `@` | `0 issue "letsencrypt.org"` (add `amazon.com` on the ECS path) |
| TXT (SPF) | `mail` | `v=spf1 include:amazonses.com -all` |
| CNAME ×3 (DKIM) | `<token>._domainkey.mail` | the three values SES shows for the `mail.example.in` identity |
| MX | `mail` | `10 feedback-smtp.ap-south-1.amazonses.com` (custom MAIL FROM, so SPF aligns) |
| TXT (DMARC) | `_dmarc` | `v=DMARC1; p=quarantine; rua=mailto:dmarc@example.in; adkim=s; aspf=r` (start with `p=none` for two weeks) |

Send from `MAIL_FROM_DOMAIN=mail.example.in`, a subdomain, so a mistake never harms the main domain's
reputation. Ask AWS to move SES out of the sandbox before launch. Point SES bounce and complaint
notifications at the API's mail events endpoint (see `app/routers/mail_events.py`):

- Webhooks go to `https://<web>/api/mail/events/resend|postmark|ses`. An event that matches no email yet is
  answered 503 with Retry-After: 60, so the provider sends it again.
- For SES, use a configuration set whose Send, Delivery, Bounce, Complaint and Open events go to an SNS topic.
  Set `MAIL_SES_TOPIC_ARN` (without it every SES event is refused), and confirm the subscription once by
  opening the SubscribeURL the API logs.
- DKIM must cover List-Unsubscribe and List-Unsubscribe-Post (SES, Resend and Postmark sign every header).
- The job worker must run, or mail stays queued.

## Backups and recovery

Two layers:

1. **RDS point-in-time recovery** (primary): restore to any second in the retention window.
2. **Nightly logical dump** (second line, and a copy outside RDS): `deploy/backup/backup.sh` runs `pg_dump`,
   encrypts with [age](https://age-encryption.org) to a public key, and stores it in S3 with a `.sha256`
   beside it. Dumps older than `BACKUP_RETENTION_DAYS` (35) are deleted, but the newest `BACKUP_KEEP_MIN` (7)
   always stay. Also put a lifecycle rule on the bucket (expire after 400 days, noncurrent versions after
   30) so retention holds even if the script stops.

**Keys**: two sets, and a dump is useless without either.

- *The backup key*: make the pair once on a trusted laptop: `age-keygen -o backup.agekey` (prints the public
  key, `age1…`). Put the public key in `BACKUP_AGE_RECIPIENTS`. Keep `backup.agekey` OFFLINE in two places
  (password manager and a sealed printout); it is not on the server, so a stolen server cannot read old dumps.
- *The application keys*: `DATA_KEYS` (TOTP secrets, registrar, IMAP and zip passwords, bank account
  numbers), `PII_SIV_KEYS` (PANs), `LOOKUP_KEY` (the blind index behind PAN and erasure matching) and
  `JWT_SECRET`. They live only in `deploy/.env.prod` on the instance and `backup.sh` dumps only the
  database, so **lose the instance without an escrowed copy and every encrypted value in every dump is
  gone**: owners and partners (two-step verification required) are locked out and PAN matching breaks.
  Escrow them: an SSM Parameter Store SecureString or a Secrets Manager secret under a KMS key, replicated
  to a second region (e.g. `/mfd-office/prod/app-keys`, readable by the operators' role, not by the
  instance), **and** the offline vault beside `backup.agekey`. Store them as a small file in the same
  `NAME=value` form as `.env.prod` (`app-keys.env`): the restore check reads exactly that. Update the escrow
  on the first deploy and after every rotation, before the new key writes anything.

**Nightly** (host crontab, 01:30 IST):

```
30 20 * * * cd /srv/mfd-office && docker compose -f docker-compose.prod.yml --profile backup run --rm backup >> /var/log/mfd-backup.log 2>&1
```

(For a local folder instead of S3, leave `BACKUP_S3_URI` empty and make `deploy/backups` writable by uid 70.)

**Quarterly restore check** (and after any change to backups or keys): bring the private backup key and the
escrowed application keys (taken from the escrow, not from `deploy/.env.prod`) in for the check only.

```
docker compose -f docker-compose.prod.yml --profile backup run --rm \
  -v /path/to/backup.agekey:/run/secrets/backup.agekey:ro \
  -v /path/to/app-keys.env:/run/secrets/app-keys.env:ro \
  -e BACKUP_AGE_IDENTITY_FILE=/run/secrets/backup.agekey \
  -e RESTORE_CHECK_REQUIRE_KEYS=1 \
  backup restore-check.sh
```

Mount the key at `/run/secrets`, not under `/keys`: the backup service already mounts `deploy/backup/keys`
read-only at `/keys`, and Docker cannot add a file inside a read-only mount. The key file must be readable
by uid 70 (the container's `postgres` user): `chmod 0644` on a copy in a private folder, deleted after
(the same for `app-keys.env`).

It downloads the newest dump, refuses one older than 36 hours, checks the checksum, decrypts, restores into
a throwaway Postgres inside the container (never the live database), checks the migration revision, table
count and logins, then proves the escrowed keys open the data: one stored secret (a TOTP secret, registrar
password or bank account number) must decrypt under `DATA_KEYS`, and every stored PAN's key id must be one
of `PII_SIV_KEYS` (`deploy/backup/key-check.sh`; nothing secret is printed). It prints
`RESTORE CHECK PASSED … (escrowed keys open the data)` and deletes everything. Without a keys file it still
passes but says the encrypted values were NOT tested; `RESTORE_CHECK_REQUIRE_KEYS=1` makes that a failure.
Write the date and the result in the ops log.

| | Target | How |
| --- | --- | --- |
| RPO (data that can be lost) | 5 minutes | RDS PITR; 24 hours if only the nightly dump survives |
| RTO (time to be back) | 1 hour | RDS PITR restore (about 20–40 min) + point `DATABASE_URL` at it + restart |
| RTO, region or account lost | 4 hours | new stack + newest dump from the backup bucket (replicate it to a second region) + the escrowed application keys (replicated SecureString or the offline vault) |

**Restore for real** (PITR): RDS console, Restore to point in time, a new instance; check it; set
`DATABASE_URL` to it; restart api and worker (the keys in `deploy/.env.prod` are unchanged). From a dump on a
new host: put the **escrowed** `DATA_KEYS`, `LOOKUP_KEY`, `PII_SIV_KEYS` and `JWT_SECRET` in the new
`deploy/.env.prod` (never freshly made ones: the data was encrypted under the old ones, and new keys leave
every TOTP secret, PAN and stored password unreadable), decrypt with `age -d -i backup.agekey`, then
`pg_restore --no-owner --no-privileges -d <new empty database> db.dump`, then `migrate`. Run the restore
check against the new database's dump the next night.

## Local rehearsal (HTTPS on a laptop)

```
cp deploy/env.prod.example deploy/.env.prod     # ENV=staging, MAIL_MODE=mock, POSTGRES_PASSWORD and
                                                # DATABASE_URL=postgresql+psycopg://mfd:<pw>@db:5432/mfd_office;
                                                # BILLING_MODE=test with rzp_test_ RAZORPAY_KEY_ID/KEY_SECRET and a
                                                # RAZORPAY_WEBHOOK_SECRET of 16+ characters; JWT_SECRET, DATA_KEYS,
                                                # LOOKUP_KEY and PII_SIV_KEYS filled in (staging checks them too)
docker compose -f docker-compose.prod.yml run --rm --no-deps api cli check-config --no-db
HTTPS_PORT=8443 HTTP_PORT=8080 docker compose -f docker-compose.prod.yml --profile selfhost up -d --build
docker compose -f docker-compose.prod.yml cp caddy:/data/caddy/pki/authorities/local/root.crt /tmp/caddy-root.crt
curl --cacert /tmp/caddy-root.crt https://localhost:8443/api/health/live
docker compose -f docker-compose.prod.yml run --rm api cli enqueue jobs.purge   # the worker log shows it run
```

## CI

`.github/workflows/ci.yml` runs on every push and pull request, from a clean checkout:
ruff; migrations on an empty Postgres 16 (`upgrade head`, `alembic check`, `downgrade base`, `upgrade head`);
pytest on a database the tests make, migrate and seed themselves (`TEST_EPHEMERAL_DB=1`, offline seed);
web `tsc`, `eslint`, `next build`; and the three Docker images.
