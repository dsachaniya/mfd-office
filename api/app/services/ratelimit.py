"""Failed sign-in counters, kept in Postgres so every API process sees the same numbers.

Each key counts failures inside a window. When a key reaches its limit it is blocked, and every
new block on that key lasts twice as long as the one before (capped), until a day passes with no
failure. A refused attempt (while blocked) does not count again.

Keys:
    ip:<ip>                       every failed sign-in from one address; only for a public address
                                  (see counts_per_ip), so a proxy that hides the real client cannot
                                  put every user behind one counter and lock the whole platform out
    eip:<hash of email and ip>    one account from one address (the email is never stored)
    mfa:<user id>                 wrong two-step codes for one user
    pw:<user id>                  wrong current password when changing it
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..model_parts.sessions import LoginThrottle
from ..security import auth_settings


@dataclass(frozen=True)
class Rule:
    limit: int  # failures inside `window` that trigger a block
    window: int  # seconds
    block: int  # first block, seconds; doubles with each further block
    cap: int  # longest block, seconds


RULES: dict[str, Rule] = {
    # the 9th failure from one address inside 10 minutes is refused, at first for 10 minutes
    "ip": Rule(limit=8, window=600, block=600, cap=6 * 3600),
    "eip": Rule(limit=5, window=600, block=60, cap=3600),
    "mfa": Rule(limit=5, window=600, block=300, cap=3600),
    "pw": Rule(limit=5, window=600, block=300, cap=3600),
    # forgot-password requests from one public address (forgot:<ip>)
    "forgot": Rule(limit=10, window=3600, block=3600, cap=6 * 3600),
}
STRIKES_FORGOTTEN_AFTER = timedelta(days=1)


log = logging.getLogger(__name__)

# Addresses that are never a real visitor on the internet: loopback, private networks, carrier-grade
# NAT, link-local, unspecified. One of these as "the client" means the request came through a proxy
# that is not in AUDIT_TRUSTED_PROXIES (or from this machine), so it stands for many people at once.
_INTERNAL = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.168.0.0/16", "::/128", "::1/128", "fc00::/7", "fe80::/10",
))
_warned = False


def _trusted_proxies() -> list:
    try:
        from ..audit import audit_settings
        spec = audit_settings.trusted_proxies
    except Exception:
        return []
    nets = []
    for part in (spec or "").split(","):
        try:
            nets.append(ipaddress.ip_network(part.strip(), strict=False))
        except ValueError:
            continue
    return nets


def counts_per_ip(ip: str | None) -> bool:
    """Whether failures from `ip` should count on the per-address rule. False for anything that is
    not a public address (or is one of our own proxies): then the per-account rule (eip:) still
    applies, and a warning says once that the proxy chain needs AUDIT_TRUSTED_PROXIES."""
    global _warned
    try:
        addr = ipaddress.ip_address((ip or "").strip())
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
    except ValueError:
        addr = None
    public = addr is not None and not any(
        addr in net for net in (*_INTERNAL, *_trusted_proxies()) if net.version == addr.version
    )
    if not public and not _warned:
        _warned = True
        log.warning(
            "Sign-in from %r, which is not a public address: the per-address sign-in limit is skipped for "
            "such addresses. If the API sits behind a proxy or load balancer, add it to AUDIT_TRUSTED_PROXIES.",
            ip,
        )
    return public


def login_keys(email: str, ip: str | None) -> list[str]:
    """The counters a password sign-in from `ip` checks and counts: the account from this address,
    and the address itself when it is a public one."""
    keys = [email_ip_key(email, ip)]
    if counts_per_ip(ip):
        keys.insert(0, ip_key(ip))
    return keys


def ip_key(ip: str | None) -> str:
    return f"ip:{(ip or 'unknown')[:60]}"


def email_ip_key(email: str, ip: str | None) -> str:
    digest = hashlib.sha256(f"{email.strip().lower()}|{ip or 'unknown'}".encode()).hexdigest()
    return f"eip:{digest[:48]}"


def user_key(kind: str, user_id: int) -> str:
    return f"{kind}:{user_id}"


def _rule(key: str) -> Rule:
    return RULES[key.split(":", 1)[0]]


def retry_after(db: Session, keys: list[str], now: datetime | None = None) -> int:
    """Seconds until every key may try again; 0 when none is blocked."""
    if not auth_settings.login_throttle or not keys:
        return 0
    now = now or datetime.now(UTC)
    until = db.scalars(
        select(LoginThrottle.blocked_until).where(LoginThrottle.key.in_(keys), LoginThrottle.blocked_until > now)
    ).all()
    if not until:
        return 0
    return max(1, int((max(until) - now).total_seconds() + 0.999))


def record_failure(db: Session, key: str, now: datetime | None = None) -> bool:
    """Count one failure on `key`. Returns True when this failure blocked the key.
    Flushes; the caller commits."""
    if not auth_settings.login_throttle:
        return False
    rule = _rule(key)
    now = now or datetime.now(UTC)
    db.execute(
        insert(LoginThrottle)
        .values(key=key, failures=0, window_start=now, strikes=0, updated_at=now)
        .on_conflict_do_nothing(index_elements=["key"])
    )
    row = db.scalars(
        select(LoginThrottle).where(LoginThrottle.key == key).with_for_update().execution_options(populate_existing=True)
    ).one()
    if row.updated_at < now - STRIKES_FORGOTTEN_AFTER:
        row.strikes = 0
    if row.window_start < now - timedelta(seconds=rule.window):
        row.failures, row.window_start = 0, now
    row.failures += 1
    blocked = False
    if row.failures >= rule.limit:
        row.strikes += 1
        row.blocked_until = now + timedelta(seconds=min(rule.cap, rule.block * 2 ** (row.strikes - 1)))
        row.failures, row.window_start = 0, now
        blocked = True
    row.updated_at = now
    db.flush()
    return blocked


def clear(db: Session, *keys: str) -> None:
    """Forget the counters of `keys` (after a success on them). Flushes; the caller commits."""
    if keys:
        db.execute(delete(LoginThrottle).where(LoginThrottle.key.in_(keys)))
        db.flush()


def purge(db: Session, now: datetime | None = None) -> int:
    """Delete counters that are neither blocking nor touched in the last day."""
    now = now or datetime.now(UTC)
    res = db.execute(
        delete(LoginThrottle).where(
            LoginThrottle.updated_at < now - STRIKES_FORGOTTEN_AFTER,
            (LoginThrottle.blocked_until.is_(None)) | (LoginThrottle.blocked_until < now),
        )
    )
    return res.rowcount or 0
