"""Reading one inbound mail: headers, sender, attachments, the SPF/DKIM verdict and forwarding confirmations.

    mail = parse(raw_bytes)    # raises Unreadable for a mail that cannot be parsed
    mail.message_key           # sha256 of the Message-ID (or of the bytes when there is none)
    mail.from_address, mail.from_domain, mail.from_count, mail.recipients, mail.attachments
    verdict = verdict_from_headers(mail, trusted)  # the topmost Authentication-Results, only from a trusted server
    confirmation(mail)         # a Gmail / Outlook forwarding confirmation: its link and code, or None

Who wrote a header matters. Everything below the receiving server's own headers was written by the
sender, so a verdict is read from inside a mail only when we know which server added it: the topmost
Authentication-Results of a mailbox whose server always adds one (`trusted` authserv-ids, IMAP only), or
the first Received-SPF of a provider that always prepends its own (Postmark). Everything else is proved
by checking signatures ourselves (`authn`).

`build_mime` turns the JSON some providers post (Postmark without RawEmail, Resend) back into a MIME
message, so every mail is kept and read the same way.
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses, parseaddr, parsedate_to_datetime

MAX_ATTACHMENTS = 30
MAX_DEPTH = 3  # mails forwarded as attachments, inside each other


@dataclass
class Attachment:
    filename: str
    content_type: str
    data: bytes


class Unreadable(ValueError):
    """The bytes could not be parsed as a mail (broken, or nested too deep)."""


@dataclass
class Verdict:
    """A trusted party's SPF / DKIM / DMARC results. `spf_domain` is the envelope (MAIL FROM) domain SPF
    judged; `dkim_domains` the d= domains whose signatures were verified (empty when the party did not
    say which); `dmarc_domain` the header.from DMARC judged, when it said."""

    spf: str = "none"
    dkim: str = "none"
    dmarc: str = "none"
    spf_domain: str | None = None
    dkim_domains: list[str] = field(default_factory=list)
    dmarc_domain: str | None = None
    source: str = "none"

    def passes_for(self, from_domain: str | None) -> bool:
        """True when the mail provably comes from `from_domain`: DMARC passed (for that domain, when the
        domain was named), or a DKIM pass for a named signature of that domain, or an SPF pass for an
        envelope of that domain (relaxed alignment). A DKIM pass that names no domain proves nothing: it
        may be a valid signature of any domain."""
        if not from_domain:
            return False
        if self.dmarc == "pass" and (self.dmarc_domain is None or aligned(self.dmarc_domain, from_domain)):
            return True
        if self.dkim == "pass" and any(aligned(d, from_domain) for d in self.dkim_domains):
            return True
        return bool(self.spf == "pass" and self.spf_domain and aligned(self.spf_domain, from_domain))

    def as_dict(self) -> dict:
        return {"spf": self.spf, "dkim": self.dkim, "dmarc": self.dmarc, "source": self.source}


@dataclass
class ParsedMail:
    message_id: str | None
    message_key: str
    from_address: str | None
    from_domain: str | None
    from_count: int  # more than one From line: forged mail does this to fool signature checks
    recipients: list[str]
    subject: str
    sent_at: datetime | None
    text: str
    html: str
    attachments: list[Attachment]
    auth_results: list[str]  # Authentication-Results headers, topmost first
    headers: dict[str, str]  # the FIRST (topmost) copy of each header


def org_domain(domain: str) -> str:
    """A rough organisational domain: the last two labels, or three under a two-letter country
    second level (co.in, com.au). Good enough to align mail.camsonline.com with camsonline.com."""
    parts = domain.lower().strip(".").split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "net", "org", "gov", "ac", "edu", "nic"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def aligned(a: str | None, b: str | None) -> bool:
    return bool(a and b and org_domain(a) == org_domain(b))


def domain_of(address: str | None) -> str | None:
    if not address or "@" not in address:
        return None
    return address.rsplit("@", 1)[1].strip().strip(">").lower() or None


def key_of(message_id: str | None, raw: bytes) -> str:
    if message_id:
        return hashlib.sha256(message_id.encode("utf-8", "replace")).hexdigest()
    return hashlib.sha256(b"raw:" + raw).hexdigest()


def clean_message_id(value: str | None) -> str | None:
    if not value:
        return None
    value = " ".join(str(value).split()).strip()
    value = value[1:-1] if value.startswith("<") and value.endswith(">") else value
    return value[:300] or None


def _text(value) -> str:
    return " ".join(str(value or "").split())


def _decoded(part: Message) -> bytes:
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""


def _walk(msg: Message, out: list[Attachment], bodies: dict[str, str], depth: int = 0) -> None:
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        filename = part.get_filename()
        disposition = (part.get_content_disposition() or "").lower()
        if ctype == "message/rfc822" or (filename or "").lower().endswith(".eml"):
            inner = part.get_payload()
            inner_msg = inner[0] if isinstance(inner, list) and inner else None
            if inner_msg is None:
                inner_msg = BytesParser(policy=policy.default).parsebytes(_decoded(part))
            if depth < MAX_DEPTH and isinstance(inner_msg, Message):
                _walk(inner_msg, out, bodies, depth + 1)
            continue
        if filename or disposition == "attachment":
            if len(out) < MAX_ATTACHMENTS:
                out.append(Attachment(_text(filename) or f"attachment-{len(out) + 1}", ctype, _decoded(part)))
            continue
        if ctype == "text/plain" and "text" not in bodies:
            bodies["text"] = _decoded(part).decode(part.get_content_charset() or "utf-8", "replace")
        elif ctype == "text/html" and "html" not in bodies:
            bodies["html"] = _decoded(part).decode(part.get_content_charset() or "utf-8", "replace")


def parse(raw: bytes) -> ParsedMail:
    """The mail's parts. Raises Unreadable (never anything else) for bytes that cannot be read."""
    try:
        return _parse(raw)
    except RecursionError as e:
        raise Unreadable("The mail is nested too deeply to read") from e
    except Exception as e:
        raise Unreadable(f"The mail could not be read ({type(e).__name__})") from e


def _parse(raw: bytes) -> ParsedMail:
    msg = BytesParser(policy=policy.compat32).parsebytes(raw)
    message_id = clean_message_id(msg.get("Message-ID"))
    froms = msg.get_all("From", [])
    _, address = parseaddr(str(froms[0]) if froms else "")
    address = address.strip().lower() or None
    recipients = []
    for header in ("Delivered-To", "X-Original-To", "Envelope-To", "To", "Cc"):
        for _, addr in getaddresses([str(v) for v in msg.get_all(header, [])]):
            addr = addr.strip().lower()
            if addr and addr not in recipients:
                recipients.append(addr)
    subject = _decode_header(msg.get("Subject"))
    try:
        sent_at = parsedate_to_datetime(str(msg.get("Date"))) if msg.get("Date") else None
        if sent_at and sent_at.tzinfo is None:
            sent_at = None
    except (TypeError, ValueError, IndexError):
        sent_at = None
    attachments: list[Attachment] = []
    bodies: dict[str, str] = {}
    _walk(msg, attachments, bodies)
    headers: dict[str, str] = {}
    for k, v in msg.items():
        headers.setdefault(k.lower(), _text(v)[:500])  # the topmost copy: lower ones may be the sender's
    return ParsedMail(
        message_id=message_id, message_key=key_of(message_id, raw), from_address=address,
        from_domain=(domain_of(address) or "")[:200] or None, from_count=len(froms),
        recipients=recipients, subject=subject[:500], sent_at=sent_at, text=bodies.get("text", ""),
        html=bodies.get("html", ""), attachments=attachments,
        auth_results=[_text(v) for v in msg.get_all("Authentication-Results", [])], headers=headers,
    )


def _decode_header(value) -> str:
    if value is None:
        return ""
    from email.header import decode_header, make_header

    try:
        return _text(str(make_header(decode_header(str(value)))))
    except (UnicodeDecodeError, LookupError, ValueError):
        return _text(value)


# ---------------------------------------------------------------- verdicts

_RESULT = re.compile(r"\b(spf|dkim|dmarc)\s*=\s*([a-z]+)([^;]*)", re.IGNORECASE)
_PROP = re.compile(r"\b(smtp\.mailfrom|header\.d|header\.i|header\.from)\s*=\s*([^\s;]+)", re.IGNORECASE)
_COMMENT = re.compile(r"\([^()]*\)")


def authserv_id(value: str | None) -> str | None:
    """The server that wrote an Authentication-Results header: the first word, before any ';'.
    `i=1; mx.google.com; ...` (ARC-Authentication-Results) gives mx.google.com."""
    text = _COMMENT.sub(" ", value or "")
    parts = [p.strip() for p in text.split(";")]
    if parts and re.fullmatch(r"i\s*=\s*\d+", parts[0]):
        parts = parts[1:]
    if not parts or not parts[0] or "=" in parts[0]:
        return None  # Microsoft writes none: "spf=pass (...) smtp.mailfrom=..."
    return parts[0].split()[0].lower()[:200]


def parse_auth_results(value: str) -> Verdict:
    """One Authentication-Results header → Verdict. A DKIM pass is kept with its d= domain so it can be
    checked against the From domain; a DMARC result with its header.from."""
    v = Verdict(source="authentication-results")
    for method, result, rest in _RESULT.findall((value or "")[:4000]):
        method, result = method.lower(), result.lower()[:12]
        props = {k.lower(): p.strip("<>\"'").lower()[:200] for k, p in _PROP.findall(rest)}
        if method == "spf":
            if v.spf != "pass":
                v.spf = result
                mailfrom = props.get("smtp.mailfrom")
                v.spf_domain = domain_of(mailfrom) or (mailfrom if mailfrom and "@" not in mailfrom else None)
        elif method == "dkim":
            if result == "pass":
                v.dkim = "pass"
                d = props.get("header.d") or domain_of(props.get("header.i"))
                if d:
                    v.dkim_domains.append(d)
            elif v.dkim != "pass":
                v.dkim = result
        elif method == "dmarc" and v.dmarc != "pass":
            v.dmarc = result
            v.dmarc_domain = props.get("header.from") or None
    v.dkim_domains = v.dkim_domains[:10]
    return v


def verdict_from_headers(mail: ParsedMail, trusted_ids: tuple[str, ...] | list[str] = ()) -> Verdict:
    """The topmost Authentication-Results header, and only when its authserv-id is one of `trusted_ids`:
    the server the mailbox is on, which always adds its own above anything the sender wrote. Nothing
    else in the mail is read (a forged header lower down, or at the top of mail from a server that adds
    none, would otherwise be believed)."""
    if not mail.auth_results or not trusted_ids:
        return Verdict()
    top = mail.auth_results[0]
    if authserv_id(top) not in {t.lower() for t in trusted_ids}:
        return Verdict()
    v = parse_auth_results(top)
    v.source = f"authentication-results:{authserv_id(top)}"
    return v


_ENVELOPE = re.compile(r"\benvelope-from\s*=\s*\"?<?([^\s;\">]+)", re.IGNORECASE)


def received_spf_verdict(value: str | None, source: str) -> Verdict:
    """A Received-SPF header that a provider is known to have added itself (Postmark's, the first in its
    Headers list): `Pass (sender SPF authorized) identity=mailfrom; ... envelope-from=x@y.com; ...`.
    The envelope domain is read from the header itself, never from Return-Path."""
    if not value:
        return Verdict(source=source)
    m = _ENVELOPE.search(value)
    envelope = m.group(1) if m else None
    return Verdict(spf=word(value), spf_domain=(domain_of(envelope) or "")[:200] or None, source=source)


def word(value: str | None) -> str:
    """Provider verdict words (PASS, Pass, pass, "Pass (...)") → pass | fail | softfail | neutral | none | …"""
    text = (value or "").strip().lower()
    return (text.split(None, 1)[0].strip(";,()") if text else "none")[:12]


# ---------------------------------------------------------------- forwarding confirmations

_GMAIL_SENDERS = ("forwarding-noreply@google.com",)
_MS_DOMAINS = ("microsoft.com", "outlook.com", "office365.com", "accountprotection.microsoft.com")
_LINK = re.compile(r"https://[^\s\"'<>)]+", re.IGNORECASE)
_GMAIL_LINK = re.compile(r"https://(?:mail-settings\.google\.com|mail\.google\.com|isolated\.mail\.google\.com)/[^\s\"'<>)]+", re.IGNORECASE)
_CODE = re.compile(r"(?:confirmation code|verification code|code)\s*[:\-]?\s*([0-9]{6,12})", re.IGNORECASE)
_SUBJECT_CODE = re.compile(r"\(#\s*([0-9]{6,12})\)")


def _host(url: str) -> str | None:
    m = re.match(r"https://([^/:?#]+)", url, re.IGNORECASE)
    return m.group(1).lower() if m else None


@dataclass
class Confirmation:
    provider: str  # gmail | outlook
    link: str | None
    code: str | None


def confirmation(mail: ParsedMail) -> Confirmation | None:
    """A forwarding confirmation from Gmail or Outlook, with its link and code. We never open the link:
    the agent opens it themself, after checking that the request is theirs."""
    sender = mail.from_address or ""
    subject = mail.subject.lower()
    body = mail.text or re.sub(r"<[^>]+>", " ", mail.html)
    if sender in _GMAIL_SENDERS or ("gmail forwarding confirmation" in subject and aligned(mail.from_domain, "google.com")):
        link = _GMAIL_LINK.search(body)
        code = _SUBJECT_CODE.search(mail.subject) or _CODE.search(body)
        return Confirmation("gmail", link.group(0).rstrip(".,") if link else None, code.group(1) if code else None)
    if any(aligned(mail.from_domain, d) for d in _MS_DOMAINS) and "forward" in subject and (
            "confirm" in subject or "verify" in subject):
        links = [m.rstrip(".,") for m in _LINK.findall(body)
                 if any(aligned(_host(m), d) for d in ("microsoft.com", "live.com", "office.com", "outlook.com"))]
        code = _CODE.search(body)
        return Confirmation("outlook", links[0] if links else None, code.group(1) if code else None)
    return None


# ---------------------------------------------------------------- building MIME from provider JSON

def build_mime(*, from_: str, to: list[str] | str, subject: str = "", message_id: str | None = None,
               date: datetime | None = None, text: str = "", html: str = "",
               headers: list[tuple[str, str]] | None = None, attachments: list[Attachment] | None = None) -> bytes:
    """A MIME message from parts, for providers that post JSON instead of the raw mail."""
    msg = EmailMessage()
    for name, value in headers or []:
        if name.lower() in ("content-type", "content-transfer-encoding", "mime-version", "from", "to", "subject",
                            "message-id", "date"):
            continue
        try:
            msg[name] = value
        except (ValueError, TypeError):
            continue
    msg["From"] = from_ or "unknown@invalid"
    msg["To"] = ", ".join(to) if isinstance(to, list) else (to or "")
    msg["Subject"] = subject or ""
    if message_id:
        msg["Message-ID"] = message_id if message_id.startswith("<") else f"<{message_id}>"
    if date:
        msg["Date"] = format_datetime(date)
    msg.set_content(text or "")
    if html:
        msg.add_alternative(html, subtype="html")
    for a in attachments or []:
        maintype, _, subtype = (a.content_type or "application/octet-stream").partition("/")
        msg.add_attachment(a.data, maintype=maintype or "application", subtype=subtype or "octet-stream",
                           filename=a.filename)
    return msg.as_bytes(policy=policy.SMTP)


def b64(value: str | None) -> bytes:
    try:
        return base64.b64decode(value or "", validate=False)
    except (ValueError, TypeError):
        return b""
