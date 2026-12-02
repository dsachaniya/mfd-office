"""The office's own tags on clients (app/model_parts/client_tags.py). Internal: never shown to investors.

A tag is trimmed, inner spaces collapsed, at most MAX_LEN characters. Tags are matched without
regard to case, and a new tag takes the spelling the firm already uses ("hni" becomes "HNI").
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..model_parts.client_tags import ClientTag

MAX_LEN = 40
MAX_PER_CLIENT = 30


class TagError(ValueError):
    pass


def clean(tag: str) -> str:
    text = " ".join(str(tag or "").split())
    if not text:
        raise TagError("A tag cannot be empty")
    if len(text) > MAX_LEN:
        raise TagError(f"A tag can be at most {MAX_LEN} characters")
    return text


def clean_many(tags: Iterable[str]) -> list[str]:
    seen: dict[str, str] = {}
    for t in tags:
        text = clean(t)
        seen.setdefault(text.lower(), text)
    return list(seen.values())


def firm_spelling(db: Session, firm_id: int) -> dict[str, str]:
    """lower-case tag → the spelling the firm uses."""
    out: dict[str, str] = {}
    for tag in db.scalars(select(ClientTag.tag).where(ClientTag.firm_id == firm_id).order_by(ClientTag.id)):
        out.setdefault(tag.lower(), tag)
    return out


def firm_tags(db: Session, firm_id: int) -> list[dict]:
    rows = db.execute(select(ClientTag.tag, func.count()).where(ClientTag.firm_id == firm_id)
                      .group_by(ClientTag.tag).order_by(ClientTag.tag))
    merged: dict[str, dict] = {}
    for tag, n in rows:
        item = merged.setdefault(tag.lower(), {"tag": tag, "clients": 0})
        item["clients"] += n
    return sorted(merged.values(), key=lambda t: t["tag"].lower())


def of_client(db: Session, client_id: int) -> list[str]:
    return list(db.scalars(select(ClientTag.tag).where(ClientTag.client_id == client_id).order_by(ClientTag.tag)))


def add(db: Session, firm_id: int, client_ids: list[int], tags: list[str], spelling: dict[str, str] | None = None) -> int:
    """Put `tags` on every client in `client_ids` (already checked to be the firm's). Returns rows added."""
    if not client_ids or not tags:
        return 0
    spelling = spelling if spelling is not None else firm_spelling(db, firm_id)
    wanted = [spelling.get(t.lower(), t) for t in clean_many(tags)]
    have: dict[int, set[str]] = {}
    for cid, tag in db.execute(select(ClientTag.client_id, ClientTag.tag).where(ClientTag.client_id.in_(client_ids))):
        have.setdefault(cid, set()).add(tag.lower())
    added = 0
    for cid in client_ids:
        mine = have.setdefault(cid, set())
        for tag in wanted:
            if tag.lower() in mine:
                continue
            if len(mine) >= MAX_PER_CLIENT:
                raise TagError(f"A client can have at most {MAX_PER_CLIENT} tags")
            db.add(ClientTag(firm_id=firm_id, client_id=cid, tag=tag))
            mine.add(tag.lower())
            spelling.setdefault(tag.lower(), tag)
            added += 1
    db.flush()
    return added


def remove(db: Session, firm_id: int, client_ids: list[int], tags: list[str]) -> int:
    if not client_ids or not tags:
        return 0
    lowered = [t.lower() for t in clean_many(tags)]
    done = db.execute(delete(ClientTag).where(ClientTag.firm_id == firm_id, ClientTag.client_id.in_(client_ids),
                                              func.lower(ClientTag.tag).in_(lowered)))
    return done.rowcount or 0


def replace(db: Session, firm_id: int, client_id: int, tags: list[str]) -> list[str]:
    """Make the client's tags exactly `tags`."""
    wanted = clean_many(tags)
    if len(wanted) > MAX_PER_CLIENT:
        raise TagError(f"A client can have at most {MAX_PER_CLIENT} tags")
    keep = {t.lower() for t in wanted}
    current = of_client(db, client_id)
    gone = [t for t in current if t.lower() not in keep]
    if gone:
        remove(db, firm_id, [client_id], gone)
    add(db, firm_id, [client_id], wanted)
    return of_client(db, client_id)
