"""Commands for whoever runs the server: python -m app.manage <command>"""

from __future__ import annotations

import argparse
import secrets
import shutil
import sqlite3
import sys
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from app import clock, config, db, demo, loading
from app.actors import Problem
from app.integrations.books import Bill, BillLine, BooksError
from app.services import people
from app.services.connection import Connection

FOLDERS = ("photos", "resources")


def _open(settings: config.Config) -> db.Conn:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(settings.db_path)
    db.migrate(conn)
    return conn


def new_secret() -> None:
    print(secrets.token_urlsafe(48))


def setup(folder: Path) -> None:
    settings = config.load()
    print("Loaded", loading.load(_open(settings), folder, settings.data_dir))


def add_user(name: str, email: str, role: str) -> None:
    settings = config.load()
    conn = _open(settings)
    user_id = people.add_user(conn, people.SYSTEM_SETUP, name, email, role)
    _link(settings, conn, user_id)


def _link(settings: config.Config, conn: db.Conn, user_id: int) -> None:
    token = people.invite(conn, people.SYSTEM_SETUP, user_id)
    print("Open this on the phone they’ll use. It works once, for 3 days:")
    print(f"{settings.base_url}/office/join/{token}")


def new_link(email: str) -> None:
    """For someone who lost their phone."""
    settings = config.load()
    conn = _open(settings)
    user = db.one(conn, "SELECT id FROM users WHERE email = ? AND active", email)
    if not user:
        raise Problem(f"Nobody on the team uses {email}.")
    _link(settings, conn, user["id"])


def check_books() -> None:
    """Prove the QuickBooks steps on a sandbox company: make, read back and void an invoice."""
    settings = config.load()
    if settings.qbo_env != "sandbox":
        raise Problem("This only runs with WF_QBO_ENV=sandbox.")
    conn = _open(settings)
    books = Connection(settings).books(conn)
    product = db.one(
        conn,
        "SELECT p.code, f.name || ', ' || s.name AS label FROM products p JOIN flavors f"
        " ON f.id = p.flavor_id JOIN sizes s ON s.id = p.size_id WHERE p.active ORDER BY p.id",
    )
    if not product:
        raise Problem("Load products first, with setup.")
    marker, today = f"WF-CHECK-{secrets.token_hex(4)}", clock.today()
    line = BillLine(product["code"], None, product["label"], 1, 1234)
    bill = Bill(
        marker, None, "Portal Check", ["check@portal.example"], "", [line], 0, today, today, ""
    )
    try:
        first = books.create_invoice(bill)
        same = books.create_invoice(bill).books_id == first.books_id
        [state] = books.states([first.books_id])
        books.void_invoice(first.books_id, f"{marker}-V")
        [gone] = books.states([first.books_id])
    except BooksError as error:
        raise Problem(str(error)) from error
    results = {
        "Invoice made with the right total": first.total_cents == 1234,
        "Asking twice made one invoice": same,
        "Balance can be read back": state.balance_cents == 1234,
        "QuickBooks gave a payment link": bool(first.pay_link),
        "Invoice voided": gone.void,
    }
    for name, passed in results.items():
        print("yes" if passed else "NO ", name)
    if not all(results.values()):
        raise Problem("Something above needs a look before going live.")


def fill_demo() -> None:
    settings = config.load()
    if not settings.demo:
        raise Problem("Set WF_DEMO=1 first. This only fills a practice copy.")
    demo.fill(_open(settings), settings)
    print(f"Ready. Start the server, then open {settings.base_url}/practice")


def backup(folder: Path) -> Path:
    """One zip with the database, photos and shared files. Safe while the server runs."""
    settings = config.load()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"portal-{datetime.now():%Y%m%d-%H%M%S}.zip"
    copy = folder / f".{target.stem}.db"
    source, snapshot = sqlite3.connect(settings.db_path), sqlite3.connect(copy)
    try:
        source.backup(snapshot)
        # A backup copied somewhere else shouldn't carry anyone's way in.
        snapshot.execute("PRAGMA journal_mode = DELETE")
        for table in ("sessions", "login_links", "enroll_links", "assistant_tokens", "challenges"):
            snapshot.execute(f"DELETE FROM {table}")
        snapshot.commit()
        snapshot.execute("VACUUM")
        snapshot.close()
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(copy, "portal.db")
            for path in _extras(settings.data_dir):
                archive.write(path, path.relative_to(settings.data_dir).as_posix())
    finally:
        source.close()
        copy.unlink(missing_ok=True)
    target.chmod(0o600)
    print(target)
    return target


def _extras(data_dir: Path) -> list[Path]:
    found = [data_dir / "logo.png", *(p for f in FOLDERS for p in (data_dir / f).glob("*"))]
    return [path for path in found if path.is_file()]


def restore(archive: Path) -> None:
    """Put a backup into an empty data folder, after checking it isn't damaged."""
    settings = config.load()
    if settings.db_path.exists():
        raise Problem(f"{settings.data_dir} already has a portal. Move it away first.")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as saved:
        for name in saved.namelist():
            path = Path(name)
            if name not in {"portal.db", "logo.png"} and (
                len(path.parts) != 2 or path.parts[0] not in FOLDERS or path.name == ".."
            ):
                raise Problem(f"This isn’t a portal backup: it has {name}.")
        saved.extractall(settings.data_dir)
    conn = _open(settings)
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        conn.close()
        shutil.move(settings.db_path, settings.db_path.with_suffix(".damaged"))
        raise Problem("That backup is damaged.")
    orders = db.value(conn, "SELECT COUNT(*) FROM orders")
    print(f"Restored, with {orders} orders. Everyone has to sign in again.")


def main(words: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.manage")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new-secret", help="make a value for WF_SECRET")
    commands.add_parser("setup", help="load products, prices and stores").add_argument(
        "folder", type=Path
    )
    adding = commands.add_parser("add-user", help="add someone and print their sign-in link")
    adding.add_argument("name")
    adding.add_argument("email")
    adding.add_argument("--role", default="owner", choices=["owner", "operator", "staff"])
    commands.add_parser("new-link", help="for a new or lost phone").add_argument("email")
    commands.add_parser("check-books", help="test the QuickBooks steps on a sandbox company")
    commands.add_parser("demo", help="fill a practice copy with made-up stores")
    commands.add_parser("backup", help="save everything to one file").add_argument(
        "folder", type=Path
    )
    commands.add_parser("restore", help="load a backup").add_argument("archive", type=Path)
    given = vars(parser.parse_args(words))
    actions: dict[str, Callable[..., object]] = {
        "new-secret": new_secret, "setup": setup, "add-user": add_user, "new-link": new_link,
        "demo": fill_demo, "check-books": check_books, "backup": backup, "restore": restore,
    }  # fmt: skip
    try:
        actions[given.pop("command")](**given)
    except (Problem, config.ConfigError, FileNotFoundError) as problem:
        print(problem, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
