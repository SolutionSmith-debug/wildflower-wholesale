"""Flyers, photos and ingredient sheets that stores can download."""

from __future__ import annotations

import re
import secrets
from pathlib import Path

from app import audit, clock, db
from app.actors import Actor, NotFound, Problem, require

MAX_BYTES = 15 * 1024 * 1024
# The first bytes decide what a file is. Its name doesn't.
_KINDS = {
    b"%PDF-": ("application/pdf", ".pdf"),
    b"\xff\xd8\xff": ("image/jpeg", ".jpg"),
    b"\x89PNG\r\n\x1a\n": ("image/png", ".png"),
}


def listing(conn: db.Conn) -> list[db.Row]:
    return db.rows(conn, "SELECT * FROM resources WHERE removed_at IS NULL ORDER BY title")


def find(conn: db.Conn, data_dir: Path, resource_id: int) -> tuple[Path, db.Row]:
    row = db.one(conn, "SELECT * FROM resources WHERE id = ? AND removed_at IS NULL", resource_id)
    if not row or not (data_dir / "resources" / row["stored_as"]).is_file():
        raise NotFound
    return data_dir / "resources" / row["stored_as"], row


def add(conn: db.Conn, actor: Actor, data_dir: Path, title: str, content: bytes) -> int:
    require(actor, "manage")
    kind = next((kind for start, kind in _KINDS.items() if content.startswith(start)), None)
    if not title.strip() or not kind or len(content) > MAX_BYTES:
        raise Problem("Give it a title, and pick a PDF, JPG or PNG under 15 MB.")
    mime, ending = kind
    folder = data_dir / "resources"
    folder.mkdir(parents=True, exist_ok=True)
    stored_as = f"{secrets.token_hex(16)}{ending}"
    (folder / stored_as).write_bytes(content)
    filename = (re.sub(r"[^\w \-]+", "", title).strip() or "File")[:80] + ending
    with db.tx(conn):
        resource_id = db.insert(
            conn,
            "resources",
            title=title.strip()[:120],
            filename=filename,
            stored_as=stored_as,
            mime=mime,
            created_at=clock.stamp(),
        )
        audit.write(conn, actor, "added", "resource", resource_id, f"{title.strip()} shared")
    return resource_id


def remove(conn: db.Conn, actor: Actor, resource_id: int) -> None:
    require(actor, "manage")
    with db.tx(conn):
        row = db.one(
            conn, "SELECT * FROM resources WHERE id = ? AND removed_at IS NULL", resource_id
        )
        if not row:
            raise NotFound
        db.update(conn, "resources", resource_id, removed_at=clock.stamp())
        audit.write(conn, actor, "removed", "resource", resource_id, f"{row['title']} removed")
