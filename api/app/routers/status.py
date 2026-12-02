"""The public status page and the platform owner's incident notes.

- GET    /status                      anyone, signed in or not: each part of the service up, slow or down,
                                      plus the owner's open notes and those resolved in the last week
- GET    /admin/status-notes          platform owner: every note, newest first
- POST   /admin/status-notes          platform owner: post a note
- PATCH  /admin/status-notes/{id}     platform owner: edit it, or resolve it (resolved: true)
- DELETE /admin/status-notes/{id}     platform owner: remove a note posted by mistake

The public answer names no firm, number or error. It is worked out at most every 15 seconds and by one
request at a time: while one works it out, the others get the last answer, so a flood of requests runs
no more checks than one. Its checks use their own threads and engines (see health.py), not /ready's.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from ..deps import Db
from ..model_parts.status_notes import StatusNote
from . import health

router = APIRouter(tags=["status"])
log = logging.getLogger("app.status")

CACHE_SECONDS = 15.0
_cache: dict[str, Any] = {"at": 0.0, "body": None}
_lock = threading.Lock()  # guards _cache
_build_lock = threading.Lock()  # one build at a time
FIRST_BUILD_WAIT_SECONDS = 20.0  # with nothing cached yet, how long a request waits for the build under way

STATE_RANK = {"up": 0, "degraded": 1, "down": 2}
IMPACT_STATE = {"info": "up", "degraded": "degraded", "outage": "down"}
OVERALL = {"up": "All systems working", "degraded": "Some parts are slow or delayed", "down": "Some parts are not working"}


def clear_cache() -> None:
    with _lock:
        _cache.update(at=0.0, body=None)


def note_row(n: StatusNote, admin: bool = False) -> dict[str, Any]:
    row = {"id": n.id, "title": n.title, "body": n.body, "impact": n.impact,
           "created_at": n.created_at, "updated_at": n.updated_at, "resolved_at": n.resolved_at,
           "resolved": n.resolved_at is not None}
    if admin:
        row["created_by"] = n.created_by
    return row


def _component(key: str, name: str, state: str, note: str) -> dict[str, str]:
    return {"key": key, "name": name, "state": state, "note": note}


def build_status() -> dict[str, Any]:
    from ..db import SessionLocal

    ready = {c["name"]: c for c in health.ready_checks(health.side_pool)}
    db_up = ready["database"]["ok"]
    components = [
        _component("app", "Website and sign-in", "up", "Answering"),
        _component("database", "Portfolio data", "up" if db_up else "down",
                   "Answering" if db_up else "Not reachable: portfolios cannot be shown"),
        _component("storage", "File uploads", "up" if ready["storage"]["ok"] else "down",
                   "Taking files" if ready["storage"]["ok"] else "Files cannot be uploaded or downloaded"),
    ]
    notes: list[dict[str, Any]] = []
    if db_up:
        try:
            with SessionLocal(bind=health.deep_engine()) as db:
                nav = health.nav_check(db)
                components.append(_component(
                    "nav", "Fund prices (NAV)", "degraded" if nav["stale"] else "up",
                    f"Latest prices are for {_day(nav['data'].get('latest_nav_date'))}"
                    + (" and are late" if nav["stale"] else ""),
                ))
                queue = health.queue_check(db)
                components.append(_component(
                    "jobs", "Imports and reports", "degraded" if queue["status"] == "fail" else "up",
                    "Running behind: imports and reports may take longer" if queue["status"] == "fail" else "Running",
                ))
                mail = health.mail_check(db)
                components.append(_component(
                    "mail", "Email", "degraded" if mail["status"] == "fail" else "up",
                    "Some emails are not being delivered" if mail["status"] == "fail" else "Sending",
                ))
                since = datetime.now(UTC) - timedelta(days=7)
                notes = [note_row(n) for n in db.scalars(
                    select(StatusNote).where(or_(StatusNote.resolved_at.is_(None), StatusNote.resolved_at >= since))
                    .order_by(StatusNote.resolved_at.is_not(None), StatusNote.created_at.desc()).limit(20)
                )]
        except Exception:
            log.exception("Could not work out the status page")
    open_states = [IMPACT_STATE[n["impact"]] for n in notes if not n["resolved"]]
    state = max([c["state"] for c in components] + open_states, key=STATE_RANK.__getitem__)
    return {
        "state": state,
        "headline": OVERALL[state],
        "checked_at": datetime.now(UTC).isoformat(),
        "components": components,
        "notes": notes,
    }


def _day(iso: str | None) -> str:
    if not iso:
        return "no date"
    return datetime.fromisoformat(iso).strftime("%d %b %Y")


def _cached() -> tuple[dict[str, Any] | None, bool]:
    """(last answer, whether it is still fresh)."""
    with _lock:
        body = _cache["body"]
        return body, body is not None and time.monotonic() - _cache["at"] < CACHE_SECONDS


@router.get("/status")
def public_status():
    body, fresh = _cached()
    if fresh:
        return body
    # Only one request builds. With an answer in hand, the rest return it as it is; with none yet
    # (just started), they wait for the one build under way rather than each starting their own.
    if not _build_lock.acquire(blocking=body is None, timeout=FIRST_BUILD_WAIT_SECONDS if body is None else -1):
        if body is not None:
            return body
        return JSONResponse({"detail": "The status is being worked out. Try again in a moment."}, status_code=503,
                            headers={"Retry-After": "5"})
    try:
        body, fresh = _cached()  # built by another request while this one waited
        if fresh:
            return body
        body = build_status()
        with _lock:
            _cache.update(at=time.monotonic(), body=body)
        return body
    finally:
        _build_lock.release()


# ---------------------------------------------------------------- owner's notes

class NoteIn(BaseModel):
    title: str = Field(min_length=3, max_length=160)
    body: str | None = Field(default=None, max_length=4000)
    impact: str = Field(default="info", pattern="^(info|degraded|outage)$")


class NotePatch(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=160)
    body: str | None = Field(default=None, max_length=4000)
    impact: str | None = Field(default=None, pattern="^(info|degraded|outage)$")
    resolved: bool | None = None


def _note(db, note_id: int) -> StatusNote:
    note = db.get(StatusNote, note_id)
    if not note:
        raise HTTPException(404, "Note not found")
    return note


@router.get("/admin/status-notes")
def list_notes(db: Db, user: health.Owner):
    return [note_row(n, admin=True) for n in db.scalars(select(StatusNote).order_by(StatusNote.created_at.desc()).limit(100))]


@router.post("/admin/status-notes", status_code=201)
def add_note(body: NoteIn, db: Db, user: health.Owner):
    note = StatusNote(title=body.title.strip(), body=(body.body or "").strip() or None, impact=body.impact, created_by=user.id)
    db.add(note)
    db.commit()
    db.refresh(note)
    clear_cache()
    return note_row(note, admin=True)


@router.patch("/admin/status-notes/{note_id}")
def edit_note(note_id: int, body: NotePatch, db: Db, user: health.Owner):
    note = _note(db, note_id)
    if body.title is not None:
        note.title = body.title.strip()
    if body.body is not None:
        note.body = body.body.strip() or None
    if body.impact is not None:
        note.impact = body.impact
    if body.resolved is not None:
        note.resolved_at = (note.resolved_at or datetime.now(UTC)) if body.resolved else None
    db.commit()
    db.refresh(note)
    clear_cache()
    return note_row(note, admin=True)


@router.delete("/admin/status-notes/{note_id}", status_code=204)
def delete_note(note_id: int, db: Db, user: health.Owner):
    db.delete(_note(db, note_id))
    db.commit()
    clear_cache()
