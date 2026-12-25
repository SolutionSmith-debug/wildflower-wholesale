"""SQLite access: connections, transactions and migrations."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS = Path(__file__).parent / "migrations"

Conn = sqlite3.Connection
Row = sqlite3.Row


def connect(path: Path) -> Conn:
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


@contextmanager
def tx(conn: Conn) -> Iterator[Conn]:
    """All or nothing. A nested call joins the transaction already open."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def migrate(conn: Conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY)")
    done = {row["name"] for row in conn.execute("SELECT name FROM migrations")}
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name in done:
            continue
        name = path.name.replace("'", "")
        conn.executescript(
            f"BEGIN;\n{path.read_text()}\nINSERT INTO migrations VALUES ('{name}');\nCOMMIT;"
        )


def one(conn: Conn, sql: str, *args: object) -> Row | None:
    row: Row | None = conn.execute(sql, args).fetchone()
    return row


def rows(conn: Conn, sql: str, *args: object) -> list[Row]:
    return conn.execute(sql, args).fetchall()


def value(conn: Conn, sql: str, *args: object) -> int:
    """A single whole number, with nothing counted as zero."""
    row = conn.execute(sql, args).fetchone()
    return int(row[0] or 0) if row else 0


def insert(conn: Conn, table: str, **fields: object) -> int:
    names = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    cursor = conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(fields.values()))
    return int(cursor.lastrowid or 0)


def update(conn: Conn, table: str, row_id: int, **fields: object) -> None:
    sets = ", ".join(f"{name} = ?" for name in fields)
    conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), row_id))
