"""Signing in. The office uses passkeys; stores use a link sent to their email."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import timedelta

from app import audit, clock, db
from app.actors import Actor, NotAllowed, NotFound, Problem, require
from app.services import letters, mailer, stores

LINK_LIFE = timedelta(minutes=15)
INVITE_LIFE = timedelta(days=3)
STORE_SESSION = timedelta(days=60)
OFFICE_SESSION = timedelta(days=14)


@dataclass(frozen=True)
class Session:
    actor: Actor
    csrf: str


class TooMany(RuntimeError):
    """Slow down."""


def digest(token: str) -> str:
    """Only this is stored. The token has 256 bits, so a plain hash is enough."""
    return hashlib.sha256(token.encode()).hexdigest()


def throttle(conn: db.Conn, bucket: str, limit: int, window: timedelta) -> None:
    """Allow `limit` tries per window for one address or one computer."""
    with db.tx(conn):
        conn.execute("DELETE FROM attempts WHERE at < ?", (clock.stamp(-timedelta(days=1)),))
        since = clock.stamp(-window)
        tries = db.value(
            conn, "SELECT COUNT(*) FROM attempts WHERE bucket = ? AND at >= ?", bucket, since
        )
        if tries < limit:
            db.insert(conn, "attempts", bucket=bucket, at=clock.stamp())
    if tries >= limit:
        raise TooMany


def _start(conn: db.Conn, life: timedelta, **who: object) -> str:
    token = secrets.token_urlsafe(32)
    db.insert(
        conn,
        "sessions",
        token_hash=digest(token),
        csrf=secrets.token_urlsafe(24),
        expires_at=clock.stamp(life),
        **who,
    )
    return token


def start_office(conn: db.Conn, user_id: int) -> str:
    return _start(conn, OFFICE_SESSION, kind="office", user_id=user_id)


def start_store(conn: db.Conn, contact_id: int) -> str:
    return _start(conn, STORE_SESSION, kind="store", contact_id=contact_id)


def session(conn: db.Conn, kind: str, token: str) -> Session | None:
    """Look the person up fresh on every request, so removing them works at once."""
    row = db.one(
        conn,
        "SELECT s.csrf, s.kind, u.id user_id, u.name user_name, u.role, c.id contact_id,"
        " c.name contact_name, c.company_id FROM sessions s"
        " LEFT JOIN users u ON u.id = s.user_id AND u.active"
        " LEFT JOIN contacts c ON c.id = s.contact_id AND c.active AND c.can_sign_in"
        " WHERE s.token_hash = ? AND s.kind = ? AND s.expires_at > ?",
        digest(token),
        kind,
        clock.stamp(),
    )
    if row and row["user_id"]:
        return Session(Actor(row["role"], row["user_name"], row["user_id"]), row["csrf"])
    if row and row["contact_id"]:
        actor = Actor("store", row["contact_name"], row["contact_id"], row["company_id"])
        return Session(actor, row["csrf"])
    return None


def sign_out(conn: db.Conn, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (digest(token),))


def send_store_link(conn: db.Conn, base_url: str, email: str, next_path: str) -> None:
    """Email a sign-in link if we know the address. The page says the same thing either way."""
    contact = db.one(
        conn, "SELECT * FROM contacts WHERE email = ? AND active AND can_sign_in", email.strip()
    )
    if not contact:
        return
    token = secrets.token_urlsafe(32)
    safe_next = next_path if next_path.startswith("/store/") else ""
    with db.tx(conn):
        conn.execute("DELETE FROM login_links WHERE expires_at < ?", (clock.stamp(),))
        db.insert(
            conn,
            "login_links",
            token_hash=digest(token),
            contact_id=contact["id"],
            next_path=safe_next,
            expires_at=clock.stamp(LINK_LIFE),
        )
        letter = letters.sign_in(conn, contact["name"], f"{base_url}/store/link/{token}")
        mailer.queue(
            conn,
            f"sign_in:{digest(token)}",
            "sign_in",
            letter,
            to=[contact["email"]],
            company_id=contact["company_id"],
        )


def use_store_link(conn: db.Conn, token: str) -> tuple[str, str] | None:
    """Swap a link for a session. Gives the session token and where to go next."""
    with db.tx(conn):
        row = db.one(
            conn,
            "SELECT l.*, c.name, c.company_id FROM login_links l JOIN contacts c"
            " ON c.id = l.contact_id AND c.active AND c.can_sign_in"
            " WHERE l.token_hash = ? AND l.used_at IS NULL AND l.expires_at > ?",
            digest(token),
            clock.stamp(),
        )
        if not row:
            return None
        conn.execute(
            "UPDATE login_links SET used_at = ? WHERE token_hash = ?",
            (clock.stamp(), digest(token)),
        )
        actor = Actor("store", row["name"], row["contact_id"], row["company_id"])
        audit.write(
            conn,
            actor,
            "signed_in",
            "contact",
            row["contact_id"],
            f"{row['name']} signed in",
            company_id=row["company_id"],
        )
        return start_store(conn, row["contact_id"]), row["next_path"]


def add_user(conn: db.Conn, actor: Actor, name: str, email: str, role: str) -> int:
    require(actor, "manage")
    if role not in {"owner", "staff", "operator"} or not name.strip():
        raise Problem("Give the person a name and a role.")
    if role != "staff" and actor.kind != "owner" and actor is not SYSTEM_SETUP:
        raise NotAllowed("Only the owner can add another owner or operator.")
    email = stores.clean_email(email)
    with db.tx(conn):
        if db.one(conn, "SELECT 1 FROM users WHERE email = ?", email):
            raise Problem(f"{email} is already on the team.")
        user_id = db.insert(
            conn, "users", name=name.strip(), email=email, role=role, created_at=clock.stamp()
        )
        audit.write(conn, actor, "added", "user", user_id, f"{name.strip()} added as {role}")
    return user_id


SYSTEM_SETUP = Actor("owner", "Server setup")


def invite(conn: db.Conn, actor: Actor, user_id: int) -> str:
    """A one-time token for setting up a passkey on a new device."""
    require(actor, "manage")
    with db.tx(conn):
        user = db.one(conn, "SELECT * FROM users WHERE id = ? AND active", user_id)
        if not user:
            raise NotFound
        if user["role"] != "staff" and actor.kind != "owner" and actor.id != user_id:
            raise NotAllowed("Only the owner can do that.")
        token = secrets.token_urlsafe(32)
        db.insert(
            conn,
            "enroll_links",
            token_hash=digest(token),
            user_id=user_id,
            expires_at=clock.stamp(INVITE_LIFE),
        )
        audit.write(
            conn, actor, "invited", "user", user_id, f"Sign-in link made for {user['name']}"
        )
    return token


def invited(conn: db.Conn, token: str) -> db.Row | None:
    return db.one(
        conn,
        "SELECT u.* FROM enroll_links e JOIN users u ON u.id = e.user_id AND u.active"
        " WHERE e.token_hash = ? AND e.used_at IS NULL AND e.expires_at > ?",
        digest(token),
        clock.stamp(),
    )


def remove_user(conn: db.Conn, actor: Actor, user_id: int) -> None:
    require(actor, "manage")
    with db.tx(conn):
        user = db.one(conn, "SELECT * FROM users WHERE id = ? AND active", user_id)
        if not user:
            raise NotFound
        if user["role"] != "staff" and actor.kind != "owner":
            raise NotAllowed("Only the owner can do that.")
        if user_id == actor.id:
            raise Problem("You can’t remove yourself.")
        for table in ("sessions", "passkeys", "enroll_links", "assistant_tokens"):
            conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
        db.update(conn, "users", user_id, active=0, email=f"{user['email']}#removed{user_id}")
        audit.write(conn, actor, "removed", "user", user_id, f"{user['name']} removed")
