"""Refuse to start a production (or staging) process on unsafe settings.

`problems(settings)` lists what is wrong in plain words; `enforce(settings)` exits with all of them
at once. app/config.py calls `enforce(settings)` right after building its Settings, so the API, the
worker, the CLI and a migrate all stop before doing anything. The Docker image also runs
`python -m app.cli check-config` before gunicorn starts.

ENV picks the rules:
    dev      (default) nothing is checked
    staging  a real JWT secret, Secure cookies, explicit data keys
    prod     all of staging, plus real email from a real sending domain, an https WEB_ORIGIN, files kept
             in S3 (a named bucket) and no default database password

/docs, /redoc and /openapi.json are switched off in prod (app/main.py reads `docs_enabled`).
"""

from __future__ import annotations

import sys
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

ENVIRONMENTS = ("dev", "staging", "prod")

# Values people paste from examples. Compared case-insensitively.
KNOWN_WEAK_SECRETS = {
    "", "change-me", "changeme", "change_me", "change-this", "secret", "jwt-secret", "jwt_secret", "dev", "development",
    "test", "testing", "password", "mfd", "mfd-office", "example", "your-secret-here", "please-change-me",
    "not-secret", "insecure", "local", "local-dev-secret",
}
MIN_SECRET_LENGTH = 32
MIN_SECRET_DISTINCT = 10  # "aaaaaaaa…" or "abababab…" is long but not random


class GuardSettings(BaseSettings):
    """The few values the guard needs that app/config.py's Settings may not carry (yet)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"
    data_keys: str = ""
    lookup_key: str = ""
    allow_dev_keys: bool = False
    mfa_required_roles: str | None = None  # unset = owner, partner, rm and sub-broker outside dev (app/security.py)
    audit_trusted_proxies: str | None = None  # must be explicit outside dev (app/audit.py)
    mail_public_url: str = ""  # MAIL_PUBLIC_URL: links in emails; WEB_ORIGIN when empty
    # read here only to check them; app/integrations/mail.py and storage.py own their defaults
    mail_from_domain: str = ""  # MAIL_FROM_DOMAIN: empty means mail.py's mail.mfdoffice.test
    storage_mode: str = "local"  # STORAGE_MODE: local | s3 (storage.py's default is local)
    s3_bucket: str = ""  # S3_BUCKET
    storage_local_in_prod: bool = False  # STORAGE_LOCAL_IN_PROD=1: keep files on the host's disk on purpose


# Sending domains that are examples or reserved names: a provider refuses mail From them.
EXAMPLE_MAIL_DOMAINS = {"mail.example.in", "mail.mfdoffice.test"}
RESERVED_SUFFIXES = (".test", ".invalid", ".example", ".localhost", ".local")
RESERVED_DOMAINS = ("example.com", "example.net", "example.org", "example.in")


def mail_domain_problem(domain: str) -> str | None:
    """Why MAIL_FROM_DOMAIN cannot send production mail, or None."""
    value = domain.strip().lower().rstrip(".")
    if not value:
        return ("MAIL_FROM_DOMAIN must be set to the verified sending domain (e.g. mail.<your domain>): "
                "unset, mail goes out From mail.mfdoffice.test and every provider refuses it")
    if (value in EXAMPLE_MAIL_DOMAINS or value.endswith(RESERVED_SUFFIXES) or value == "localhost"
            or any(value == d or value.endswith("." + d) for d in RESERVED_DOMAINS)):
        return (f"MAIL_FROM_DOMAIN is an example or reserved domain ({value}): set the domain verified "
                "with the mail provider, or invites, password resets and statements never arrive")
    return None


def current_env(settings: Any = None) -> str:
    """dev | staging | prod: Settings.env when config.py has it, else ENV from the environment or .env."""
    value = getattr(settings, "env", None) if settings is not None else None
    if not value:
        value = GuardSettings().env
    value = str(value).strip().lower()
    aliases = {"production": "prod", "development": "dev", "local": "dev", "stage": "staging"}
    return aliases.get(value, value)


def docs_enabled(settings: Any = None) -> bool:
    """False in prod: no /docs, /redoc or /openapi.json for strangers to map the API with."""
    return current_env(settings) != "prod"


def weak_secret(secret: str | None) -> str | None:
    """Why a JWT secret is too weak, or None."""
    value = (secret or "").strip()
    if value.lower() in KNOWN_WEAK_SECRETS or "change-me" in value.lower() or "changeme" in value.lower():
        return "JWT_SECRET is a default or example value"
    if len(value) < MIN_SECRET_LENGTH:
        return f"JWT_SECRET is shorter than {MIN_SECRET_LENGTH} characters"
    if len(set(value)) < MIN_SECRET_DISTINCT:
        return "JWT_SECRET repeats too few characters to be random"
    return None


def problems(settings: Any, env: str | None = None, guard: GuardSettings | None = None) -> list[str]:
    """Everything unsafe about `settings` for its environment, as sentences. Empty when fine.
    `settings` is app.config.settings or anything with the same attribute names."""
    env = (env or current_env(settings)).lower()
    if env not in ENVIRONMENTS:
        return [f"ENV must be one of {', '.join(ENVIRONMENTS)}, not {env!r}"]
    if env == "dev":
        return []
    guard = guard or GuardSettings()
    found: list[str] = []
    why = weak_secret(getattr(settings, "jwt_secret", ""))
    if why:
        found.append(f"{why}. Make one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\"")
    if not getattr(settings, "cookie_secure", False):
        found.append("COOKIE_SECURE must be true: sessions travel only over HTTPS")
    data_keys = getattr(settings, "data_keys", None) or guard.data_keys
    lookup_key = getattr(settings, "lookup_key", None) or guard.lookup_key
    allow_dev = getattr(settings, "allow_dev_keys", None)
    allow_dev = guard.allow_dev_keys if allow_dev is None else allow_dev
    if allow_dev:
        found.append("ALLOW_DEV_KEYS must be 0: development keys are derived from JWT_SECRET")
    if not str(data_keys).strip() or not str(lookup_key).strip():
        found.append("DATA_KEYS and LOOKUP_KEY must both be set (python -m app.crypto new-key makes a data key)")
    mfa_roles = getattr(settings, "mfa_required_roles", None)
    mfa_roles = guard.mfa_required_roles if mfa_roles is None else mfa_roles
    if mfa_roles is not None:
        roles = {r.strip().lower() for r in mfa_roles.split(",") if r.strip()}
        if not {"owner", "partner"} <= roles:
            found.append("MFA_REQUIRED_ROLES must include owner and partner (leave it unset for that default)")
    proxies = getattr(settings, "audit_trusted_proxies", None) or guard.audit_trusted_proxies
    if not (proxies or "").strip():
        found.append("AUDIT_TRUSTED_PROXIES must name the load balancer, Caddy and web networks; "
                     "otherwise every visitor shares the proxy's address and the per-IP sign-in limit is skipped")
    if env == "prod":
        if str(getattr(settings, "mail_mode", "mock")).strip().lower() == "mock":
            found.append("MAIL_MODE is mock: email would be recorded but never sent")
        origin = str(getattr(settings, "web_origin", ""))
        if not origin.startswith("https://"):
            found.append(f"WEB_ORIGIN must be an https:// address, not {origin or 'empty'}")
        public = str(getattr(settings, "mail_public_url", None) or guard.mail_public_url or "").strip()
        if public and not public.startswith("https://"):
            found.append("MAIL_PUBLIC_URL must be an https:// address: emailed links carry sign-in tokens")
        url = str(getattr(settings, "database_url", ""))
        if "mfd:mfd@" in url:
            found.append("DATABASE_URL uses the development password (mfd:mfd)")
        why = mail_domain_problem(str(getattr(settings, "mail_from_domain", None) or guard.mail_from_domain or ""))
        if why:
            found.append(why)
        found += storage_problems(settings, guard)
    return found


def storage_problems(settings: Any, guard: GuardSettings) -> list[str]:
    """Production files: S3 with a named bucket, or the host's disk only when asked for explicitly
    (backup.sh copies the database, never the `files` volume, so local files are lost with the host).
    The mode is compared exactly, as storage.get_storage does: "S3" or " s3" would pass a normalised
    check here and then fail at the first upload."""
    mode = str(getattr(settings, "storage_mode", None) or guard.storage_mode or "local")
    if mode == "s3":
        bucket = str(getattr(settings, "s3_bucket", None) or guard.s3_bucket or "").strip()
        return [] if bucket else ["STORAGE_MODE=s3 needs S3_BUCKET: the first upload or logo save would fail"]
    if mode == "local":
        local_ok = getattr(settings, "storage_local_in_prod", None)
        local_ok = guard.storage_local_in_prod if local_ok is None else local_ok
        if not local_ok:
            return ["STORAGE_MODE=local keeps registrar files, statements and logos on this host only, outside "
                    "every backup: use STORAGE_MODE=s3 (or set STORAGE_LOCAL_IN_PROD=1 if that is really meant)"]
        return []
    return [f"STORAGE_MODE must be s3 or local (lower case), not {mode!r}"]


class UnsafeSettings(SystemExit):
    """Raised by enforce(); a SystemExit so a process stops with the message and exit code 78."""


EXIT_CONFIG = 78  # EX_CONFIG from sysexits.h


def message(env: str, found: list[str]) -> str:
    lines = "\n".join(f"  - {p}" for p in found)
    return f"Refusing to start with ENV={env}. Fix these settings first:\n{lines}"


def feature_problems(env: str) -> list[str]:
    """Production must-haves of the feature packages, each read from its own settings class.
    Imported here, not at the top: dev never reaches this, and the classes read their own env prefixes."""
    env = env.lower()
    if env not in ("staging", "prod"):
        return []
    from .integrations.inbound_providers import InboundConfig
    from .integrations.mailback import MailbackSettings
    from .integrations.razorpay import BillingSettings
    from .services.auth_tokens import AccountSettings
    from .services.consent import ConsentSettings
    from .services.data_export import LifecycleSettings
    from .services.factsheet import ResearchSettings

    from .services.billing.gst import InvoiceSettings
    from .services.domains import DomainSettings

    found = list(BillingSettings().problems(env))
    found += InvoiceSettings().problems(env)
    found += DomainSettings().problems(env)
    from .crypto_fields import problems as pii_problems

    found += pii_problems(env)
    if env != "prod":
        return found

    from .integrations import sms, whatsapp
    from .services import signup

    found += signup.production_problems()
    found += whatsapp.live_problems()
    found += sms.live_problems()

    inbound = InboundConfig()
    if inbound.provider != "mock":
        if inbound.domain == "in.mfd-office.test":
            found.append("INBOUND_DOMAIN is the example domain: set the domain that receives firms' registrar mail")
        needs = {"postmark": ("postmark_user", "postmark_password"), "mailgun": ("mailgun_signing_key",),
                 "ses": ("ses_topic_arn", "ses_bucket"), "resend": ("resend_webhook_secret", "resend_api_key"),
                 "generic": ("hmac_secret",)}.get(inbound.provider, ())
        missing = [f"INBOUND_{n.upper()}" for n in needs if not str(getattr(inbound, n, "")).strip()]
        if missing:
            found.append(f"INBOUND_PROVIDER={inbound.provider} needs {', '.join(missing)}")
        if inbound.hmac_secret == "dev-inbound-secret":
            found.append("INBOUND_HMAC_SECRET is the development secret")

    if MailbackSettings().mode == "mock":
        found.append("Simulated mailback must be off in production; set MAILBACK_MODE=off (or live)")

    account = AccountSettings()
    if account.reset_minutes > 60:
        found.append("ACCOUNT_RESET_MINUTES must be 60 or less: reset links carry a sign-in token")
    if account.invite_days > 14:
        found.append("ACCOUNT_INVITE_DAYS must be 14 or less")

    if not ConsentSettings().enforce:
        found.append("CONSENT_ENFORCE must be on: the notice and the Terms must be agreed before data is used")

    life = LifecycleSettings()
    if life.closure_grace_days < 7:
        found.append("DATA_CLOSURE_GRACE_DAYS must be at least 7")
    if not 1 <= life.export_link_hours <= 72:
        found.append("DATA_EXPORT_LINK_HOURS must be between 1 and 72")
    if life.request_due_days > 90:
        found.append("DATA_REQUEST_DUE_DAYS must be 90 or less (DPDP response time)")
    if life.raw_file_days < 1:
        found.append("DATA_RAW_FILE_DAYS must be at least 1")
    if life.billing_retention_years < 7:
        found.append("DATA_BILLING_RETENTION_YEARS must be at least 7 (GST: 72 months from the annual return)")

    if ResearchSettings().facts_source.strip().lower() == "sample":
        found.append("RESEARCH_FACTS_SOURCE=sample writes made-up TER and fund sizes; use off or amfi")
    return found


def enforce(settings: Any, env: str | None = None) -> None:
    """Exit the process with every problem listed, or return quietly."""
    env = (env or current_env(settings)).lower()
    found = problems(settings, env) + feature_problems(env)
    if found:
        text = message(env, found)
        print(text, file=sys.stderr, flush=True)
        error = UnsafeSettings(EXIT_CONFIG)
        error.text = text  # type: ignore[attr-defined]
        raise error
