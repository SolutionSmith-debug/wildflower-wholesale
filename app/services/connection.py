"""The saved QuickBooks connection: encrypted tokens, refreshes and the right-company check."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
from datetime import timedelta
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken

from app import audit, clock, db
from app.actors import Actor, NotFound, require
from app.config import Config
from app.integrations.books import Books, BooksOff, NoBooks
from app.integrations.practice_books import PracticeBooks
from app.integrations.quickbooks import Access, QuickBooks, SignIn, Tokens

_refresh_lock = threading.Lock()


class Connection:
    def __init__(self, config: Config, http: httpx.Client | None = None) -> None:
        self.config = config
        self._http = http or httpx.Client(timeout=30)
        key = hashlib.sha256(f"books:{config.secret}".encode()).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key))
        self._practice = (
            PracticeBooks(config.data_dir / "practice_books.json", config.base_url)
            if config.demo
            else None
        )
        self.sign_in = SignIn(
            config.qbo_client_id,
            config.qbo_client_secret,
            f"{config.base_url}/office/quickbooks/return",
            self._http,
        )

    def _seal(self, text: str) -> str:
        return self._fernet.encrypt(text.encode()).decode()

    def _open(self, text: str) -> str:
        try:
            return self._fernet.decrypt(text.encode()).decode()
        except InvalidToken as error:
            raise BooksOff(
                "The saved QuickBooks sign-in can’t be read. Connect it again."
            ) from error

    def _tokens(self, tokens: Tokens) -> dict[str, str]:
        life = timedelta(seconds=max(tokens.expires_in - 300, 60))
        return {
            "access_token": self._seal(tokens.access),
            "refresh_token": self._seal(tokens.refresh),
            "access_expires_at": clock.stamp(life),
            "last_ok_at": clock.stamp(),
            "error": "",
        }

    def connect(self, conn: db.Conn, actor: Actor, realm_id: str, code: str) -> str:
        """Save a new connection, switched off until someone confirms the company's name."""
        require(actor, "manage")
        tokens = self.sign_in.exchange(code)
        probe = QuickBooks(
            self.config.qbo_env, lambda _fresh: Access(realm_id, tokens.access), self._http
        )
        name = probe.company_name()
        with db.tx(conn):
            old = db.one(conn, "SELECT realm_id FROM books_connection")
            used = db.value(conn, "SELECT COUNT(*) FROM invoices WHERE books_id IS NOT NULL")
            if old and old["realm_id"] != realm_id and used:
                raise BooksOff(f"“{name}” isn’t the company this portal already invoices from.")
            conn.execute("DELETE FROM books_connection")
            db.insert(
                conn,
                "books_connection",
                id=1,
                env=self.config.qbo_env,
                realm_id=realm_id,
                company_name=name,
                **self._tokens(tokens),
            )
            audit.write(conn, actor, "connected", "books", 1, f"QuickBooks connected: {name}")
        return name

    def confirm(self, conn: db.Conn, actor: Actor) -> None:
        require(actor, "manage")
        with db.tx(conn):
            if not db.one(conn, "SELECT 1 FROM books_connection WHERE access_token != ''"):
                raise NotFound
            conn.execute("UPDATE books_connection SET confirmed = 1")
            conn.execute("UPDATE jobs SET run_after = ? WHERE state = 'waiting'", (clock.stamp(),))
            audit.write(conn, actor, "confirmed", "books", 1, "QuickBooks company confirmed")

    def disconnect(self, conn: db.Conn, actor: Actor) -> None:
        require(actor, "manage")
        with db.tx(conn):
            conn.execute(
                "UPDATE books_connection SET confirmed = 0, access_token='', refresh_token=''"
            )
            audit.write(conn, actor, "disconnected", "books", 1, "QuickBooks disconnected")

    def access(self, conn: db.Conn, fresh: bool) -> Access:
        """A working token. One refresh at a time, saved before anyone uses it."""
        with _refresh_lock:
            row = self._row(conn)
            if fresh or row["access_expires_at"] <= clock.stamp():
                try:
                    tokens = self.sign_in.refresh(self._open(row["refresh_token"]))
                except BooksOff as error:
                    conn.execute("UPDATE books_connection SET error = ?", (str(error),))
                    raise
                db.update(conn, "books_connection", 1, **self._tokens(tokens))
                row = self._row(conn)
            return Access(row["realm_id"], self._open(row["access_token"]))

    def _row(self, conn: db.Conn) -> db.Row:
        row = db.one(
            conn, "SELECT * FROM books_connection WHERE confirmed AND env = ?", self.config.qbo_env
        )
        if not row:
            raise BooksOff("QuickBooks isn’t connected yet.")
        return row

    def books(self, conn: db.Conn) -> Books:
        if self._practice:
            return self._practice
        if self.config.qbo_env == "off":
            return NoBooks()
        return QuickBooks(self.config.qbo_env, lambda fresh: self.access(conn, fresh), self._http)


def signature_ok(secret: str, body: bytes, header: str) -> bool:
    if not secret:
        return False
    expected = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest())
    return hmac.compare_digest(expected, header.encode())


def notice_ids(body: bytes) -> list[tuple[str, str]]:
    """(company, unique ID) for each change in a notice, in either of Intuit's two formats."""
    found: Any = json.loads(body)
    if isinstance(found, list):
        return [(str(item.get("intuitaccountid", "")), str(item["id"])) for item in found]
    return [
        (str(group["realmId"]), f"{item['name']}:{item['id']}:{item['lastUpdated']}")
        for group in found.get("eventNotifications", [])
        for item in group.get("dataChangeEvent", {}).get("entities", [])
    ]
