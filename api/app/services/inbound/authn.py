"""Proving who sent a mail by checking its signatures ourselves, when no trusted party vouched for it.

    domains, word = dkim_check(raw, "camsonline.com")   # (["camsonline.com"], "pass") when a signature verifies
    verdict = arc_check(raw, "camsonline.com")          # a Verdict from a trusted forwarder's ARC seal, or None
    trusted_authserv_ids("imap.gmail.com")              # ("mx.google.com",): whose Authentication-Results to read

- DKIM: only signatures whose d= aligns with the From domain are checked (at most five), each with its
  key from DNS. A signature with a body length limit (l=) is not accepted: anything could be appended
  after the signed part. Headers inside the mail are never taken at their word.
- ARC: mail forwarded by Gmail or Outlook can lose its own DKIM signature on the way. When the ARC
  chain verifies and an instance was sealed by a trusted forwarder (INBOUND_TRUSTED_ARC_SEALERS), that
  instance's ARC-Authentication-Results is read, and only results aligned with the From domain count.
- DNS goes through `use_dns(fn)` in tests, so they never reach a real resolver.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable

import dkim
from dkim.util import parse_tag_value

from ...integrations.inbound_providers import InboundConfig, config
from .mime import Verdict, aligned, authserv_id, parse_auth_results

log = logging.getLogger("app.inbound.authn")

MAX_SIGNATURES = 5
MIN_KEY_BITS = 1024
# servers that always put their own Authentication-Results on top of a mail they receive
BUILTIN_AUTHSERV = {"imap.gmail.com": ("mx.google.com",), "imap.googlemail.com": ("mx.google.com",)}

DnsFunc = Callable[..., bytes | None]
_dns: DnsFunc | None = None


def use_dns(fn: DnsFunc | None) -> None:
    """Tests: answer DKIM key lookups from `fn(name: bytes, timeout=...)` instead of DNS. None restores DNS."""
    global _dns
    _dns = fn


def _dnsfunc() -> DnsFunc:
    return _dns or dkim.get_txt


def _domain(value: bytes | None) -> str:
    return (value or b"").decode("ascii", "replace").strip().lower().rstrip(".")


def dkim_check(raw: bytes, from_domain: str | None, cfg: InboundConfig | None = None) -> tuple[list[str], str]:
    """(verified d= domains aligned with `from_domain`, word). word: pass | fail (an aligned signature that
    did not verify) | none (no aligned signature)."""
    if not from_domain:
        return [], "none"
    cfg = cfg or config()
    try:
        d = dkim.DKIM(raw, minkey=MIN_KEY_BITS, timeout=cfg.dkim_dns_timeout)
    except Exception as e:  # noqa: BLE001 - sender-made bytes
        log.info("DKIM: mail not readable: %s", e)
        return [], "none"
    signatures = [v for k, v in d.headers if k.lower() == b"dkim-signature"]
    tried, verified = 0, []
    for idx, value in enumerate(signatures):
        try:
            tags = parse_tag_value(value)
        except Exception as e:  # noqa: BLE001 - a junk signature header
            log.info("DKIM: signature header not readable: %s", e)
            continue
        domain = _domain(tags.get(b"d"))
        if not aligned(domain, from_domain):
            continue
        tried += 1
        if tried > MAX_SIGNATURES:
            break
        if b"l" in tags:
            log.info("DKIM: signature of %s limits the body length (l=); not accepted", domain)
            continue
        try:
            if d.verify(idx=idx, dnsfunc=_dnsfunc()):
                verified.append(domain)
        except Exception as e:  # noqa: BLE001 - DNS trouble, bad key, malformed signature
            log.info("DKIM: signature of %s not verified: %s", domain, e)
    return verified, ("pass" if verified else "fail" if tried else "none")


def _sealers(cfg: InboundConfig) -> list[str]:
    return [s.strip().lower() for s in re.split(r"[,\s]+", cfg.trusted_arc_sealers or "") if s.strip()]


def _aar(raw_headers: list[tuple[bytes, bytes]], instance: int) -> str | None:
    for name, value in raw_headers:
        if name.lower() != b"arc-authentication-results":
            continue
        text = value.decode("utf-8", "replace")
        m = re.match(r"\s*i\s*=\s*(\d+)\s*;", text)
        if m and int(m.group(1)) == instance:
            return " ".join(text[m.end():].split())
    return None


def arc_check(raw: bytes, from_domain: str | None, cfg: InboundConfig | None = None) -> Verdict | None:
    """A verdict from the ARC seal of a trusted forwarder, or None. Only results aligned with the From
    domain are kept (the From may have been changed after that forwarder sealed it)."""
    if not from_domain:
        return None
    cfg = cfg or config()
    sealers = _sealers(cfg)
    if not sealers:
        return None
    try:
        arc = dkim.ARC(raw, minkey=MIN_KEY_BITS, timeout=cfg.dkim_dns_timeout)
        cv, results, _comment = arc.verify(dnsfunc=_dnsfunc())
    except Exception as e:  # noqa: BLE001 - sender-made bytes, DNS trouble
        log.info("ARC: not verified: %s", e)
        return None
    if cv != dkim.CV_Pass:
        return None
    for result in results:  # newest first
        sealer = _domain(result.get("as-domain"))
        if not any(aligned(sealer, s) for s in sealers):
            continue
        text = _aar(arc.headers, int(result.get("instance") or 0))
        if not text:
            continue
        v = parse_auth_results(text)
        v.dkim_domains = [d for d in v.dkim_domains if aligned(d, from_domain)]
        if not (v.spf_domain and aligned(v.spf_domain, from_domain)):
            v.spf, v.spf_domain = "none", None
        if not (v.dmarc_domain and aligned(v.dmarc_domain, from_domain)):
            v.dmarc, v.dmarc_domain = "none", None
        v.source = f"arc:{sealer}:{authserv_id(text) or '?'}"
        if v.passes_for(from_domain):
            return v
    return None


def trusted_authserv_ids(imap_host: str | None, cfg: InboundConfig | None = None) -> tuple[str, ...]:
    """The authserv-ids whose topmost Authentication-Results we believe for a mailbox on `imap_host`."""
    host = (imap_host or "").strip().lower()
    if not host:
        return ()
    cfg = cfg or config()
    out = list(BUILTIN_AUTHSERV.get(host, ()))
    for pair in re.split(r"[,\s]+", cfg.trusted_authserv_ids or ""):
        h, sep, ident = pair.partition("=")
        if sep and h.strip().lower() == host and ident.strip():
            out.append(ident.strip().lower())
    return tuple(out)
