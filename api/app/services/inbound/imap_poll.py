"""IMAP polling: registrar mail fetched from a mailbox the agent owns, every 15 minutes.

    poll(db, firm_id)                      # one firm's mailbox, inside the `inbound.imap_poll` job
    check_connection(settings_row)         # sign in and open the folder, nothing read

- Only mail FROM the allowed senders (or the firm's own sender filter) is searched for, so the rest of
  the agent's mailbox is never downloaded. Each mail found goes through `service.receive` (one row per
  Message-ID, so mail also forwarded to the inbound address is not read twice) and `service.process`.
- The folder's UIDVALIDITY and the last UID looked at are kept. A new UIDVALIDITY (the folder was
  rebuilt) starts again from the beginning; Message-IDs stop anything being imported twice.
- Mail that was imported is labelled (Gmail labels, or the keyword MfdImported elsewhere) or moved to a
  folder, as the firm chose. Held or failed mail is left where it is, unread, for the agent to look at.
- Mail is fetched with BODY.PEEK[], so nothing is marked read by fetching.
- The sender check believes the topmost Authentication-Results only when the mailbox's server is known
  to add its own (imap.gmail.com → mx.google.com, plus INBOUND_TRUSTED_AUTHSERV_IDS); otherwise the
  mail's DKIM signature is checked by us.
- One mail that cannot be read or imported never blocks the mailbox: it is marked failed, the error is
  shown (imap_last_error) and the poll moves past its UID to the next one.

INBOUND_IMAP_LIVE=0 (the default) never connects anywhere: polling uses an empty simulated mailbox and
says so. With it on, the host must be a public address on port 993 (TLS) or 143 (STARTTLS), so the
setting cannot be used to reach machines inside our network.
"""

from __future__ import annotations

import imaplib
import ipaddress
import logging
import re
import socket
import ssl
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from ...config import settings as app_settings
from ...integrations.inbound_providers import config
from ...jobs.registry import Stopped
from ...model_parts.inbound_mail import InboundSettings
from . import authn, service

log = logging.getLogger("app.inbound.imap")

POLL_LIMIT = 50  # mails per run; the next run carries on
LABEL_KEYWORD = "MfdImported"
LIVE_PORTS = (993, 143)
OK_STATUSES = ("imported", "partial")


class ImapProblem(Exception):
    """Could not reach or use the mailbox; the message can be shown."""


# ---------------------------------------------------------------- connecting

def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def check_host(host: str, port: int) -> None:
    """Refuse hosts that resolve to private, loopback or link-local addresses (and odd ports), except
    on a developer machine."""
    if app_settings.env == "dev":
        return
    if port not in LIVE_PORTS:
        raise ImapProblem("Use port 993 (TLS) or 143 (STARTTLS)")
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as e:
        raise ImapProblem(f"Could not find {host}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ImapProblem(f"{host} is not a public mail server")


def connect_live(s: InboundSettings) -> imaplib.IMAP4:  # pragma: no cover - real servers only
    """LIVE: sign in to the firm's mailbox over TLS (993) or STARTTLS (143)."""
    host, port = (s.imap_host or "").strip(), int(s.imap_port or 993)
    check_host(host, port)
    context = ssl.create_default_context()
    try:
        if port == 143:
            conn = imaplib.IMAP4(host, port, timeout=30)
            conn.starttls(ssl_context=context)
        else:
            conn = imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=30)
        conn.login(s.imap_user or "", s.imap_password or "")
    except (imaplib.IMAP4.error, OSError, ssl.SSLError) as e:
        raise ImapProblem(_plain(e)) from e
    return conn


class FakeImap:
    """An in-memory IMAP server with the few commands the poller uses. The simulated mailbox when
    INBOUND_IMAP_LIVE is off, and the server the tests talk to."""

    def __init__(self, messages: list[bytes] | None = None, *, uidvalidity: int = 1, gmail: bool = False,
                 move: bool = True, password: str | None = None):
        self.uidvalidity = uidvalidity
        self.folders: dict[str, dict[int, dict]] = {"INBOX": {}}
        self.next_uid = 1
        self.caps = ["IMAP4REV1", "UIDPLUS"] + (["MOVE"] if move else []) + (["X-GM-EXT-1"] if gmail else [])
        self.password = password
        self.selected: str | None = None
        self.logged_in = False
        self.fetched: list[int] = []
        for raw in messages or []:
            self.add(raw)

    def add(self, raw: bytes, folder: str = "INBOX") -> int:
        uid = self.next_uid
        self.next_uid += 1
        self.folders.setdefault(folder, {})[uid] = {"raw": raw, "flags": set(), "labels": set()}
        return uid

    # imaplib-shaped methods
    def login(self, user: str, password: str):
        if self.password is not None and password != self.password:
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        self.logged_in = True
        return "OK", [b"Logged in"]

    def capability(self):
        return "OK", [" ".join(self.caps).encode()]

    def status(self, folder: str, items: str):
        name = folder.strip('"')
        if name not in self.folders:
            return "NO", [b"Mailbox does not exist"]
        return "OK", [f"{folder} (UIDVALIDITY {self.uidvalidity} UIDNEXT {self.next_uid})".encode()]

    def select(self, folder: str = "INBOX", readonly: bool = False):
        name = folder.strip('"')
        if name not in self.folders:
            return "NO", [b"Mailbox does not exist"]
        self.selected = name
        return "OK", [str(len(self.folders[name])).encode()]

    def create(self, folder: str):
        self.folders.setdefault(folder.strip('"'), {})
        return "OK", [b"Created"]

    def _box(self) -> dict[int, dict]:
        return self.folders[self.selected or "INBOX"]

    def uid(self, command: str, *args):
        command = command.upper()
        box = self._box()
        if command == "SEARCH":
            words = [a for a in args if a is not None]
            start = 1
            if len(words) >= 2 and str(words[0]).upper() == "UID":
                start = int(str(words[1]).split(":", 1)[0])
            froms = [str(words[i + 1]).strip('"').lower() for i, w in enumerate(words[:-1]) if str(w).upper() == "FROM"]
            hits = []
            for uid, m in sorted(box.items()):
                head = m["raw"].split(b"\n\n", 1)[0].split(b"\r\n\r\n", 1)[0].decode("utf-8", "replace").lower()
                sender = next((ln for ln in head.splitlines() if ln.startswith("from:")), "")
                if froms and not any(f in sender for f in froms):
                    continue
                hits.append(uid)
            # like a real server, n:* always includes the highest UID even when it is below n
            hits = [u for u in hits if u >= start] or (hits[-1:] if hits else [])
            return "OK", [" ".join(str(u) for u in hits).encode()]
        if command == "FETCH":
            uid = int(args[0])
            if uid not in box:
                return "OK", [None]
            self.fetched.append(uid)
            raw = box[uid]["raw"]
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        if command == "STORE":
            uid, op, value = int(args[0]), str(args[1]).upper(), str(args[2]).strip("()")
            if uid in box:
                target = box[uid]["labels"] if "X-GM-LABELS" in op else box[uid]["flags"]
                target.add(value.strip('"'))
            return "OK", [b"Stored"]
        if command in ("MOVE", "COPY"):
            uid, folder = int(args[0]), str(args[1]).strip('"')
            if uid in box:
                self.folders.setdefault(folder, {})[uid] = dict(box[uid])
                if command == "MOVE":
                    del box[uid]
            return "OK", [b"Done"]
        if command == "EXPUNGE":
            uid = int(args[0])
            if uid in box and "\\Deleted" in box[uid]["flags"]:
                del box[uid]
            return "OK", [b"Expunged"]
        return "BAD", [b"Unknown command"]

    def logout(self):
        self.logged_in = False
        return "BYE", [b"Logging out"]


def connect_simulated(s: InboundSettings) -> FakeImap:
    return FakeImap()


def connector() -> Callable[[InboundSettings], object]:
    return connect_live if config().imap_live else connect_simulated


# ---------------------------------------------------------------- polling

def _plain(e: BaseException) -> str:
    text = str(e.args[0] if getattr(e, "args", None) else e)
    if isinstance(e.args[0] if getattr(e, "args", None) else None, bytes):
        text = e.args[0].decode("utf-8", "replace")
    text = re.sub(r"\s+", " ", text).strip()[:300]
    if "AUTHENTICATIONFAILED" in text.upper() or "invalid credentials" in text.lower():
        return "The mail server refused the user name or app password."
    return text or type(e).__name__


def _ok(result) -> list:
    typ, data = result
    if typ != "OK":
        raise ImapProblem((data[0].decode("utf-8", "replace") if data and isinstance(data[0], bytes) else str(data))[:300])
    return data


def search_criteria(s: InboundSettings, allow: list[str]) -> list[str]:
    """FROM filters for the IMAP search: the firm's own filter when set, else every allowed sender."""
    if (s.imap_sender_filter or "").strip():
        senders = [p.strip() for p in re.split(r"[,\s]+", s.imap_sender_filter) if p.strip()]
    else:
        senders = list(allow)
    senders = senders[:20]
    out: list[str] = []
    for i, sender in enumerate(senders):
        if i < len(senders) - 1:
            out.append("OR")
        out += ["FROM", _quote(sender)]
    return out


def _uidvalidity(conn, folder: str) -> int:
    data = _ok(conn.status(_quote(folder), "(UIDVALIDITY)"))
    text = b" ".join(d for d in data if isinstance(d, bytes)).decode("utf-8", "replace")
    m = re.search(r"UIDVALIDITY (\d+)", text)
    if not m:
        raise ImapProblem("The server did not say the folder's UIDVALIDITY")
    return int(m.group(1))


def _fetch(conn, uid: int) -> bytes | None:
    data = _ok(conn.uid("FETCH", str(uid), "(BODY.PEEK[])"))
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes):
            return part[1]
    return None


def _mark(conn, s: InboundSettings, caps: str, uid: int) -> str:
    action = s.imap_processed_action
    if action == "none":
        return "left"
    if action == "move":
        folder = s.imap_processed_folder or "MFD Office/Imported"
        conn.create(_quote(folder))  # already there: the server says NO, which is fine
        if "MOVE" in caps:
            _ok(conn.uid("MOVE", str(uid), _quote(folder)))
        else:
            _ok(conn.uid("COPY", str(uid), _quote(folder)))
            _ok(conn.uid("STORE", str(uid), "+FLAGS", "(\\Deleted)"))
            if "UIDPLUS" in caps:
                _ok(conn.uid("EXPUNGE", str(uid)))
        return "moved"
    if "X-GM-EXT-1" in caps:
        _ok(conn.uid("STORE", str(uid), "+X-GM-LABELS", f"({_quote(s.imap_processed_folder or 'MFD Office/Imported')})"))
    else:
        _ok(conn.uid("STORE", str(uid), "+FLAGS", f"({LABEL_KEYWORD})"))
    return "labelled"


def ready(s: InboundSettings | None) -> str | None:
    """Why this firm's mailbox cannot be polled, or None."""
    if s is None or not s.imap_enabled:
        return "IMAP polling is off"
    if not (s.imap_host and s.imap_user and s.imap_password):
        return "Fill in the server, user name and app password"
    return None


def check_connection(s: InboundSettings, connect: Callable[[InboundSettings], object] | None = None) -> dict:
    connect = connect or connector()
    simulated = connect is connect_simulated
    try:
        conn = connect(s)
    except (ImapProblem, imaplib.IMAP4.error, OSError) as e:
        return {"ok": False, "message": _plain(e), "simulated": simulated}
    try:
        folder = s.imap_folder or "INBOX"
        validity = _uidvalidity(conn, folder)
        _ok(conn.select(_quote(folder), readonly=True))
        message = (f"Signed in and opened {folder}." if not simulated else
                   "Simulated: IMAP is switched off here (INBOUND_IMAP_LIVE), so no real server was contacted.")
        return {"ok": True, "message": message, "uidvalidity": validity, "simulated": simulated}
    except (ImapProblem, imaplib.IMAP4.error, OSError) as e:
        return {"ok": False, "message": _plain(e), "simulated": simulated}
    finally:
        _logout(conn)


def poll(db: Session, firm_id: int, *, connect: Callable[[InboundSettings], object] | None = None,
         check: Callable[[], None] | None = None, limit: int = POLL_LIMIT) -> dict:
    """Fetch and read new registrar mail from the firm's mailbox. Commits after each mail."""
    s = service.settings_of(db, firm_id)
    why = ready(s)
    if why:
        return {"skipped": why}
    connect = connect or connector()
    out = {"found": 0, "new": 0, "seen": 0, "imported": 0, "held": 0, "marked": 0,
           "simulated": connect is connect_simulated}
    try:
        conn = connect(s)
    except (ImapProblem, imaplib.IMAP4.error, OSError) as e:
        return _failed(db, s, _plain(e), out)
    try:
        folder = s.imap_folder or "INBOX"
        validity = _uidvalidity(conn, folder)
        if s.imap_uidvalidity != validity:
            if s.imap_uidvalidity is not None:
                log.info("Firm %s: UIDVALIDITY of %s changed; reading the folder again", firm_id, folder)
            s.imap_uidvalidity, s.imap_last_uid = validity, 0
            db.commit()
        _ok(conn.select(_quote(folder)))
        caps = b" ".join(d for d in _ok(conn.capability()) if isinstance(d, bytes)).decode().upper()
        criteria = search_criteria(s, service.allowed_senders(db, firm_id))
        trusted = authn.trusted_authserv_ids(s.imap_host)
        problems: list[str] = []
        found = _ok(conn.uid("SEARCH", None, "UID", f"{(s.imap_last_uid or 0) + 1}:*", *criteria))
        uids = sorted(int(u) for u in b" ".join(d for d in found if isinstance(d, bytes)).split() if u.isdigit())
        uids = [u for u in uids if u > (s.imap_last_uid or 0)][:limit]
        out["found"] = len(uids)
        for uid in uids:
            if check:
                check()
            raw = _fetch(conn, uid)
            if raw:
                problem = _one(db, firm_id, s, conn, caps, uid, raw, trusted, out, check)
                if problem:
                    problems.append(problem)
                s = service.settings_of(db, firm_id)
            s.imap_last_uid = uid
            db.commit()
        s.imap_last_polled_at = datetime.now(UTC)
        s.imap_last_error = "; ".join(problems)[:1000] or None
        db.commit()
        return {**out, "problems": problems} if problems else out
    except (ImapProblem, imaplib.IMAP4.error, OSError) as e:
        db.rollback()
        return _failed(db, service.settings_of(db, firm_id), _plain(e), out)
    except Stopped:
        raise
    except Exception as e:
        db.rollback()
        log.exception("Firm %s: IMAP poll failed", firm_id)
        return _failed(db, service.settings_of(db, firm_id), f"The check stopped early ({type(e).__name__}).", out)
    finally:
        _logout(conn)


def _one(db: Session, firm_id: int, s: InboundSettings, conn, caps: str, uid: int, raw: bytes,
         trusted: tuple[str, ...], out: dict, check) -> str | None:
    """Receive, read and mark one fetched mail. Returns a problem to show, or None. Never raises except
    Stopped and lost connections: a broken mail is marked failed and the poll moves on."""
    msg_id = None
    try:
        msg, created = service.receive(db, firm_id, raw, channel="imap", provider="imap", recipient=s.imap_user,
                                       imap_uid=uid, trusted_authserv=trusted)
        db.commit()
        msg_id = msg.id
        # a mail read inside an earlier poll that broke off has no job to finish it: read it now
        if created or (msg.job_id is None and msg.status in ("received", "processing")):
            if created:
                out["new"] += 1
            else:
                out["seen"] += 1
            status = msg.status
            if status == "received" or status == "processing":
                status = service.process(db, firm_id, msg.id, check=check)["status"]
            if status in OK_STATUSES:
                out["imported"] += 1
            elif status == "held":
                out["held"] += 1
        else:
            out["seen"] += 1
        if msg.status in OK_STATUSES:
            try:
                _mark(conn, s, caps, uid)
                out["marked"] += 1
            except ImapProblem as e:  # imported all the same; say why it was not moved
                log.warning("Firm %s: could not mark UID %s: %s", firm_id, uid, e)
        return None
    except (Stopped, imaplib.IMAP4.abort, OSError):
        raise
    except service.InboundError as e:  # too large: left in the mailbox, never read
        db.rollback()
        log.warning("Firm %s: IMAP UID %s skipped: %s", firm_id, uid, e)
        return f"Mail {uid} left out: {e}"
    except Exception as e:
        db.rollback()
        log.exception("Firm %s: IMAP UID %s could not be read", firm_id, uid)
        reason = f"Could not read the mail ({type(e).__name__}). Use Read again to try once more."
        if msg_id is not None:
            service.mark_failed(db, firm_id, msg_id, reason)
        return f"Mail {uid} could not be read ({type(e).__name__})"


def _logout(conn) -> None:
    try:
        conn.logout()
    except Exception as e:  # noqa: BLE001 - closing a broken connection
        log.debug("IMAP logout failed: %s", e)


def _failed(db: Session, s: InboundSettings, message: str, out: dict) -> dict:
    s.imap_last_polled_at, s.imap_last_error = datetime.now(UTC), message
    db.commit()
    return {**out, "error": message}
